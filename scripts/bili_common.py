# -*- coding: utf-8 -*-
"""
Shared utilities for video-digest:
- Bilibili API client (cooldown on -799, CDN backupUrl failover, cid verification)
- Optional Bilibili credentials (env var or ~/.bilibili-cli/credential.json; anonymous fallback)
- Multi-part (?p=N) Bilibili reference parsing
- VTT/SRT subtitle parser (with rolling auto-caption deduplication)
- Transcript formatting, frame normalization, atomic writes, file locks, archive verification
- Optional faster-whisper transcription with timestamp preservation
"""
from datetime import datetime
import hashlib
import html
import json
import math
import os
from pathlib import Path
import random
import re
import shutil
import site
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib

try:
    import msvcrt
except ImportError:
    msvcrt = None

try:
    import fcntl
except ImportError:
    fcntl = None

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
REFERER = "https://www.bilibili.com"

# Bilibili DASH video quality IDs
QN_360, QN_480, QN_720, QN_1080, QN_1080P60 = 16, 32, 64, 80, 116

# Structured --json output contract version
JSON_SCHEMA_VERSION = "1.0"

# Permanently unavailable video codes (deleted / private / restricted)
PERMANENT_VIEW_CODES = {-404, 62002, 62004, 62012}


def normalize_warnings(warnings) -> list:
    """Normalize string or dict warnings into deduplicated [{'code': str, 'message': str}]."""
    out = []
    seen = set()
    for item in (warnings or []):
        if isinstance(item, dict):
            code = str(item.get("code") or "warning").strip() or "warning"
            msg = str(item.get("message") or item.get("msg") or "").strip()
        else:
            code = "warning"
            msg = str(item or "").strip()
        if not msg:
            continue
        key = (code, msg)
        if key in seen:
            continue
        seen.add(key)
        out.append({"code": code, "message": msg})
    return out

_ANON_BUVID_CACHE = None
_WBI_KEY_CACHE = {"key": "", "ts": 0.0}
_WBI_MIXIN_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]


class BiliError(Exception):
    """Unrecoverable error when fetching/preparing video data."""


# ---------- Basics & Concurrency ----------

def is_url(s):
    return str(s).lower().startswith(("http://", "https://"))


_BARE_BV_RE = re.compile(r"^BV[0-9A-Za-z]{10}(?:\?[^\s]+)?$")


def is_bili(s):
    raw = str(s or "").strip()
    if re.search(r"bilibili\.com|b23\.tv", raw, re.I):
        return True
    if _BARE_BV_RE.match(raw) and not os.path.exists(raw):
        return True
    return False


_URL_EXTRACT_RE = re.compile(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+", re.I)


def extract_source(raw: str) -> str:
    """Extract clean URL from App share text while preserving existing local paths and bare BV IDs."""
    s = str(raw or "").strip()
    if not s:
        return ""
    if os.path.exists(s):
        return s
    if is_url(s) and not re.search(r"\s", s):
        return s
    m = _URL_EXTRACT_RE.search(s)
    if not m:
        return s
    u = m.group(0)
    while u:
        ch = u[-1]
        if ch in ".,;:!?\'\"。！？、)]）】」》":
            if ch in (")", "]"):
                pair = "(" if ch == ")" else "["
                if u.count(pair) >= u.count(ch):
                    break
            u = u[:-1]
            continue
        if ch == "}":
            if u.count("{") >= u.count("}"):
                break
            u = u[:-1]
            continue
        break
    return u or s


def jitter(lo=0.8, hi=2.0):
    time.sleep(random.uniform(lo, hi))


def safe_print(msg, stream=None, flush=False):
    """Print text safely even when console encoding (e.g., Windows cp1252) cannot encode CJK/Unicode."""
    target = stream if stream is not None else sys.stdout
    text = str(msg)
    try:
        print(text, file=target, flush=flush)
    except UnicodeEncodeError:
        enc = getattr(target, "encoding", None) or "ascii"
        safe_text = text.encode(enc, errors="replace").decode(enc, errors="replace")
        print(safe_text, file=target, flush=flush)


def ffmpeg_install_hint() -> str:
    """Return a concise one-line install command for ffmpeg/ffprobe on the current OS."""
    if os.name == "nt":
        return "winget install Gyan.FFmpeg"
    if sys.platform == "darwin":
        return "brew install ffmpeg"
    return "sudo apt install ffmpeg"


def require_ffmpeg(need_ffprobe: bool = True) -> None:
    """Ensure ffmpeg (and optionally ffprobe) are on PATH, or raise an actionable RuntimeError."""
    missing = []
    if not shutil.which("ffmpeg"):
        missing.append("ffmpeg")
    if need_ffprobe and not shutil.which("ffprobe"):
        missing.append("ffprobe")
    if missing:
        hint = ffmpeg_install_hint()
        extra = "（Windows 安装后如仍提示找不到，请新开一个终端窗口刷新 PATH）" if os.name == "nt" else ""
        raise RuntimeError(
            "未在系统 PATH 中找到 %s。请先安装：%s%s"
            % (" / ".join(missing), hint, extra)
        )


class FileLock:
    """Cross-process non-blocking single-instance file lock."""

    def __init__(self, path):
        self.path = str(path)
        self._fd = None

    def acquire(self) -> bool:
        if self._fd is not None:
            return True
        parent = os.path.dirname(self.path)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR)
        try:
            if msvcrt is not None:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            elif fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False

        try:
            os.lseek(fd, 0, os.SEEK_SET)
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        except OSError:
            pass
        self._fd = fd
        return True

    def release(self) -> None:
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        try:
            if msvcrt is not None:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            elif fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()
        return False


def append_log(log_path, msg, max_bytes=1024 * 1024):
    """Append UTF-8 timestamped log line with 1MB single-file rotation."""
    try:
        log_path = str(log_path)
        parent = os.path.dirname(log_path)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)
        if os.path.exists(log_path) and os.path.getsize(log_path) > max_bytes:
            try:
                os.replace(log_path, log_path + ".1")
            except OSError:
                pass
        line = "%s %s\n" % (datetime.now().strftime("[%Y-%m-%d %H:%M:%S]"), msg)
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


# ---------- Credentials ----------

def default_cred_path() -> Path:
    env_path = os.environ.get("BILIBILI_CRED_PATH", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    return Path.home() / ".bilibili-cli" / "credential.json"


def default_out_root(cwd=None, skill_root=None) -> Path:
    """Return default output root; redirect inside-skill-root runs to ~/video-digest-out."""
    env_out = os.environ.get("VIDEO_DIGEST_OUT", "").strip()
    if env_out:
        return Path(env_out).expanduser()
    cur = Path(cwd or Path.cwd()).resolve()
    root = Path(skill_root or Path(__file__).resolve().parent.parent).resolve()
    if cur == root or root in cur.parents:
        return Path.home() / "video-digest-out"
    return Path("./video-digest-out")


def _cookie_from_dict(c: dict) -> str:
    return "; ".join(
        f"{k}={v}"
        for k, v in (
            ("SESSDATA", c.get("sessdata", "")),
            ("bili_jct", c.get("bili_jct", "")),
            ("buvid3", c.get("buvid3", "")),
            ("buvid4", c.get("buvid4", "")),
            ("b_nut", c.get("b_nut", "")),
        )
        if v
    )


def load_cred(path=None):
    """Load Bilibili credentials from BILIBILI_COOKIE env or credential JSON. Raises BiliError if missing."""
    env_cookie = os.environ.get("BILIBILI_COOKIE", "").strip()
    if env_cookie:
        return {}, env_cookie
    target = Path(path).expanduser() if path else default_cred_path()
    if not target.exists():
        raise BiliError(f"凭证文件不存在: {target}")
    with open(target, encoding="utf-8") as f:
        c = json.load(f)
    return c, _cookie_from_dict(c)


def load_cred_optional(path=None):
    """Load Bilibili credentials if available; gracefully fall back to anonymous empty cookie."""
    env_cookie = os.environ.get("BILIBILI_COOKIE", "").strip()
    if env_cookie:
        return {}, env_cookie
    target = Path(path).expanduser() if path else default_cred_path()
    if not target.exists():
        return {}, ""
    try:
        with open(target, encoding="utf-8") as f:
            c = json.load(f)
        if not isinstance(c, dict):
            return {}, ""
        return c, _cookie_from_dict(c)
    except Exception:
        return {}, ""


def ff_headers(cookie=""):
    """CRLF-separated headers string for ffmpeg -headers (Referer required to avoid 403)."""
    return (
        f"Referer: {REFERER}/\r\n"
        f"User-Agent: {UA}\r\n"
        + (f"Cookie: {cookie}\r\n" if cookie else "")
    )


# ---------- HTTP API Client ----------

def _cooldown_seconds(rate_limit_cooldown):
    if isinstance(rate_limit_cooldown, (tuple, list)):
        lo = float(rate_limit_cooldown[0]) if len(rate_limit_cooldown) >= 1 else 0.0
        hi = float(rate_limit_cooldown[1]) if len(rate_limit_cooldown) >= 2 else lo
    else:
        lo = hi = float(rate_limit_cooldown or 0.0)
    if hi <= 0:
        return 0.0
    return random.uniform(max(0.0, lo), max(lo, hi))


def api(
    url,
    cookie="",
    referer=REFERER + "/",
    retries=2,
    timeout=25,
    rate_limit_cooldown=(90.0, 180.0),
):
    """GET JSON endpoint with retries, safe error decoding, and -799 cooldown."""
    last = None
    for i in range(retries + 1):
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": UA,
                "Referer": referer,
                "Cookie": cookie,
                "Accept": "application/json, text/plain, */*",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            if isinstance(data, dict) and data.get("code") == -352:
                return {**data, "_risk_controlled": True}
            if isinstance(data, dict) and data.get("code") == -799:
                if i < retries:
                    wait_s = _cooldown_seconds(rate_limit_cooldown)
                    if wait_s > 0:
                        time.sleep(wait_s)
                    last = data
                    continue
                return {**data, "_rate_limited": True}
            return data
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")[:200]
            last = {"_http": e.code, "body": body}
            if e.code in (403, 404, 412):
                return last
        except Exception as e:
            last = {"_err": str(e)[:200]}
        if i < retries:
            time.sleep(1.2 * (i + 1))
    return last or {"_err": "unknown"}


# ---------- Naming, Refs & Multi-part (?p=N) ----------

def out_name(bvid, title, n=60, page=1):
    """Deterministic sanitized output directory name with word-boundary truncation."""
    raw = re.sub(r'[\\/:*?"<>|]', "_", (title or "")).strip()
    if len(raw) > n:
        cut = raw[:n]
        for i in range(len(cut) - 1, max(0, len(cut) - 16), -1):
            if cut[i] in "，。！？、；：）】」》（）)]-—_ 　":
                cut = cut[:i]
                break
        raw = cut.rstrip()
    prefix = str(bvid or "").strip()
    if prefix and int(page or 1) > 1:
        prefix = f"{prefix}_P{int(page)}"
    name = ("%s_%s" % (prefix, raw)).strip("_")
    return (name or "video").rstrip().rstrip(".")


def already_processed(outdir, marker="index.md", min_bytes=512):
    """Check if output directory already contains a valid marker file."""
    p = os.path.join(str(outdir), marker)
    try:
        return os.path.exists(p) and os.path.getsize(p) >= min_bytes
    except Exception:
        return False


def frames_done(outdir, min_files=1):
    """Check if frames/ subdirectory already contains at least min_files images."""
    d = str(outdir)
    if not d.endswith("frames"):
        d = os.path.join(d, "frames")
    try:
        n = len([
            x for x in os.listdir(d)
            if x.lower().endswith((".jpg", ".jpeg", ".png"))
        ])
        return n >= min_files
    except Exception:
        return False


def normalize_frames(frames, representative_only=True):
    """Normalize list[dict] or list[(t, file)] into standard dict list."""
    out = []
    for item in (frames or []):
        if isinstance(item, dict):
            rep = item.get("representative", True)
            if representative_only and rep is False:
                continue
            f = item.get("file") or item.get("path")
            if not f:
                continue
            try:
                t = float(item.get("t") or 0.0)
            except (TypeError, ValueError):
                t = 0.0
            out.append({"t": t, "file": str(f), "representative": bool(rep)})
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            t_raw, f = item[0], item[1]
            if not f:
                continue
            try:
                t = float(t_raw or 0.0)
            except (TypeError, ValueError):
                t = 0.0
            out.append({"t": t, "file": str(f), "representative": True})
    return out


_HUMAN_TIME_RE = re.compile(
    r"^(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m)?(?:(\d+(?:\.\d+)?)s?)?$",
    re.I,
)


def _parse_human_time_param(val):
    """Parse URL timestamp values like '123', '123.5', '123s', '2m10s', '1h2m3s', '02:10', '1:02:10'."""
    s = str(val or "").strip()
    if not s or s.startswith("-"):
        return None
    if ":" in s:
        parts = s.split(":")
        if len(parts) not in (2, 3):
            return None
        try:
            nums = [float(p) for p in parts]
        except ValueError:
            return None
        if any(math.isnan(x) or math.isinf(x) or x < 0 for x in nums):
            return None
        if len(nums) == 2:
            m, sec_p = nums
            if sec_p >= 60:
                return None
            total = m * 60.0 + sec_p
        else:
            h, m, sec_p = nums
            if m >= 60 or sec_p >= 60:
                return None
            total = h * 3600.0 + m * 60.0 + sec_p
    else:
        if re.match(r"^\d+(?:\.\d+)?$", s):
            try:
                total = float(s)
            except ValueError:
                return None
        else:
            m = _HUMAN_TIME_RE.match(s)
            if not m or not any(m.groups()):
                return None
            h = float(m.group(1) or 0.0)
            mi = float(m.group(2) or 0.0)
            sc = float(m.group(3) or 0.0)
            total = h * 3600.0 + mi * 60.0 + sc
    if math.isnan(total) or math.isinf(total) or total <= 0.0 or total > 259200.0:
        return None
    return round(total, 2)


def parse_url_start_time(src):
    """Extract optional start/focus timestamp (seconds) from URL query or fragment."""
    s = extract_source(src)
    if not is_url(s):
        return None
    try:
        parsed = urllib.parse.urlparse(s)
        qs = urllib.parse.parse_qs(parsed.query)
    except Exception:
        return None

    for key in ("t", "start", "time_continue"):
        raw_vals = qs.get(key)
        if raw_vals:
            val = _parse_human_time_param(raw_vals[0])
            if val is not None:
                return val

    sp_vals = qs.get("start_progress")
    if sp_vals:
        try:
            ms_val = float(sp_vals[0])
            if not (math.isnan(ms_val) or math.isinf(ms_val)) and 0.0 < ms_val <= 259200000.0:
                return round(ms_val / 1000.0, 2)
        except (TypeError, ValueError):
            pass

    frag = (parsed.fragment or "").strip()
    if frag:
        m_f = re.search(r"(?:^|&)t=([^&#]+)", frag, re.I)
        if m_f:
            val = _parse_human_time_param(m_f.group(1))
            if val is not None:
                return val
    return None


def parse_bili_ref_full(src):
    """Extract (bvid, page, start_time) from a Bilibili URL or BV string; resolves b23.tv redirects."""
    s = extract_source(src)
    if "b23.tv" in s.lower():
        try:
            req = urllib.request.Request(s, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=15) as r:
                s = r.geturl()
        except Exception:
            pass
    m = re.search(r"(BV[0-9A-Za-z]{10})", s)
    bvid = m.group(1) if m else None
    page = 1
    try:
        parsed = urllib.parse.urlparse(s)
        qs = urllib.parse.parse_qs(parsed.query)
        raw_p = (qs.get("p") or [None])[0]
        if raw_p is not None and int(raw_p) >= 1:
            page = int(raw_p)
    except Exception:
        page = 1
    start_time = parse_url_start_time(s) if is_url(s) else None
    return bvid, page, start_time


def parse_bili_ref(src):
    """Extract (bvid, page) from a Bilibili URL or BV string; resolves b23.tv redirects."""
    bvid, page, _ = parse_bili_ref_full(src)
    return bvid, page


def parse_bili_collection_ref(src):
    """Parse Bilibili collection/season URLs -> (mid, season_id) or (None, None)."""
    s = extract_source(src)
    if not is_url(s) or not is_bili(s):
        return None, None
    try:
        parsed = urllib.parse.urlparse(s)
        host = (parsed.netloc or "").lower()
        path = parsed.path or ""
        qs = urllib.parse.parse_qs(parsed.query)
    except Exception:
        return None, None

    if "space.bilibili.com" in host:
        m_cd = re.match(r"^/(\d+)/channel/collectiondetail/?$", path, re.I)
        if m_cd:
            sid = (qs.get("sid") or [""])[0].strip()
            if sid.isdigit():
                return m_cd.group(1), sid
        m_ls = re.match(r"^/(\d+)/lists/(\d+)/?$", path, re.I)
        if m_ls:
            return m_ls.group(1), m_ls.group(2)
    m_list = re.match(r"^/list/(\d+)/?$", path, re.I)
    if m_list and "bilibili.com" in host:
        sid = (qs.get("sid") or [""])[0].strip()
        if sid.isdigit():
            return m_list.group(1), sid
    return None, None


def extract_bili_season_from_view(view):
    """Extract Bilibili collection/season info embedded in a video view response (zero extra API)."""
    us = (view or {}).get("ugc_season")
    if not isinstance(us, dict):
        return None
    season_id = str(us.get("id") or "").strip()
    mid = str(us.get("mid") or ((view or {}).get("owner") or {}).get("mid") or "").strip()
    title = str(us.get("title") or "").strip()
    episodes = []
    idx = 0
    for sec in (us.get("sections") or []):
        if not isinstance(sec, dict):
            continue
        for ep in (sec.get("episodes") or []):
            if not isinstance(ep, dict):
                continue
            bvid = str(ep.get("bvid") or "").strip()
            if not bvid:
                continue
            idx += 1
            arc = ep.get("arc") if isinstance(ep.get("arc"), dict) else {}
            ep_title = str(ep.get("title") or arc.get("title") or f"第{idx}集").strip()
            ep_dur = float(arc.get("duration") or (ep.get("page") or {}).get("duration") or 0.0)
            episodes.append({
                "page": idx,
                "bvid": bvid,
                "part": ep_title,
                "duration": ep_dur,
                "url": f"https://www.bilibili.com/video/{bvid}",
            })
    total = int(us.get("ep_count") or len(episodes))
    if not season_id and not episodes:
        return None
    return {
        "season_id": season_id,
        "mid": mid,
        "title": title or "B站合集",
        "total": total,
        "episodes": episodes,
    }


def get_bili_season_list(mid, season_id, cookie="", max_items=100):
    """Fetch public Bilibili season/collection archive list."""
    if not mid or not season_id:
        raise BiliError("缺少合集 mid 或 season_id")
    ps = max(1, min(100, int(max_items or 100)))
    d = api(
        f"https://api.bilibili.com/x/polymer/web-space/seasons_archives_list"
        f"?mid={mid}&season_id={season_id}&sort_reverse=false&page_num=1&page_size={ps}",
        cookie=cookie,
        retries=1,
        timeout=15,
    )
    if not isinstance(d, dict) or d.get("code") != 0:
        reason = (d or {}).get("message") or (d or {}).get("_err") or "获取合集失败"
        raise BiliError(f"获取 B 站合集失败（{reason}）: mid={mid}, sid={season_id}")
    data = d.get("data") or {}
    meta = data.get("meta") or {}
    archives = data.get("archives") or []
    pages = []
    total_dur = 0.0
    for idx, arc in enumerate(archives, 1):
        if not isinstance(arc, dict):
            continue
        bvid = str(arc.get("bvid") or "").strip()
        dur = float(arc.get("duration") or 0.0)
        total_dur += dur
        pages.append({
            "page": idx,
            "bvid": bvid,
            "part": str(arc.get("title") or bvid or f"#{idx}").strip(),
            "duration": dur,
            "url": f"https://www.bilibili.com/video/{bvid}" if bvid else "",
        })
    return {
        "ok": True,
        "mode": "list_pages",
        "list_kind": "bili_season",
        "mid": str(mid),
        "season_id": str(season_id),
        "title": str(meta.get("name") or meta.get("title") or "B站合集").strip(),
        "total_pages": int(meta.get("total") or len(pages)),
        "total_duration": round(total_dur, 1),
        "pages": pages,
    }


def parse_bvid(src):
    """Extract BV id from URL or string."""
    return parse_bili_ref(src)[0]


def pick_page_info(view, page=1):
    """Select matching part metadata from Bilibili view['pages'] for ?p=N."""
    req_page = max(1, int(page or 1))
    pages = (view or {}).get("pages") or []
    chosen = None
    for p in pages:
        if isinstance(p, dict) and p.get("page") == req_page:
            chosen = p
            break
    if chosen is None and pages and req_page <= len(pages) and isinstance(pages[req_page - 1], dict):
        chosen = pages[req_page - 1]
    if chosen is not None:
        return {
            "page": int(chosen.get("page") or req_page),
            "cid": chosen.get("cid") or (view or {}).get("cid"),
            "part": (chosen.get("part") or "").strip(),
            "duration": float(chosen.get("duration") or (view or {}).get("duration") or 0),
            "total_pages": len(pages),
        }
    return {
        "page": req_page if pages else 1,
        "cid": (view or {}).get("cid"),
        "part": "",
        "duration": float((view or {}).get("duration") or 0),
        "total_pages": len(pages) or 1,
    }


def extract_pages_list(view, include_single: bool = False) -> list:
    """Return normalized Bilibili multipage directory (empty for single-page unless include_single=True)."""
    raw_pages = (view or {}).get("pages") or []
    out = []
    view_cid = (view or {}).get("cid")
    view_dur = float((view or {}).get("duration") or 0)
    view_title = str((view or {}).get("title") or "").strip()
    for idx, p in enumerate(raw_pages):
        if not isinstance(p, dict):
            continue
        p_num = int(p.get("page") or (idx + 1))
        part = str(p.get("part") or "").strip() or view_title or f"P{p_num}"
        dur = float(p.get("duration") or view_dur or 0)
        out.append({
            "page": p_num,
            "cid": p.get("cid") or view_cid,
            "part": part,
            "duration": dur,
        })
    if not out and include_single and isinstance(view, dict) and view_cid:
        out.append({
            "page": 1,
            "cid": view_cid,
            "part": view_title or "P1",
            "duration": view_dur,
        })
    if (not include_single) and len(out) <= 1:
        return []
    return out


# ---------- Metadata ----------

def get_view_detail(bvid, cookie="", rate_limit_cooldown=(90.0, 180.0)):
    """Fetch video view metadata with structured permanent/transient error classification."""
    d = api(
        "https://api.bilibili.com/x/web-interface/view?bvid=%s" % bvid,
        cookie,
        rate_limit_cooldown=rate_limit_cooldown,
    )
    if isinstance(d, dict) and d.get("code") == 0 and d.get("data"):
        return d["data"], {"code": 0, "reason": "", "permanent": False}

    if not isinstance(d, dict):
        return None, {"code": None, "reason": "invalid response", "permanent": False}

    code = d.get("code") if d.get("code") is not None else d.get("_http")
    reason = str(
        d.get("message")
        or d.get("_err")
        or d.get("body")
        or (f"HTTP {d.get('_http')}" if d.get("_http") else "unknown")
    )[:200]
    permanent = bool(code in PERMANENT_VIEW_CODES)
    return None, {"code": code, "reason": reason, "permanent": permanent}


def get_view(bvid, cookie=""):
    data, _ = get_view_detail(bvid, cookie)
    return data


def get_view_or_raise(bvid, cookie=""):
    v, detail = get_view_detail(bvid, cookie)
    if not v:
        raise BiliError(
            "拿不到视频信息（%s）: %s" % (detail.get("reason") or "已失效或需要登录", bvid)
        )
    return v


# ---------- DASH Streams ----------

def _cdn_priority(url: str) -> int:
    """Rank Bilibili CDN URLs: 0=official upos/mirror, 1=normal, 2=slow PCDN fallback."""
    host = (urllib.parse.urlparse(str(url)).hostname or "").lower()
    if not host:
        return 1
    if (
        ".mcdn.bilivideo." in host
        or "szbdyd.com" in host
        or "pcdn" in host
        or re.fullmatch(r"\d+(?:\.\d+){3}", host)
    ):
        return 2
    if host.startswith("upos-") or (
        host.endswith((".bilivideo.com", ".bilivideo.cn")) and ("upos" in host or "mirror" in host)
    ):
        return 0
    return 1


def stream_urls(stream_dict):
    """Extract deduplicated [baseUrl, *backupUrl] list from a DASH stream item, prioritizing non-PCDN nodes."""
    if not isinstance(stream_dict, dict):
        return []
    raw = []
    for key in ("baseUrl", "base_url"):
        val = stream_dict.get(key)
        if val:
            raw.append(val)
    for key in ("backupUrl", "backup_url"):
        vals = stream_dict.get(key)
        if isinstance(vals, list):
            raw.extend(vals)
    seen = set()
    out = []
    for u in raw:
        s = str(u or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return sorted(out, key=_cdn_priority)


def playurl_dash(bvid, cid, cookie="", qn=1080):
    params = {"bvid": bvid, "cid": cid, "qn": qn, "fnval": 4048, "fnver": 0, "fourk": 1}
    d = wbi_api(
        "https://api.bilibili.com/x/player/wbi/playurl",
        params,
        cookie=cookie,
    )
    risk = isinstance(d, dict) and (d.get("_risk_controlled") or d.get("code") == -352)
    if not isinstance(d, dict) or d.get("code") != 0:
        d = api(
            "https://api.bilibili.com/x/player/playurl"
            "?bvid=%s&cid=%s&qn=%d&fnval=4048&fnver=0&fourk=1" % (bvid, cid, qn),
            cookie,
        )
        risk = risk or (isinstance(d, dict) and (d.get("_risk_controlled") or d.get("code") == -352))
    if not isinstance(d, dict) or d.get("code") != 0:
        if risk:
            print(
                "[warn] B 站播放地址接口触发 -352 风控（请检查 buvid3 或重新运行 bili_login.py 扫码）",
                file=sys.stderr,
            )
        return None
    return (d.get("data") or {}).get("dash")


SINGLE_HIGH_MAX_BYTES = 12 * 1024 * 1024
CLOSE_SIZE_MAX_BYTES = 20 * 1024 * 1024
CLOSE_SIZE_RATIO = 1.4
DYNAMIC_SINGLE_HIGH_MAX_BYTES = 45 * 1024 * 1024
SEEK_OVERHEAD_PER_FRAME_BYTES = 600 * 1024


def estimate_dash_bytes(stream_dict: dict, duration: float):
    """Estimate DASH video stream byte size from bandwidth * duration / 8, or None if unavailable."""
    if not isinstance(stream_dict, dict):
        return None
    try:
        bw = float(stream_dict.get("bandwidth") or 0)
        dur = float(duration or 0)
    except (TypeError, ValueError):
        return None
    if bw <= 0 or dur <= 0:
        return None
    return int(bw * dur / 8.0)


def should_prefer_single_high(size_low, size_high, same_stream: bool = False, est_frames=None) -> bool:
    """Return True when directly downloading the high stream once beats low-res probe + Range seeks."""
    if same_stream:
        return True
    try:
        sz_h = int(size_high) if size_high is not None else 0
    except (TypeError, ValueError):
        sz_h = 0
    try:
        sz_l = int(size_low) if size_low is not None else 0
    except (TypeError, ValueError):
        sz_l = 0

    if sz_h > 0 and sz_h <= SINGLE_HIGH_MAX_BYTES:
        return True
    if sz_h > 0 and sz_l > 0 and sz_h <= CLOSE_SIZE_MAX_BYTES and sz_h <= sz_l * CLOSE_SIZE_RATIO:
        return True
    try:
        nf = int(est_frames) if est_frames is not None else 0
    except (TypeError, ValueError):
        nf = 0
    if nf > 0 and sz_h > 0 and sz_l > 0 and sz_h <= DYNAMIC_SINGLE_HIGH_MAX_BYTES:
        est_dual = sz_l + nf * SEEK_OVERHEAD_PER_FRAME_BYTES
        if sz_h <= est_dual * 1.15:
            return True
    return False


def pick_streams(dash, cap_qn=QN_1080):
    """Pick lowest-res probe stream and highest-res capture stream up to cap_qn."""
    if not dash:
        return None, None
    vids = [x for x in (dash.get("video") or []) if stream_urls(x)]
    if not vids:
        return None, None

    def area(x):
        return int(x.get("width") or 0) * int(x.get("height") or 0)

    low = min(vids, key=area)
    cands = [x for x in vids if int(x.get("id") or 0) <= cap_qn] or vids
    high = max(cands, key=area)
    return low, high


def audio_url(bvid, cid, cookie=""):
    """Pick highest-bitrate audio URL (with backupUrl fallback)."""
    dash = playurl_dash(bvid, cid, cookie, qn=0)
    if not dash:
        return None
    al = [x for x in (dash.get("audio") or []) if stream_urls(x)]
    if not al:
        return None
    best = max(al, key=lambda x: x.get("bandwidth", 0))
    urls = stream_urls(best)
    return urls[0] if urls else None


# ---------- Subtitles (Bilibili + VTT/SRT) ----------

def fetch_subtitle_segments(url, cookie=""):
    """Fetch Bilibili JSON subtitle into [(from, to, content)]."""
    if not url:
        return []
    if url.startswith("//"):
        url = "https:" + url
    d = api(url, cookie)
    if not isinstance(d, dict) or "_err" in d or "_http" in d:
        body = d.get("body") if isinstance(d, dict) else d
    else:
        body = d.get("body")
    if not body:
        body = d if isinstance(d, list) else []
    segs = []
    for seg in body:
        if not isinstance(seg, dict):
            continue
        content = (seg.get("content") or "").strip()
        if not content:
            continue
        try:
            f = float(seg.get("from") or 0)
            t = float(seg.get("to") or 0)
        except (TypeError, ValueError):
            f, t = 0.0, 0.0
        segs.append((f, t, content))
    return segs


def fetch_subtitle_text(url, cookie=""):
    segs = fetch_subtitle_segments(url, cookie)
    return "".join(s[2] for s in segs), len(segs)


def _parse_ts(ts_str: str) -> float:
    """Parse HH:MM:SS.mmm or MM:SS.mmm (or comma decimal) into seconds."""
    s = ts_str.strip().replace(",", ".")
    parts = s.split(":")
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    if len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    return float(s)


_TS_LINE_RE = re.compile(
    r"^\s*(\d{1,2}:\d{2}(?::\d{2})?[.,]\d{3})\s*-->\s*(\d{1,2}:\d{2}(?::\d{2})?[.,]\d{3})"
)
_VTT_TAG_RE = re.compile(r"<[^>]+>")


def parse_vtt_srt(text: str):
    """Parse WebVTT or SRT subtitle text into [(start, end, clean_text)], deduplicating rolling captions."""
    if not text:
        return []
    lines = text.lstrip("\ufeff").splitlines()
    raw_cues = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i].strip()
        if not line or line.startswith(("WEBVTT", "Kind:", "Language:", "NOTE", "STYLE", "REGION")):
            if line.startswith(("NOTE", "STYLE", "REGION")):
                while i < n and lines[i].strip():
                    i += 1
            i += 1
            continue
        m = _TS_LINE_RE.match(line)
        if not m:
            # Possibly an SRT numeric cue index before timestamp line
            if line.isdigit() and i + 1 < n and _TS_LINE_RE.match(lines[i + 1].strip()):
                i += 1
                m = _TS_LINE_RE.match(lines[i].strip())
            else:
                i += 1
                continue
        start = _parse_ts(m.group(1))
        end = _parse_ts(m.group(2))
        i += 1
        cue_lines = []
        while i < n and lines[i].strip():
            cleaned = _VTT_TAG_RE.sub("", lines[i]).strip()
            cleaned = html.unescape(cleaned)
            if cleaned:
                cue_lines.append(cleaned)
            i += 1
        cue_text = " ".join(cue_lines).strip()
        cue_text = re.sub(r"\s+", " ", cue_text)
        if cue_text:
            raw_cues.append((start, end, cue_text))

    # Deduplicate rolling auto-captions (compare against previous full cue text)
    segs = []
    prev_raw = ""
    for f, t, content in raw_cues:
        if not segs:
            segs.append((f, t, content))
            prev_raw = content
            continue
        pf, pt, prev_emit = segs[-1]
        if content == prev_raw or content == prev_emit:
            segs[-1] = (pf, max(pt, t), prev_emit)
            continue
        if prev_raw and content.startswith(prev_raw) and len(content) > len(prev_raw):
            delta = content[len(prev_raw):].strip()
            prev_raw = content
            if delta:
                segs.append((f, t, delta))
            else:
                segs[-1] = (pf, max(pt, t), prev_emit)
            continue
        segs.append((f, t, content))
        prev_raw = content
    return segs


def _parse_ass_ts(ts_str: str) -> float:
    parts = ts_str.strip().replace(",", ".").split(":")
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    if len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    return float(ts_str)


_ASS_STYLE_RE = re.compile(r"\{[^}]*\}")


def parse_ass_ssa(text: str) -> list:
    """Parse ASS/SSA subtitle Dialogue lines into [(start, end, clean_text)]."""
    if not text:
        return []
    segs = []
    for raw_ln in text.lstrip("\ufeff").splitlines():
        ln = raw_ln.strip()
        if not ln.lower().startswith("dialogue:"):
            continue
        body = ln.split(":", 1)[1].lstrip()
        # ASS Dialogue has 9 comma-separated header fields before Text
        parts = body.split(",", 9)
        if len(parts) < 10:
            continue
        try:
            start = _parse_ass_ts(parts[1])
            end = _parse_ass_ts(parts[2])
        except Exception:
            continue
        if end <= start:
            end = start + 1.0
        txt = _ASS_STYLE_RE.sub("", parts[9])
        txt = txt.replace("\\N", " ").replace("\\n", " ").replace("\\h", " ")
        txt = re.sub(r"\s+", " ", txt).strip()
        if not txt:
            continue
        if segs and segs[-1][2] == txt and abs(start - segs[-1][0]) < 0.8:
            segs[-1] = (segs[-1][0], max(segs[-1][1], end), txt)
            continue
        segs.append((start, end, txt))
    segs.sort(key=lambda x: x[0])
    return segs


def parse_subtitle_text(text: str, ext: str = "") -> list:
    """Dispatch VTT/SRT vs ASS/SSA subtitle parsing."""
    ext_low = str(ext or "").strip().lower()
    if ext_low in (".ass", ".ssa") or (not ext_low and "[Script Info]" in (text or "")[:800]):
        return parse_ass_ssa(text)
    return parse_vtt_srt(text)


_PUNCT_ALL = "。！？!?；;…，,、：:."


def format_ts_label(sec: float, include_decimal: bool = False, force_hours: bool = False) -> str:
    """Format timestamp as MM:SS(.d) or H:MM:SS(.d) when >= 3600s or force_hours is set."""
    val = max(0.0, float(sec or 0.0))
    if force_hours or val >= 3600.0:
        h = int(val // 3600)
        rem = val - h * 3600
        m = int(rem // 60)
        s = rem - m * 60
        if include_decimal:
            return "%d:%02d:%04.1f" % (h, m, s)
        return "%d:%02d:%02d" % (h, m, int(s))
    m = int(val // 60)
    s = val - m * 60
    if include_decimal:
        return "%02d:%04.1f" % (m, s)
    return "%02d:%02d" % (m, int(s))


def _mmss(sec):
    return format_ts_label(sec, include_decimal=False, force_hours=False)


_VISUAL_CUE_ZH_RE = re.compile(
    r"看(?:一下)?这|看屏幕|如图|表格|图表|曲线|对比图|柱状图|折线图|代码|公式|架构图|流程图|示意图|演示一下|屏幕上|画面里|这里可以看到|大家看"
)
_VISUAL_CUE_EN_RE = re.compile(
    r"\b(?:look at|as shown|chart|table|diagram|formula|slide|demo|code)\b",
    re.I,
)


def extract_visual_cue_times(segments, min_gap_sec: float = 3.0) -> list:
    """Extract representative timestamps from subtitle cues referencing visuals across all durations."""
    if not segments:
        return []
    raw_pts = []
    for seg in segments:
        if isinstance(seg, dict):
            f = float(seg.get("from") if seg.get("from") is not None else seg.get("start") or 0.0)
            to = float(seg.get("to") if seg.get("to") is not None else seg.get("end") or f)
            txt = str(seg.get("content") if seg.get("content") is not None else seg.get("text") or "").strip()
        elif isinstance(seg, (list, tuple)) and len(seg) >= 3:
            f = float(seg[0] or 0.0)
            to = float(seg[1] if seg[1] is not None else f)
            txt = str(seg[2] or "").strip()
        else:
            continue
        if not txt:
            continue
        if _VISUAL_CUE_ZH_RE.search(txt) or _VISUAL_CUE_EN_RE.search(txt):
            t_cue = round(max(0.0, f + min(1.5, max(0.0, (to - f) * 0.3))), 2)
            raw_pts.append(t_cue)

    raw_pts.sort()
    out = []
    gap = max(0.5, float(min_gap_sec or 0.0))
    for t in raw_pts:
        if not out or (t - out[-1]) >= gap:
            out.append(t)
    return out


def _needs_space(prev_tail: str, cur_head: str) -> bool:
    if not prev_tail or not cur_head:
        return False
    return prev_tail.isascii() and prev_tail.isalnum() and cur_head.isascii() and cur_head.isalnum()


_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")


def _is_cjk_heavy(text: str) -> bool:
    non_ws = re.sub(r"\s+", "", str(text or ""))
    if not non_ws:
        return True
    cjk_cnt = len(_CJK_CHAR_RE.findall(non_ws))
    return (cjk_cnt / float(len(non_ws))) >= 0.25


def join_subtitle_text(segs) -> str:
    """Join subtitle segments cleanly, inserting spaces between ASCII/Latin words."""
    buf = []
    for seg in (segs or []):
        txt = str(seg[2] if isinstance(seg, (list, tuple)) and len(seg) >= 3 else (seg.get("content") or seg.get("text") or "") if isinstance(seg, dict) else "").strip()
        if not txt:
            continue
        if buf and (_needs_space(buf[-1][-1:], txt[:1]) or (buf[-1][-1:] in ",.!?;:" and txt[:1].isascii() and txt[:1].isalnum())):
            buf.append(" ")
        buf.append(txt)
    return "".join(buf)


def format_transcript_blocks(segs, comma_at=22, stop_at=48, para_chars=220, para_gap=2.0) -> list:
    """Format timed subtitle segments into structured blocks with start/end timestamps."""
    if not segs:
        return []
    sample_text = "".join(str(s[2] or "") for s in segs[:40])
    is_cjk = _is_cjk_heavy(sample_text)

    if not is_cjk:
        blocks = []
        buf = []
        buf_start = segs[0][0]
        buf_end = segs[0][1]
        para_chars_acc = 0
        prev_end = segs[0][1]
        eff_para_chars = max(int(para_chars or 220), 520)

        def _flush_non_cjk():
            nonlocal buf, para_chars_acc
            text = re.sub(r"\s+", " ", "".join(buf)).strip()
            if text:
                blocks.append({
                    "start": round(float(buf_start), 2),
                    "end": round(float(buf_end), 2),
                    "text": "[%s] %s" % (_mmss(buf_start), text),
                })
            buf, para_chars_acc = [], 0

        for i, (f, t, c) in enumerate(segs):
            c_clean = str(c or "").strip()
            if not c_clean:
                continue
            gap = f - prev_end if i else 0.0
            tail_char = buf[-1][-1:] if buf else ""
            if i and (
                gap >= max(para_gap, 2.5)
                or para_chars_acc >= eff_para_chars
                or (para_chars_acc >= 320 and tail_char in ".?!")
            ):
                _flush_non_cjk()
                buf_start = f
            if buf and not buf[-1].endswith((" ", "\t")):
                buf.append(" ")
            buf.append(c_clean)
            buf_end = t
            para_chars_acc += len(c_clean)
            prev_end = t
        _flush_non_cjk()
        return blocks

    blocks = []
    buf = []
    buf_start = segs[0][0]
    buf_end = segs[0][1]
    sent_chars = 0
    para_chars_acc = 0
    prev_end = segs[0][1]

    def close_sentence(mark):
        nonlocal sent_chars
        if buf and buf[-1][-1:] and buf[-1][-1] not in _PUNCT_ALL:
            buf.append(mark)
        sent_chars = 0

    def flush_para():
        nonlocal buf, para_chars_acc
        text = "".join(buf).strip()
        if text:
            blocks.append({
                "start": round(float(buf_start), 2),
                "end": round(float(buf_end), 2),
                "text": "[%s] %s" % (_mmss(buf_start), text),
            })
        buf, para_chars_acc = [], 0

    for i, (f, t, c) in enumerate(segs):
        gap = f - prev_end if i else 0.0
        if i and (gap >= para_gap or para_chars_acc >= para_chars):
            close_sentence("。")
            flush_para()
            buf_start = f
        if buf and _needs_space(buf[-1][-1:], c[:1]):
            buf.append(" ")
        buf.append(c)
        buf_end = t
        sent_chars += len(c)
        para_chars_acc += len(c)
        if sent_chars >= stop_at:
            close_sentence("。")
        elif sent_chars >= comma_at:
            close_sentence("，")
        prev_end = t
    close_sentence("。")
    flush_para()
    return blocks


def format_transcript(segs, comma_at=22, stop_at=48, para_chars=220, para_gap=2.0):
    """Format timed subtitle segments into readable timestamped paragraphs without ML models."""
    blocks = format_transcript_blocks(
        segs, comma_at=comma_at, stop_at=stop_at, para_chars=para_chars, para_gap=para_gap
    )
    return "\n\n".join(b["text"] for b in blocks)


def should_render_long_nav(duration: float, transcript_chars: int) -> bool:
    """Return True when video duration >= 20 min or transcript >= 8000 chars."""
    return float(duration or 0.0) >= 1200.0 or int(transcript_chars or 0) >= 8000


def build_long_video_sections(
    duration: float,
    transcript_blocks: list,
    chapters: list = None,
    frames: list = None,
    sheet_pages: list = None,
) -> list:
    """Build deterministic time sections linking transcript block ranges, frame counts, and contact sheets."""
    dur = float(duration or 0.0)
    if dur <= 0 and transcript_blocks:
        dur = float(transcript_blocks[-1].get("end") or transcript_blocks[-1].get("start") or 0.0)
    if dur <= 0:
        return []

    raw_spans = []
    valid_chs = []
    for ch in (chapters or []):
        if isinstance(ch, dict):
            try:
                st = max(0.0, float(ch.get("from") or 0.0))
            except (TypeError, ValueError):
                continue
            if st < dur:
                valid_chs.append((st, str(ch.get("title") or "").strip() or "章节"))
    # Deduplicate and sort by start time
    dedup_chs = []
    for st, ttl in sorted(valid_chs, key=lambda x: x[0]):
        if not dedup_chs or st - dedup_chs[-1][0] >= 1.0:
            dedup_chs.append((st, ttl))

    if len(dedup_chs) >= 2:
        if dedup_chs[0][0] >= 15.0:
            raw_spans.append((0.0, dedup_chs[0][0], "开场导入"))
        for idx, (st, ttl) in enumerate(dedup_chs):
            en = dedup_chs[idx + 1][0] if idx + 1 < len(dedup_chs) else dur
            if en <= st:
                continue
            if (en - st) > 900.0:
                n_sub = int(math.ceil((en - st) / 600.0))
                step = (en - st) / float(n_sub)
                for si in range(n_sub):
                    s0 = st + si * step
                    e0 = min(en, st + (si + 1) * step) if si < n_sub - 1 else en
                    raw_spans.append((s0, e0, f"{ttl} ({si + 1}/{n_sub})"))
            else:
                raw_spans.append((st, en, ttl))
    else:
        win = 600.0 if dur <= 5400.0 else 900.0
        cur = 0.0
        while cur < dur - 1e-6:
            nxt = min(dur, cur + win)
            # Avoid tiny trailing slice < 90s by merging with previous
            if dur - nxt > 0 and dur - nxt < 90.0:
                nxt = dur
            raw_spans.append((cur, nxt, ""))
            if nxt >= dur - 1e-6:
                break
            cur = nxt

    norm_frames = normalize_frames(frames or [], representative_only=True)
    pages = list(sheet_pages or [])
    blocks = list(transcript_blocks or [])
    sections = []
    n_secs = len(raw_spans)

    for idx, (s0, e0, preset_label) in enumerate(raw_spans):
        is_last = idx == n_secs - 1
        in_sec_block_idxs = []
        chars = 0
        first_snippet = ""
        for bi, blk in enumerate(blocks):
            bt = float(blk.get("start") or 0.0)
            in_bin = (s0 <= bt <= e0) if is_last else (s0 <= bt < e0)
            if in_bin:
                in_sec_block_idxs.append(bi)
                clean_txt = re.sub(r"^\[[^\]]+\]\s*", "", str(blk.get("text") or "")).strip()
                chars += len(clean_txt)
                if not first_snippet and clean_txt:
                    first_snippet = clean_txt[:24] + ("…" if len(clean_txt) > 24 else "")

        frame_cnt = 0
        for fr in norm_frames:
            ft = float(fr.get("t") or 0.0)
            if (s0 <= ft <= e0) if is_last else (s0 <= ft < e0):
                frame_cnt += 1

        matched_sheets = []
        for pg in pages:
            try:
                p_st = float(pg.get("start") or 0.0)
                p_en = float(pg.get("end") or p_st)
            except (TypeError, ValueError):
                continue
            if p_en >= s0 and p_st <= e0:
                pname = str(pg.get("name") or os.path.basename(str(pg.get("file") or ""))).strip()
                if pname and pname not in matched_sheets:
                    matched_sheets.append(pname)

        label = preset_label or first_snippet or f"第 {idx + 1} 段"
        sparse = bool((chars >= 1200 and frame_cnt <= 2) or ((e0 - s0) >= 480.0 and frame_cnt <= 1))
        sections.append({
            "index": idx + 1,
            "start": round(s0, 2),
            "end": round(e0, 2),
            "label": label,
            "chars": chars,
            "frame_count": frame_cnt,
            "sheets": matched_sheets,
            "block_start_idx": in_sec_block_idxs[0] if in_sec_block_idxs else None,
            "block_end_idx": in_sec_block_idxs[-1] if in_sec_block_idxs else None,
            "line_start": None,
            "line_end": None,
            "sparse": sparse,
        })

    return sections


def atomic_write(path, text, encoding="utf-8"):
    """PID-scoped temp file + fsync + os.replace; cleans up temp file on error."""
    path = str(path)
    parent = os.path.dirname(path)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    try:
        with open(tmp, "w", encoding=encoding, newline="\n") as f:
            f.write(text)
            f.flush()
            try:
                os.fsync(f.fileno())
            except (OSError, AttributeError):
                pass
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


_MD_STRUCT = (
    ("标题", r"^#\s+\S"),
    ("链接", r"^- (?:链接|来源)：\S"),
    ("字幕段", r"^## 字幕全文"),
)


def md_is_shell(md):
    m = re.search(r"## 字幕全文（(\d+) 字）", md)
    if m and int(m.group(1)) >= 10:
        return False
    d = re.search(r"## 简介\s*\n+(.*?)(?=\n## |\Z)", md, re.S)
    desc = d.group(1).strip() if d else ""
    return desc in ("", "-", "（无简介）")


def verify_archive(outdir, frames=None, segs=None, md_path=None, stats=None):
    """Verify archive consistency: frame files exist and are non-empty, md frame count & sections match."""
    problems = []
    outdir = str(outdir)

    if frames is not None:
        fdir = os.path.join(outdir, "frames")
        if not os.path.isdir(fdir):
            if frames:
                problems.append("帧目录不存在但清单里有 %d 张" % len(frames))
        else:
            missing = [f for _t, f in frames if not os.path.isfile(f)]
            if missing:
                problems.append(
                    "清单里有 %d 张帧文件不存在: %s"
                    % (len(missing), os.path.basename(missing[0]))
                )
            empty = [f for _t, f in frames if os.path.isfile(f) and os.path.getsize(f) == 0]
            if empty:
                problems.append("%d 张帧文件是 0 字节" % len(empty))

    if md_path and os.path.isfile(md_path):
        try:
            with open(md_path, "r", encoding="utf-8") as f:
                md = f.read()
            if frames and ("## 画面帧（%d 张）" % len(frames)) not in md:
                problems.append("md 里的帧数与实际不符（应为 %d）" % len(frames))
            missing = [k for k, pat in _MD_STRUCT if not re.search(pat, md, re.M)]
            if missing:
                problems.append("md 结构不全（缺 %s），像是写坏了" % "、".join(missing))
            elif stats is not None and md_is_shell(md):
                stats["shell"] = stats.get("shell", 0) + 1
        except Exception as e:
            problems.append("md 读不了: %s" % e)

    if segs:
        total = sum(len(s[2]) for s in segs)
        if total < 10 and stats is not None:
            stats["thin_sub"] = stats.get("thin_sub", 0) + 1

    return problems


def material_notice(ai_note="", source_kind="bilibili"):
    """Provenance notice separating raw material, mechanical processing, and AI inference."""
    if source_kind == "bilibili":
        raw_desc = (
            "平台接口返回的标题、UP、时长、简介与字幕"
            "（AI 字幕为平台自动转写，非人工校对）；原视频画面帧。"
        )
    elif source_kind == "douyin":
        raw_desc = (
            "抖音分享页公开接口返回的标题/文案、作者、时长与互动数据；"
            "原视频画面帧（无平台字幕时可结合画面硬字幕或可选 Whisper 核对）。"
        )
    elif source_kind == "douyin_images":
        raw_desc = "抖音图文作品公开接口返回的文案、作者、互动数据与高清原图。"
    elif source_kind == "url":
        raw_desc = "视频站点返回的元数据与字幕（自动字幕未经人工校对）；原视频画面帧。"
    else:
        raw_desc = "本地视频元数据、音轨/字幕（如有）及原视频画面帧。"

    lines = [
        "## 材料说明",
        "",
        "- **原始材料**：%s" % raw_desc,
        "- **加工内容**：字幕的分段与标点（按字数与停顿规则补入）；帧的时间选点、去重与联系表。",
    ]
    if ai_note:
        lines.append("- **AI 推断**：%s——引用前请回查原片对应时间点。" % ai_note)
    else:
        lines.append("- **AI 推断**：无。本档案不含摘要或结论，只有原始材料和机械加工。")
    lines.append("")
    return "\n".join(lines)


def _strip_query_param(url: str, param: str) -> str:
    """Remove a query parameter (e.g. 't') from a URL while preserving remaining params and order."""
    parsed = urllib.parse.urlsplit(str(url))
    if not parsed.query:
        return str(url)
    kept = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        if k.lower() != param.lower()
    ]
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(kept), parsed.fragment))


def bili_jump(url, seconds, page=1):
    """Build clickable timestamp URL for Bilibili (with ?p=N when needed) or YouTube."""
    if not url or not is_url(url):
        return ""
    sec = max(0, int(seconds))
    clean = _strip_query_param(str(url), "t")
    lower = clean.lower()
    if "youtube.com" in lower or "youtu.be" in lower:
        sep = "&" if "?" in clean else "?"
        return "%s%st=%ds" % (clean, sep, sec)
    if is_bili(clean):
        base = clean
        if int(page or 1) > 1 and not re.search(r"[?&]p=\d+", base):
            sep0 = "&" if "?" in base else "?"
            base = "%s%sp=%d" % (base, sep0, int(page))
        sep = "&" if "?" in base else "?"
        return "%s%st=%d" % (base, sep, sec)
    return ""


def line_at(segs, t, span=6.0, max_len=64):
    """Extract subtitle snippet around timestamp t (+/- span seconds)."""
    if not segs:
        return ""
    parts = [c for (f, _to, c) in segs if t - span <= f <= t + span]
    if not parts:
        return ""
    sep = " " if all(p.isascii() for p in parts) else ""
    text = sep.join(parts).strip()
    if len(text) > max_len:
        text = text[:max_len].rstrip() + "…"
    return text


def _has_cookie_key(cookie: str, name: str) -> bool:
    return bool(re.search(rf"(?:^|;\s*){re.escape(name)}=[^;\s]+", cookie or ""))


def fetch_bili_fingerprint(cookie: str = "", timeout: int = 10) -> dict:
    """Fetch buvid3/buvid4/b_nut device fingerprint via /x/frontend/finger/spi."""
    try:
        d = api("https://api.bilibili.com/x/frontend/finger/spi", cookie=cookie, retries=1, timeout=timeout)
        if isinstance(d, dict) and d.get("code") == 0:
            data = d.get("data") or {}
            b3 = str(data.get("b_3") or "").strip()
            b4 = str(data.get("b_4") or "").strip()
            if b3 and not b3.endswith("infoc"):
                b3 += "infoc"
            if b3 or b4:
                out = {"b_nut": str(int(time.time()))}
                if b3:
                    out["buvid3"] = b3
                if b4:
                    out["buvid4"] = b4
                return out
    except Exception:
        pass
    return {}


def ensure_anon_cookie(cookie: str = "") -> str:
    """Ensure cookie contains buvid3/buvid4/b_nut; fetch & cache fingerprint via /spi when missing."""
    global _ANON_BUVID_CACHE
    ck_in = (cookie or "").strip()
    if ck_in and _has_cookie_key(ck_in, "buvid3"):
        return ck_in

    fp_str = _ANON_BUVID_CACHE
    if fp_str is None:
        fp = fetch_bili_fingerprint(ck_in)
        parts = [f"{k}={fp[k]}" for k in ("buvid3", "buvid4", "b_nut") if fp.get(k)]
        fp_str = "; ".join(parts)
        if fp_str:
            _ANON_BUVID_CACHE = fp_str

    if not ck_in:
        return fp_str or ""
    if not fp_str:
        return ck_in

    extra = []
    for seg in fp_str.split("; "):
        key = seg.split("=", 1)[0].strip()
        if key and not _has_cookie_key(ck_in, key):
            extra.append(seg)
    return f"{ck_in}; {'; '.join(extra)}" if extra else ck_in


def extract_wbi_key(img_url: str, sub_url: str) -> str:
    """Derive 32-char WBI mixin key from img_url and sub_url."""
    img_key = str(img_url or "").rsplit("/", 1)[-1].split(".")[0]
    sub_key = str(sub_url or "").rsplit("/", 1)[-1].split(".")[0]
    raw = img_key + sub_key
    if not raw:
        return ""
    return "".join(raw[i] for i in _WBI_MIXIN_TAB if i < len(raw))[:32]


def _get_wbi_mixin_key_checked(cookie: str = ""):
    """Fetch and cache (30m) WBI mixin key, returning (key, risk_resp_or_none)."""
    now = time.time()
    if _WBI_KEY_CACHE["key"] and (now - float(_WBI_KEY_CACHE["ts"])) < 1800:
        return _WBI_KEY_CACHE["key"], None
    try:
        d = api("https://api.bilibili.com/x/web-interface/nav", cookie=cookie, retries=1, timeout=12)
        if isinstance(d, dict):
            if d.get("_risk_controlled") or d.get("code") == -352:
                return "", d
            wbi_img = (d.get("data") or {}).get("wbi_img") or {}
            key = extract_wbi_key(wbi_img.get("img_url", ""), wbi_img.get("sub_url", ""))
            if key:
                _WBI_KEY_CACHE["key"] = key
                _WBI_KEY_CACHE["ts"] = now
                return key, None
    except Exception:
        pass
    return "", None


def get_wbi_mixin_key(cookie: str = "") -> str:
    """Fetch and cache (30m) WBI mixin key from /x/web-interface/nav."""
    key, _ = _get_wbi_mixin_key_checked(cookie)
    return key


def wbi_sign_params(params: dict, mixin_key: str, wts: int = None) -> str:
    """Sign query params using Bilibili WBI algorithm (wts + filtered sorted md5 w_rid)."""
    p = dict(params or {})
    p["wts"] = int(time.time()) if wts is None else int(wts)
    cleaned = {
        k: "".join(ch for ch in str(v) if ch not in "!'()*")
        for k, v in sorted(p.items())
    }
    query = urllib.parse.urlencode(cleaned)
    w_rid = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
    cleaned["w_rid"] = w_rid
    return urllib.parse.urlencode(cleaned)


def wbi_api(base_url: str, params: dict, cookie: str = "", retries=2, timeout=25):
    """Call a WBI-protected Bilibili endpoint (falls back to unsigned query if mixin key unavailable)."""
    key, risk_resp = _get_wbi_mixin_key_checked(cookie)
    if risk_resp is not None:
        return risk_resp
    if key:
        qs = wbi_sign_params(params, key)
    else:
        qs = urllib.parse.urlencode(sorted((params or {}).items()))
    sep = "&" if "?" in base_url else "?"
    return api(f"{base_url}{sep}{qs}", cookie=cookie, retries=retries, timeout=timeout)


def parse_chapters_from_player_data(data: dict) -> list:
    """Parse view_points chapters from a Bilibili x/player/wbi/v2 data dict."""
    vps = (data or {}).get("view_points") or []
    out = []
    for vp in vps:
        if not isinstance(vp, dict):
            continue
        title = str(vp.get("content") or vp.get("title") or "").strip()
        f = float(vp.get("from") or 0)
        t = float(vp.get("to") or 0)
        if title or t > f:
            out.append({"from": f, "to": t, "title": title})
    out.sort(key=lambda x: x["from"])
    return out


def get_chapters(bvid, cid, cookie=""):
    """Fetch Bilibili view_points (video chapters). Returns sorted list of {from, to, title}."""
    if not bvid or not cid:
        return []
    try:
        d = wbi_api(
            "https://api.bilibili.com/x/player/wbi/v2",
            {"bvid": bvid, "cid": cid},
            cookie=cookie,
            retries=1,
            timeout=15,
        )
        if not isinstance(d, dict) or d.get("code") != 0:
            return []
        return parse_chapters_from_player_data(d.get("data") or {})
    except Exception:
        return []


def get_official_summary(bvid, cid, up_mid, cookie=""):
    """Fetch Bilibili platform AI summary & outline if available; returns None on unavailability."""
    if not bvid or not cid or not up_mid:
        return None
    try:
        d = wbi_api(
            "https://api.bilibili.com/x/web-interface/view/conclusion/get",
            {"bvid": bvid, "cid": cid, "up_mid": up_mid},
            cookie=cookie,
            retries=0,
            timeout=10,
        )
        if not isinstance(d, dict) or d.get("code") != 0:
            return None
        mr = (d.get("data") or {}).get("model_result") or {}
        if not isinstance(mr, dict):
            return None
        summary = str(mr.get("summary") or "").strip()
        outlines = []
        for sec in (mr.get("outline") or []):
            if not isinstance(sec, dict):
                continue
            pts = []
            for p in (sec.get("part_outline") or []):
                if not isinstance(p, dict):
                    continue
                content = str(p.get("content") or "").strip()
                if content:
                    pts.append({"timestamp": float(p.get("timestamp") or 0), "content": content})
            title = str(sec.get("title") or "").strip()
            if title or pts:
                outlines.append({
                    "title": title,
                    "timestamp": float(sec.get("timestamp") or 0),
                    "points": pts,
                })
        if not summary and not outlines:
            return None
        return {"summary": summary, "outline": outlines}
    except Exception:
        return None


def get_top_comments(aid, cookie="", limit=5, keep_raw=False):
    """Fetch pinned comment + top hot comments for errata, links, and TL;DRs."""
    if not aid:
        return []
    try:
        d = api(
            f"https://api.bilibili.com/x/v2/reply?type=1&oid={aid}&sort=2&ps={int(limit)}",
            cookie=cookie,
            retries=1,
            timeout=12,
        )
        if not isinstance(d, dict) or d.get("code") != 0:
            return []
        data = d.get("data") or {}
        out = []
        seen_ids = set()

        def _add(item, pinned):
            if not isinstance(item, dict):
                return
            rpid = item.get("rpid")
            if rpid is not None:
                if rpid in seen_ids:
                    return
                seen_ids.add(rpid)
            raw_msg = str(((item.get("content") or {}).get("message")) or "")
            text = re.sub(r"\s+", " ", raw_msg).strip()[:400]
            if not text:
                return
            author = str(((item.get("member") or {}).get("uname")) or "").strip()
            likes = int(item.get("like") or 0)
            entry = {"author": author, "likes": likes, "pinned": pinned, "text": text}
            if keep_raw:
                entry["_raw_text"] = raw_msg[:4000]
            out.append(entry)

        top = (data.get("upper") or {}).get("top")
        if top:
            _add(top, True)
        hot_count = 0
        for r in (data.get("replies") or []):
            before = len(out)
            _add(r, False)
            if len(out) > before:
                hot_count += 1
                if hot_count >= limit:
                    break
        return out
    except Exception:
        return []


_TS_TOKEN_RE = re.compile(
    r"(?<![\d:])(\d{1,2}[:：]\d{2}(?:[:：]\d{2})?)(?:\s*[-~～–至到]\s*(\d{1,2}[:：]\d{2}(?:[:：]\d{2})?))?(?![\d:])"
)


def _ts_str_to_sec(tok: str):
    parts = re.split(r"[:：]", str(tok or "").strip())
    if len(parts) not in (2, 3):
        return None
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return None
    if len(nums) == 2:
        m, s = nums
        if m < 0 or s < 0 or s >= 60:
            return None
        return float(m * 60 + s)
    h, m, s = nums
    if h < 0 or m < 0 or s < 0 or m >= 60 or s >= 60:
        return None
    return float(h * 3600 + m * 60 + s)


def _lis_len(vals: list) -> int:
    if not vals:
        return 0
    import bisect
    tails = []
    for v in vals:
        pos = bisect.bisect_left(tails, v)
        if pos == len(tails):
            tails.append(v)
        else:
            tails[pos] = v
    return len(tails)


def _clean_timeline_title(raw: str) -> str:
    s = re.sub(r"^[\s\-—–·•:：,，;；、/|【】\[\]()（）]+", "", str(raw or ""))
    s = re.sub(r"[\s\-—–·•:：,，;；、/|]+$", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:60]


def _has_min_title_chars(s: str) -> bool:
    return len(re.findall(r"[\u4e00-\u9fffA-Za-z0-9]", s)) >= 2


def extract_text_timeline(raw_text: str, duration: float = 0.0, source: str = "description") -> list:
    """Conservatively extract a chapter timeline from arbitrary text (description or comment).

    Supports both '02:15 Title' and 'Title 02:15' layouts while keeping strict anti-false-positive gates.
    """
    text = str(raw_text or "").strip()
    if not text:
        return []
    dur = float(duration or 0.0)

    def _collect_entries_from_text(chunk: str, mode: str = "auto", min_matches: int = 3):
        matches = list(_TS_TOKEN_RE.finditer(chunk))
        if len(matches) < min_matches:
            return []
        entries = []
        for idx, m in enumerate(matches):
            sec = _ts_str_to_sec(m.group(1))
            if sec is None or (dur > 0.0 and sec >= dur):
                continue
            end_sec = _ts_str_to_sec(m.group(2)) if m.group(2) else None
            prev_end = matches[idx - 1].end() if idx > 0 else 0
            next_start = matches[idx + 1].start() if idx + 1 < len(matches) else len(chunk)
            after_raw = chunk[m.end():next_start].splitlines()[0] if m.end() < next_start else ""
            before_raw = chunk[prev_end:m.start()].splitlines()[-1] if prev_end < m.start() else ""
            after_t = _clean_timeline_title(after_raw)
            before_t = _clean_timeline_title(before_raw)
            if mode == "after":
                title = after_t
            elif mode == "before":
                title = before_t
            else:
                title = after_t if _has_min_title_chars(after_t) else before_t
            if not _has_min_title_chars(title):
                continue
            if entries and abs(sec - entries[-1]["from"]) < 3.0:
                continue
            entries.append({
                "from": round(sec, 2),
                "to": round(end_sec, 2) if (end_sec is not None and end_sec > sec) else 0.0,
                "title": title,
            })
        return entries

    lines = [ln for ln in text.splitlines() if ln.strip()]
    entries = []
    if len(lines) >= 3:
        for ln in lines:
            lm = list(_TS_TOKEN_RE.finditer(ln))
            if not lm:
                continue
            if len(lm) == 1:
                m = lm[0]
                sec = _ts_str_to_sec(m.group(1))
                if sec is None or (dur > 0.0 and sec >= dur):
                    continue
                end_sec = _ts_str_to_sec(m.group(2)) if m.group(2) else None
                after_t = _clean_timeline_title(ln[m.end():])
                before_t = _clean_timeline_title(ln[:m.start()])
                title = after_t if _has_min_title_chars(after_t) else before_t
                if not _has_min_title_chars(title):
                    continue
                if entries and abs(sec - entries[-1]["from"]) < 3.0:
                    continue
                entries.append({
                    "from": round(sec, 2),
                    "to": round(end_sec, 2) if (end_sec is not None and end_sec > sec) else 0.0,
                    "title": title,
                })
            else:
                sub = _collect_entries_from_text(ln, mode="after", min_matches=1)
                if len(sub) < len(lm):
                    sub_b = _collect_entries_from_text(ln, mode="before", min_matches=1)
                    if len(sub_b) > len(sub):
                        sub = sub_b
                for e in sub:
                    if entries and abs(e["from"] - entries[-1]["from"]) < 3.0:
                        continue
                    entries.append(e)
    if len(entries) < 3:
        entries = _collect_entries_from_text(text, mode="after")
        if len(entries) < 3:
            entries_b = _collect_entries_from_text(text, mode="before")
            if len(entries_b) >= 3:
                entries = entries_b
        if len(entries) < 3:
            entries_a = _collect_entries_from_text(text, mode="auto")
            if len(entries_a) >= 3:
                entries = entries_a

    if len(entries) < 3:
        return []
    times_seq = [e["from"] for e in entries]
    if _lis_len(times_seq) < max(3, int(math.ceil(len(times_seq) * 0.8))):
        return []

    entries.sort(key=lambda x: x["from"])
    for i in range(len(entries)):
        if entries[i]["to"] <= entries[i]["from"]:
            if i + 1 < len(entries):
                entries[i]["to"] = entries[i + 1]["from"]
            elif dur > entries[i]["from"]:
                entries[i]["to"] = round(dur, 2)
    return [
        {
            "from": e["from"],
            "to": e["to"],
            "title": e["title"],
            "source": str(source or "description"),
        }
        for e in entries
    ]


def extract_comment_timeline(comments, duration: float = 0.0) -> list:
    """Conservatively extract a viewer-made chapter timeline from pinned/top comments.

    Supports both '02:15 Title' and 'Title 02:15' layouts while keeping strict anti-false-positive gates.
    """
    if not comments:
        return []
    candidates = []

    for cm in comments:
        if not isinstance(cm, dict):
            continue
        raw_text = str(cm.get("_raw_text") or cm.get("text") or "").strip()
        if not raw_text:
            continue
        entries = extract_text_timeline(raw_text, duration=duration, source="comment")
        if not entries:
            continue
        candidates.append((
            1 if cm.get("pinned") else 0,
            len(entries),
            int(cm.get("likes") or 0),
            str(cm.get("author") or "").strip(),
            int(cm.get("likes") or 0),
            entries,
        ))

    if not candidates:
        return []
    candidates.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
    _, _, _, author, likes, best = candidates[0]
    return [
        {
            "from": e["from"],
            "to": e["to"],
            "title": e["title"],
            "source": "comment",
            "author": author,
            "likes": likes,
        }
        for e in best
    ]


def _decompress_danmaku_bytes(data: bytes) -> str:
    for wbits in (-zlib.MAX_WBITS, 16 + zlib.MAX_WBITS, zlib.MAX_WBITS):
        try:
            return zlib.decompress(data, wbits).decode("utf-8", errors="replace")
        except Exception:
            continue
    return data.decode("utf-8", errors="replace")


def fetch_danmaku(cid, cookie="", timeout=10) -> list:
    """Fetch public Bilibili danmaku XML as [(time_sec, text), ...]; returns [] on any error."""
    if not cid:
        return []
    urls = [
        f"https://api.bilibili.com/x/v1/dm/list.so?oid={cid}",
        f"https://comment.bilibili.com/{cid}.xml",
    ]
    headers = {"User-Agent": UA, "Referer": "https://www.bilibili.com/"}
    if cookie:
        headers["Cookie"] = cookie
    for u in urls:
        try:
            req = urllib.request.Request(u, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
            if not raw:
                continue
            xml_text = _decompress_danmaku_bytes(raw)
            root = ET.fromstring(xml_text)
            items = []
            for d_el in root.findall("d"):
                p_attr = d_el.attrib.get("p") or ""
                if not p_attr:
                    continue
                try:
                    t_sec = float(p_attr.split(",", 1)[0])
                except ValueError:
                    continue
                txt = re.sub(r"\s+", " ", (d_el.text or "")).strip()
                if txt and t_sec >= 0.0:
                    items.append((t_sec, txt))
            if items:
                return items
        except Exception:
            continue
    return []


def detect_danmaku_peaks(danmaku, duration: float, max_peaks: int = 5) -> list:
    """Detect high-energy danmaku density spikes with short representative sample phrases."""
    dur = float(duration or 0.0)
    if not danmaku or len(danmaku) < 20 or dur < 15.0:
        return []

    if dur <= 120.0:
        bin_sec = 5.0
    elif dur <= 600.0:
        bin_sec = 10.0
    elif dur <= 1800.0:
        bin_sec = 15.0
    else:
        bin_sec = 20.0

    n_bins = max(1, int(math.ceil(dur / bin_sec)))
    bins = [[] for _ in range(n_bins)]
    for t_sec, txt in danmaku:
        if t_sec < 0.0 or t_sec > dur + 5.0:
            continue
        idx = min(n_bins - 1, max(0, int(t_sec // bin_sec)))
        bins[idx].append((t_sec, txt))

    start_bin = 1 if (dur > 30.0 and bin_sec >= 5.0 and n_bins > 2) else 0
    counts = [len(bins[i]) for i in range(start_bin, n_bins)]
    if not counts:
        return []
    sorted_c = sorted(counts)
    mid = len(sorted_c) // 2
    med = float(sorted_c[mid]) if len(sorted_c) % 2 == 1 else (sorted_c[mid - 1] + sorted_c[mid]) / 2.0
    mean = sum(counts) / float(len(counts))
    var = sum((c - mean) ** 2 for c in counts) / float(len(counts))
    std = math.sqrt(var)
    thr = max(5.0, med * 2.2, mean + 1.2 * std)

    ranked = []
    for i in range(start_bin, n_bins):
        c = len(bins[i])
        if c >= thr:
            b_start = round(i * bin_sec, 1)
            b_end = round(min(dur, (i + 1) * bin_sec), 1)
            if b_start < 5.0 and dur > 30.0:
                continue
            ranked.append((c, i, b_start, b_end))
    if not ranked:
        return []

    ranked.sort(key=lambda x: x[0], reverse=True)
    min_sep = max(bin_sec * 2.5, dur * 0.06)
    picked = []
    denom = max(med, mean, 1.0)
    for c, i, b_start, b_end in ranked:
        center = round((b_start + b_end) / 2.0, 1)
        if any(abs(center - p["t"]) < min_sep for p in picked):
            continue
        # Pick up to 3 concise non-repetitive sample phrases
        seen_norm = {}
        for _, txt in bins[i]:
            clean = str(txt or "").strip()[:20]
            if not clean:
                continue
            seen_norm[clean] = seen_norm.get(clean, 0) + 1
        samples = [
            k for k, _ in sorted(seen_norm.items(), key=lambda kv: (-kv[1], len(kv[0])))
        ][:3]
        picked.append({
            "t": center,
            "start": b_start,
            "end": b_end,
            "count": int(c),
            "ratio": round(float(c) / denom, 1),
            "samples": samples,
        })
        if len(picked) >= max(1, int(max_peaks)):
            break

    picked.sort(key=lambda x: x["t"])
    return picked


def _is_zh_lan(lan: str) -> bool:
    s = str(lan or "").lower()
    return s.startswith("zh") or s.startswith("ai-zh")


def _is_en_lan(lan: str) -> bool:
    s = str(lan or "").lower()
    return s.startswith("en") or s.startswith("ai-en")


def _emit_sub_warn(msg: str, warn_fn=None) -> None:
    if warn_fn:
        warn_fn(msg)
    else:
        print(msg, file=sys.stderr)


_SUB_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_SUB_WORD_RE = re.compile(r"[A-Za-z0-9]+")


def validate_subtitle_segments(segs, duration: float = 0.0, *, is_ai: bool = False):
    """Validate subtitle segments against duration overflow and extreme AI speech density.

    Returns (ok, code, reason).
    """
    if not segs:
        return False, "empty_subtitle", "字幕内容为空"
    dur_val = float(duration or 0.0)
    if dur_val > 0.0:
        max_end = max(float(s[1] or 0.0) for s in segs)
        limit = max(dur_val * 1.15 + 15.0, dur_val + 20.0)
        if max_end > limit:
            return (
                False,
                "bili_subtitle_mismatch",
                "字幕末尾时间戳(%.0fs)显著超出视频时长(%.0fs)，疑似串台已丢弃" % (max_end, dur_val),
            )
        if is_ai and dur_val >= 15.0:
            joined = "".join(str(s[2] or "") for s in segs)
            cjk_cnt = len(_SUB_CJK_RE.findall(joined))
            word_cnt = len(_SUB_WORD_RE.findall(joined))
            units = cjk_cnt + word_cnt
            if units >= 80 and (units / dur_val) > 16.0:
                return (
                    False,
                    "bili_subtitle_anomaly",
                    "AI 字幕密度异常(%.1f 词/秒，视频时长 %.0fs)，疑似串台已丢弃" % (units / dur_val, dur_val),
                )
    return True, "", ""


def _pick_valid_subtitle(
    subs: list,
    marker: str,
    cookie: str,
    dur_val: float,
    allow_dur_check_for_ai: bool,
    warn_fn,
    attempt: int,
    warnings_out: list = None,
):
    cc = [s for s in subs if not str(s.get("lan", "")).startswith("ai")]
    ai = [s for s in subs if str(s.get("lan", "")).startswith("ai")]
    for lang_pred in (_is_zh_lan, _is_en_lan):
        for bucket, label in ((cc, "CC字幕"), (ai, "AI字幕")):
            is_ai = label == "AI字幕"
            for s in bucket:
                lan = s.get("lan", "")
                sub_url = s.get("subtitle_url") or ""
                if not sub_url or not lang_pred(lan):
                    continue
                cid_in_url = marker in sub_url
                can_dur_check = (dur_val > 0) and (allow_dur_check_for_ai or not is_ai)
                if not cid_in_url and not can_dur_check:
                    _emit_sub_warn("    [warn] 字幕 URL 与 cid 不符，丢弃重试（第 %d 次）" % (attempt + 1), warn_fn)
                    if warnings_out is not None:
                        warnings_out.append({
                            "code": "bili_subtitle_mismatch",
                            "message": "字幕 URL 与当前分 P 的 cid 不符，已丢弃",
                        })
                    continue
                segs = fetch_subtitle_segments(sub_url, cookie)
                if segs:
                    # Validate duration & AI density regardless of cid_in_url to catch silent server mismatches.
                    ok_sub, w_code, w_msg = validate_subtitle_segments(segs, dur_val, is_ai=is_ai)
                    if not ok_sub:
                        _emit_sub_warn(
                            "    [warn] %s（第 %d 次）" % (w_msg, attempt + 1),
                            warn_fn,
                        )
                        if warnings_out is not None:
                            warnings_out.append({"code": w_code, "message": w_msg})
                        continue
                text = join_subtitle_text(segs)
                if text:
                    return text, label, lan, segs
                jitter(0.4, 1.0)
    return None


def get_subtitles_full(
    bvid,
    cid,
    aid=None,
    cookie="",
    warn_fn=None,
    duration=0.0,
    player_v2_out=None,
    warnings_out: list = None,
):
    """Fetch Bilibili subtitles: prioritize wbi/v2 with early stop on authoritative empty, fallback to player/v2."""
    if not cid:
        return "", "无字幕", "", []
    marker = str(cid)
    dur_val = float(duration or 0.0)
    attempt_warnings = []
    for attempt in range(3):
        d_wbi = wbi_api(
            "https://api.bilibili.com/x/player/wbi/v2",
            {"bvid": bvid, "cid": cid},
            cookie=cookie,
        )
        if isinstance(d_wbi, dict) and (d_wbi.get("_risk_controlled") or d_wbi.get("code") == -352):
            msg = "B 站字幕接口触发 -352 风控（可能缺少设备指纹 buvid3 或凭证异常，可重新运行 bili_login.py 扫码）"
            _emit_sub_warn("    [warn] " + msg, warn_fn)
            if warnings_out is not None:
                warnings_out.append({"code": "bili_risk_controlled", "message": msg})
            return "", "无字幕", "", []

        wbi_ok = isinstance(d_wbi, dict) and d_wbi.get("code") == 0
        if wbi_ok:
            if isinstance(player_v2_out, dict):
                player_v2_out["wbi_data"] = d_wbi.get("data") or {}
            subs = ((d_wbi.get("data") or {}).get("subtitle") or {}).get("subtitles") or []
            if subs:
                picked = _pick_valid_subtitle(
                    subs,
                    marker,
                    cookie,
                    dur_val,
                    allow_dur_check_for_ai=False,
                    warn_fn=warn_fn,
                    attempt=attempt,
                    warnings_out=attempt_warnings,
                )
                if picked is not None:
                    return picked
            else:
                if attempt >= 1:
                    if warnings_out is not None and attempt_warnings:
                        warnings_out.extend(attempt_warnings)
                    return "", "无字幕", "", []
                jitter(0.3, 0.7)
                continue
        else:
            d_v2 = api(
                "https://api.bilibili.com/x/player/v2?bvid=%s&cid=%s" % (bvid, cid),
                cookie,
            )
            if isinstance(d_v2, dict) and (d_v2.get("_risk_controlled") or d_v2.get("code") == -352):
                msg = "B 站字幕接口触发 -352 风控（可能缺少设备指纹 buvid3 或凭证异常，可重新运行 bili_login.py 扫码）"
                _emit_sub_warn("    [warn] " + msg, warn_fn)
                if warnings_out is not None:
                    warnings_out.append({"code": "bili_risk_controlled", "message": msg})
                return "", "无字幕", "", []
            if isinstance(d_v2, dict) and d_v2.get("code") == 0:
                subs_v2 = ((d_v2.get("data") or {}).get("subtitle") or {}).get("subtitles") or []
                if subs_v2:
                    picked = _pick_valid_subtitle(
                        subs_v2,
                        marker,
                        cookie,
                        dur_val,
                        allow_dur_check_for_ai=True,
                        warn_fn=warn_fn,
                        attempt=attempt,
                        warnings_out=attempt_warnings,
                    )
                    if picked is not None:
                        return picked

        if attempt < 2:
            jitter(1.0, 2.0)
    if warnings_out is not None and attempt_warnings:
        warnings_out.extend(attempt_warnings)
    return "", "无字幕", "", []


def get_subtitles(bvid, cid, aid=None, cookie=""):
    text, label, lan, _segs = get_subtitles_full(bvid, cid, aid, cookie)
    return text, label, lan


# ---------- Optional Whisper Transcription ----------

def prepare_cuda_dll():
    """Add NVIDIA cuBLAS / cudart DLL directories from active Python environment to PATH."""
    candidates = [os.path.join(sys.prefix, "Lib", "site-packages", "nvidia")]
    try:
        for sp in site.getsitepackages():
            candidates.append(os.path.join(sp, "nvidia"))
    except Exception:
        pass
    seen = set()
    for base in candidates:
        if not base or base in seen or not os.path.isdir(base):
            continue
        seen.add(base)
        for sub in ("cublas", "cuda_runtime", "cuda_nvrtc"):
            d = os.path.join(base, sub, "bin")
            if os.path.isdir(d) and d not in os.environ.get("PATH", ""):
                os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")


def whisper_transcribe_file(
    media_path,
    duration=0,
    model_size="base",
    language=None,
    log_fn=None,
):
    """Run optional faster-whisper on any audio/video file, preserving (start, end, text) segments."""
    def _log(msg):
        if log_fn:
            log_fn(msg)
        else:
            print(msg, file=sys.stderr)

    if not os.path.isfile(str(media_path)):
        return None, [], "", "媒体文件不存在"
    prepare_cuda_dll()
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        return None, [], "", "未安装 faster-whisper（可选依赖，请先 pip install faster-whisper）"

    try:
        _log("    [Whisper] 正在转录（%s 秒，模型 %s）..." % (int(duration or 0), model_size))
        try:
            model = WhisperModel(model_size, device="cuda", compute_type="float16")
        except Exception as e:
            _log("    [Whisper] CUDA 不可用，回退 CPU: %s" % str(e)[:80])
            model = WhisperModel(model_size, device="cpu", compute_type="int8")

        t0 = time.time()
        kw = {"beam_size": 3}
        if language:
            kw["language"] = language
        raw_segs, info = model.transcribe(str(media_path), **kw)
        segs = []
        for s in raw_segs:
            txt = (s.text or "").strip()
            if txt:
                segs.append((float(s.start), float(s.end), txt))
        del model
        detected_lan = getattr(info, "language", "") or (language or "")
        _log("    [Whisper] 转录耗时 %.1fs | 语种 %s | %d 段" % (time.time() - t0, detected_lan, len(segs)))
        full_text = "".join(x[2] for x in segs) if segs else ""
        if not full_text or len(full_text) < 4:
            return None, [], detected_lan, "转录结果为空"
        return full_text, segs, detected_lan, None
    except Exception as e:
        return None, [], "", "异常: %s" % str(e)[:150]


def whisper_transcribe(
    bvid,
    cid,
    duration=0,
    cookie="",
    model_size="base",
    language=None,
    log_fn=None,
):
    """Download Bilibili audio stream and transcribe with faster-whisper, preserving timestamps."""
    url = audio_url(bvid, cid, cookie)
    if not url:
        return None, [], "", "拿不到音频流"
    try:
        with tempfile.TemporaryDirectory() as tmp:
            audio = os.path.join(tmp, "a.m4a")
            r = subprocess.run(
                ["ffmpeg", "-v", "error", "-y", "-headers", ff_headers(cookie), "-i", url, "-c", "copy", audio],
                capture_output=True,
                timeout=180,
            )
            if not os.path.exists(audio) or os.path.getsize(audio) < 10240:
                return None, [], "", "音频下载失败: %s" % (r.stderr or b"")[:120]
            return whisper_transcribe_file(
                audio,
                duration=duration,
                model_size=model_size,
                language=language,
                log_fn=log_fn,
            )
    except Exception as e:
        return None, [], "", "异常: %s" % str(e)[:150]
