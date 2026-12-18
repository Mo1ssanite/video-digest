# -*- coding: utf-8 -*-
"""External URL adapter: optional yt-dlp metadata/streams/playlists and direct HTTP media probing."""
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import subprocess
import time
import urllib.parse
import urllib.request

import bili_common as bc
import douyin_common as dc

DIRECT_VIDEO_EXTS = {".mp4", ".m4v", ".webm", ".mkv", ".mov"}
DIRECT_AUDIO_EXTS = {".mp3", ".m4a", ".wav", ".flac", ".ogg", ".aac", ".opus"}

_RUNTIME_OPTS = {
    "cookies_from_browser": None,
    "cookies": None,
    "proxy": None,
}
_LAST_YTDLP_ERROR = ""


def set_runtime_options(cookies_from_browser=None, cookies=None, proxy=None) -> dict:
    """Set explicit CLI yt-dlp/proxy runtime overrides and return previous snapshot."""
    prev = dict(_RUNTIME_OPTS)
    _RUNTIME_OPTS["cookies_from_browser"] = cookies_from_browser
    _RUNTIME_OPTS["cookies"] = cookies
    _RUNTIME_OPTS["proxy"] = proxy
    return prev


def restore_runtime_options(snapshot: dict) -> None:
    """Restore previous runtime options snapshot."""
    if not isinstance(snapshot, dict):
        return
    for k in ("cookies_from_browser", "cookies", "proxy"):
        _RUNTIME_OPTS[k] = snapshot.get(k)


def get_runtime_options() -> dict:
    """Resolve explicit auth/proxy options (CLI overrides env; never reads browser cookies automatically)."""
    cfb = _RUNTIME_OPTS.get("cookies_from_browser")
    if cfb is None:
        cfb = os.environ.get("VIDEO_DIGEST_YTDLP_COOKIES_FROM_BROWSER", "")
    ck = _RUNTIME_OPTS.get("cookies")
    if ck is None:
        ck = os.environ.get("VIDEO_DIGEST_YTDLP_COOKIES", "")
    px = _RUNTIME_OPTS.get("proxy")
    if px is None:
        px = os.environ.get("VIDEO_DIGEST_PROXY", "")
    return {
        "cookies_from_browser": str(cfb or "").strip(),
        "cookies": str(ck or "").strip(),
        "proxy": str(px or "").strip(),
    }


def sanitize_proxy_for_display(proxy_url: str) -> str:
    """Strip embedded credentials from proxy URL before any display."""
    raw = str(proxy_url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urllib.parse.urlparse(raw)
        if parsed.username or parsed.password:
            host_port = parsed.hostname or ""
            if parsed.port:
                host_port = f"{host_port}:{parsed.port}"
            return urllib.parse.urlunparse((parsed.scheme, host_port, parsed.path, "", "", ""))
        return raw
    except Exception:
        return "(proxy configured)"


def _scrub_url_secrets(text: str) -> str:
    return re.sub(r"://[^/\s:@]+:[^/\s@]+@", "://***:***@", str(text or ""))


def ytdlp_extra_args() -> list:
    """Return explicit yt-dlp CLI flags (--cookies-from-browser / --cookies / --proxy); [] by default."""
    opts = get_runtime_options()
    args = []
    if opts["cookies_from_browser"]:
        args += ["--cookies-from-browser", opts["cookies_from_browser"]]
    if opts["cookies"]:
        ck_path = Path(opts["cookies"]).expanduser()
        if not ck_path.is_file():
            raise RuntimeError("指定的 cookies 文件不存在，请检查路径")
        args += ["--cookies", str(ck_path)]
    if opts["proxy"]:
        args += ["--proxy", opts["proxy"]]
    return args


def ffmpeg_proxy_env():
    """Return subprocess env with HTTP(S)_PROXY set when explicit proxy is configured, else None."""
    px = get_runtime_options().get("proxy", "")
    if not px:
        return None
    env = dict(os.environ)
    for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
        env[k] = px
    return env


def urlopen_with_proxy(req, timeout: int = 15):
    """Open urllib request using explicit proxy if configured, else default urllib.request.urlopen."""
    px = get_runtime_options().get("proxy", "")
    if px:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": px, "https": px}))
        return opener.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def classify_ytdlp_error(stderr_text: str) -> str:
    """Convert raw yt-dlp stderr into an actionable, secret-free diagnostic message."""
    raw = _scrub_url_secrets(str(stderr_text or "")).strip()
    low = raw.lower()
    if any(k in low for k in (
        "sign in to confirm", "not a bot", "confirm you're not a bot",
        "confirm you’re not a bot", "use --cookies", "login required",
        "age-restricted", "members-only", "private video",
    )):
        return (
            "触发站点登录或人机校验；如需访问请显式传入 --cookies-from-browser <chrome|edge|firefox> "
            "或 --cookies <cookies.txt>（也可设置 VIDEO_DIGEST_YTDLP_COOKIES），本工具不会自动读取浏览器 Cookie 或绕过验证码"
        )
    if any(k in low for k in (
        "proxy", "timed out", "timeout", "connection refused",
        "unable to download webpage", "network is unreachable", "failed to resolve",
    )):
        return (
            "网络连接或代理超时；如站点受限可显式配置 --proxy <url>（或环境变量 VIDEO_DIGEST_PROXY）重试"
        )
    if "unsupported url" in low:
        return "yt-dlp 暂不支持该链接格式，请检查链接是否公开且完整"
    if raw:
        return raw.splitlines()[-1][:220]
    return ""


def get_last_ytdlp_error() -> str:
    return _LAST_YTDLP_ERROR


def _call_run(run_fn, cmd, timeout=None, env=None):
    if env is not None:
        try:
            sig = inspect.signature(run_fn)
            if "env" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                return run_fn(cmd, timeout=timeout, env=env)
        except (TypeError, ValueError):
            pass
    return run_fn(cmd, timeout=timeout)


def _default_run(cmd, timeout=None, env=None):
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
    )


def _default_unlink(path: Path) -> None:
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


def _normalize_ytdlp_chapters(raw_chapters) -> list:
    out = []
    for ch in (raw_chapters or []):
        if not isinstance(ch, dict):
            continue
        try:
            start = float(ch.get("start_time") if ch.get("start_time") is not None else ch.get("from", 0.0))
        except (TypeError, ValueError):
            continue
        try:
            end = float(ch.get("end_time") if ch.get("end_time") is not None else ch.get("to", 0.0))
        except (TypeError, ValueError):
            end = 0.0
        title = str(ch.get("title") or ch.get("content") or "章节").strip()
        out.append({"from": max(0.0, start), "to": max(0.0, end), "title": title or "章节"})
    out.sort(key=lambda x: x["from"])
    return out


def ytdlp_meta(url, timeout=45, run_fn=None) -> dict:
    """Fetch metadata (including chapters & format streams) for a non-Bilibili URL via yt-dlp."""
    global _LAST_YTDLP_ERROR
    rfn = run_fn or _default_run
    extra = ytdlp_extra_args()
    try:
        r = rfn([
            "yt-dlp", "--dump-single-json", "--no-playlist",
            "--no-warnings", "--skip-download", *extra, str(url),
        ], timeout=timeout)
        if r.returncode != 0 or not (r.stdout or "").strip():
            _LAST_YTDLP_ERROR = classify_ytdlp_error(getattr(r, "stderr", ""))
            return {}
        d = json.loads(r.stdout)
        if not isinstance(d, dict):
            _LAST_YTDLP_ERROR = "yt-dlp 返回元数据格式无效"
            return {}
        _LAST_YTDLP_ERROR = ""
        return {
            "id": str(d.get("id") or "").strip(),
            "title": str(d.get("title") or "").strip(),
            "uploader": str(d.get("uploader") or d.get("channel") or "").strip(),
            "duration": float(d.get("duration") or 0),
            "description": str(d.get("description") or "").strip(),
            "webpage_url": str(d.get("webpage_url") or url).strip(),
            "chapters": _normalize_ytdlp_chapters(d.get("chapters")),
            "formats": d.get("formats") if isinstance(d.get("formats"), list) else [],
            "http_headers": d.get("http_headers") if isinstance(d.get("http_headers"), dict) else {},
            "extractor_key": str(d.get("extractor_key") or d.get("extractor") or "").strip(),
            "language": str(d.get("language") or "").strip(),
            "subtitles": d.get("subtitles") if isinstance(d.get("subtitles"), dict) else {},
            "automatic_captions": d.get("automatic_captions") if isinstance(d.get("automatic_captions"), dict) else {},
        }
    except FileNotFoundError:
        _LAST_YTDLP_ERROR = "未安装 yt-dlp（解析非 B 站链接需要安装 yt-dlp）"
        return {}
    except RuntimeError:
        raise
    except Exception as e:
        _LAST_YTDLP_ERROR = classify_ytdlp_error(str(e))
        return {}


def _pick_track_from_bucket(bucket: dict, lang_prefs: list):
    if not isinstance(bucket, dict) or not bucket:
        return None
    keys = list(bucket.keys())

    def _find_key(pref: str):
        p = pref.lower()
        for k in keys:
            if k.lower() == p:
                return k
        for k in keys:
            if k.lower().startswith(p + "-"):
                return k
        return None

    ordered_keys = []
    for pref in lang_prefs:
        if pref == "*":
            ordered_keys.extend(keys)
            continue
        k = _find_key(pref)
        if k and k not in ordered_keys:
            ordered_keys.append(k)

    for k in ordered_keys:
        tracks = bucket.get(k)
        if not isinstance(tracks, list):
            continue
        # Prefer vtt/srt with direct http(s) URL
        cands = [
            tr for tr in tracks
            if isinstance(tr, dict) and str(tr.get("url") or "").startswith(("http://", "https://"))
        ]
        if not cands:
            continue
        cands.sort(key=lambda tr: 0 if str(tr.get("ext") or "").lower() == "vtt" else (1 if str(tr.get("ext") or "").lower() == "srt" else 2))
        chosen = cands[0]
        ext = str(chosen.get("ext") or "").lower()
        if ext in ("vtt", "srt", "ass", "ssa"):
            return {"lan": k, "url": chosen["url"], "ext": ext}
    return None


def ytdlp_pick_subtitle_track(raw_meta: dict):
    """Select best subtitle track: manual subtitles strictly before auto-captions, preserving original language."""
    if not isinstance(raw_meta, dict):
        return None
    orig_lang = str(raw_meta.get("language") or "").strip().lower()
    orig_base = orig_lang.split("-", 1)[0] if orig_lang else ""
    hdrs = raw_meta.get("http_headers") if isinstance(raw_meta.get("http_headers"), dict) else {}

    manual_prefs = ["zh-Hans", "zh-CN", "zh", "en", "en-US", "en-GB"]
    if orig_base and orig_base not in ("zh", "en"):
        manual_prefs.extend([orig_lang, orig_base])
    manual_prefs.append("*")

    man = _pick_track_from_bucket(raw_meta.get("subtitles") or {}, manual_prefs)
    if man:
        man["is_auto"] = False
        man["headers"] = hdrs
        return man

    auto_prefs = []
    if orig_base:
        auto_prefs.extend([f"{orig_base}-orig", orig_lang, orig_base])
    if not orig_base or orig_base == "zh":
        auto_prefs.extend(["zh-Hans", "zh-CN", "zh"])
    auto_prefs.extend(["en-orig", "en", "en-US", "en-GB", "*"])

    auto = _pick_track_from_bucket(raw_meta.get("automatic_captions") or {}, auto_prefs)
    if auto:
        auto["is_auto"] = True
        auto["headers"] = hdrs
        return auto
    return None


def ytdlp_format_headers(headers_dict) -> str:
    """Format HTTP headers dictionary into ffmpeg -headers CRLF string."""
    if not isinstance(headers_dict, dict) or not headers_dict:
        return ""
    lines = []
    for k, v in headers_dict.items():
        ks = str(k or "").strip()
        vs = str(v or "").replace("\r", " ").replace("\n", " ").strip()
        if ks and vs:
            lines.append(f"{ks}: {vs}\r\n")
    return "".join(lines)


def _is_range_direct_format(fmt: dict) -> bool:
    if not isinstance(fmt, dict):
        return False
    u = str(fmt.get("url") or "").strip()
    if not (u.startswith("http://") or u.startswith("https://")):
        return False
    u_path = u.split("?", 1)[0].lower()
    if u_path.endswith(".m3u8") or u_path.endswith(".mpd"):
        return False
    proto = str(fmt.get("protocol") or "").strip().lower()
    if proto and proto not in ("http", "https"):
        return False
    vcodec = str(fmt.get("vcodec") or "").strip().lower()
    if vcodec == "none":
        return False
    return True


def _ytdlp_est_bytes(fmt: dict, duration: float):
    for key in ("filesize", "filesize_approx"):
        val = fmt.get(key)
        if val is not None:
            try:
                iv = int(val)
                if iv > 0:
                    return iv
            except (TypeError, ValueError):
                pass
    try:
        tbr = float(fmt.get("tbr") or fmt.get("vbr") or 0.0)
        if tbr > 0 and duration > 0:
            return int(tbr * 1000.0 * duration / 8.0)
    except (TypeError, ValueError):
        pass
    return None


def _ytdlp_codec_rank(fmt: dict) -> int:
    ext = str(fmt.get("ext") or "").lower()
    vc = str(fmt.get("vcodec") or "").lower()
    if ext == "mp4" or "avc" in vc or "h264" in vc:
        return 3
    if "vp9" in vc or ext == "webm":
        return 2
    if "av01" in vc or "av1" in vc:
        return 1
    return 0


def ytdlp_pick_streams(raw_meta: dict):
    """Select direct-HTTP low/high video streams from yt-dlp metadata; return None if unavailable."""
    if not isinstance(raw_meta, dict):
        return None
    formats = [f for f in (raw_meta.get("formats") or []) if _is_range_direct_format(f)]
    if not formats:
        return None

    dur = float(raw_meta.get("duration") or 0.0)
    mid_low = [f for f in formats if 240 <= int(f.get("height") or 0) <= 480]
    if mid_low:
        low = min(
            mid_low,
            key=lambda f: (abs(int(f.get("height") or 0) - 360), -_ytdlp_codec_rank(f), float(f.get("tbr") or 0.0)),
        )
    else:
        low = min(
            formats,
            key=lambda f: (int(f.get("height") or 99999), -_ytdlp_codec_rank(f), float(f.get("tbr") or 0.0)),
        )

    le1080 = [f for f in formats if 0 < int(f.get("height") or 0) <= 1080]
    if le1080:
        high = max(
            le1080,
            key=lambda f: (int(f.get("height") or 0), _ytdlp_codec_rank(f), float(f.get("tbr") or 0.0)),
        )
    else:
        high = min(
            formats,
            key=lambda f: (int(f.get("height") or 99999), -_ytdlp_codec_rank(f), -float(f.get("tbr") or 0.0)),
        )

    low_url = str(low.get("url") or "").strip()
    high_url = str(high.get("url") or "").strip()
    if not low_url or not high_url:
        return None

    base_headers = raw_meta.get("http_headers") if isinstance(raw_meta.get("http_headers"), dict) else {}
    low_hdrs = dict(base_headers)
    if isinstance(low.get("http_headers"), dict):
        low_hdrs.update(low["http_headers"])
    high_hdrs = dict(base_headers)
    if isinstance(high.get("http_headers"), dict):
        high_hdrs.update(high["http_headers"])

    est_low = _ytdlp_est_bytes(low, dur)
    est_high = _ytdlp_est_bytes(high, dur)
    same_stream = low_url == high_url
    if dur <= 15.0:
        est_frames = 8
    elif dur <= 30.0:
        est_frames = 12
    elif dur <= 60.0:
        est_frames = 18
    elif dur <= 1200.0:
        est_frames = 40
    elif dur <= 2700.0:
        est_frames = 54
    elif dur <= 5400.0:
        est_frames = 72
    else:
        est_frames = 90
    prefer_single_high = bc.should_prefer_single_high(est_low, est_high, same_stream=same_stream, est_frames=est_frames)

    def _fmt_q(f):
        w, h = int(f.get("width") or 0), int(f.get("height") or 0)
        return f"{w}x{h}" if (w and h) else (f"{h}p" if h else str(f.get("format_id") or "unknown"))

    low_ext = str(low.get("ext") or "mkv").strip().lower() or "mkv"
    high_ext = str(high.get("ext") or "mkv").strip().lower() or "mkv"
    if low_ext not in ("mp4", "webm", "mkv", "mov"):
        low_ext = "mkv"
    if high_ext not in ("mp4", "webm", "mkv", "mov"):
        high_ext = "mkv"

    return {
        "low_url": low_url,
        "high_url": high_url,
        "low_ext": low_ext,
        "high_ext": high_ext,
        "low_q": _fmt_q(low),
        "high_q": _fmt_q(high),
        "low_headers": ytdlp_format_headers(low_hdrs),
        "high_headers": ytdlp_format_headers(high_hdrs),
        "width": int(high.get("width") or low.get("width") or 0),
        "height": int(high.get("height") or low.get("height") or 0),
        "duration": dur,
        "same_stream": same_stream,
        "prefer_single_high": prefer_single_high,
        "est_low_bytes": est_low,
        "est_high_bytes": est_high,
    }


def ytdlp_download_probe(stream_url, dst, headers="", retries=2, timeout=180, run_fn=None, unlink_fn=None):
    """Download direct HTTP video stream via ffmpeg stream copy (preserves source container)."""
    url = str(stream_url or "").strip()
    if not url:
        raise RuntimeError("外链探路流地址为空")
    rfn = run_fn or _default_run
    ufn = unlink_fn or _default_unlink
    ff_env = ffmpeg_proxy_env()
    dst = Path(dst)
    last = ""
    for attempt in range(max(1, retries)):
        ufn(dst)
        cmd = ["ffmpeg", "-v", "error", "-y"]
        if headers:
            cmd += ["-headers", headers]
        cmd += ["-i", url, "-c", "copy", str(dst)]
        try:
            r = _call_run(rfn, cmd, timeout=timeout, env=ff_env)
            if dst.exists() and dst.stat().st_size >= 10240:
                return dst
            last = _scrub_url_secrets((r.stderr or "").strip())[:300] or f"exit={r.returncode}"
        except subprocess.TimeoutExpired:
            last = f"timeout ({timeout}s)"
        ufn(dst)
        if attempt < retries - 1:
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"外链探路流下载失败（已试 {retries} 次）: {last}")


def url_folder_name(url, meta=None) -> str:
    """Build a collision-free output folder name for non-Bilibili URLs."""
    m = meta or {}
    vid_id = str(m.get("id") or "").strip()
    title = str(m.get("title") or "").strip()
    if vid_id or title:
        return bc.out_name(vid_id, title)
    h = hashlib.sha1(str(url).encode("utf-8", errors="ignore")).hexdigest()[:10]
    return f"url_{h}"


def fetch_url(url, workdir, quality="low", timeout=600, run_fn=None):
    rfn = run_fn or _default_run
    extra = ytdlp_extra_args()
    workdir.mkdir(parents=True, exist_ok=True)
    tmpl = str(workdir / ("probe.%(ext)s" if quality == "low" else "full.%(ext)s"))
    fmt = (
        "worst[ext=mp4]/worst"
        if quality == "low"
        else "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080]/best"
    )
    cmd = [
        "yt-dlp", "-f", fmt, "-o", tmpl, "--no-playlist", "--no-warnings",
        "--no-part", "--force-overwrites", *extra,
    ]
    if quality == "high":
        cmd += ["--merge-output-format", "mp4"]
    cmd.append(url)
    try:
        r = rfn(cmd, timeout=timeout)
    except FileNotFoundError:
        raise RuntimeError("未安装 yt-dlp（解析非 B 站链接需要安装 yt-dlp）")
    if r.returncode != 0:
        diag = classify_ytdlp_error(getattr(r, "stderr", ""))
        raise RuntimeError(f"下载失败({quality}): {diag or _scrub_url_secrets(r.stderr.strip())[:400]}")
    files = sorted(
        workdir.glob("probe.*" if quality == "low" else "full.*"),
        key=lambda p: p.stat().st_size,
        reverse=True,
    )
    if not files:
        raise RuntimeError(f"下载完成但找不到输出文件: {workdir}")
    return files[0]


# ---------- Direct HTTP Media & Playlist Support ----------

def is_direct_media_url(url: str) -> bool:
    """Return True for direct HTTP(S) media file URLs (excluding Bilibili/Douyin pages)."""
    s = str(url or "").strip()
    if not bc.is_url(s):
        return False
    if bc.is_bili(s) or dc.is_douyin(s):
        return False
    parsed = urllib.parse.urlparse(s)
    path_low = parsed.path.lower()
    ext = Path(path_low).suffix
    return ext in DIRECT_VIDEO_EXTS or ext in DIRECT_AUDIO_EXTS


def probe_direct_http_media(url: str, timeout: int = 12):
    """Probe a direct HTTP(S) media URL using a 64KB Range GET (no yt-dlp required)."""
    u = str(url or "").strip()
    if not is_direct_media_url(u):
        return None
    ext = Path(urllib.parse.urlparse(u).path.lower()).suffix
    hdrs = {"User-Agent": bc.UA, "Range": "bytes=0-65535"}
    req = urllib.request.Request(u, headers=hdrs)
    try:
        with urlopen_with_proxy(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if status not in (200, 206):
                return None
            ct = (resp.headers.get("Content-Type") or "").lower()
            if "text/html" in ct:
                return None
            head = resp.read(65536)
            if not head:
                return None
            cr = resp.headers.get("Content-Range") or ""
            ar = (resp.headers.get("Accept-Ranges") or "").lower()
            accept_ranges = bool(status == 206 or "bytes" in ar or bool(cr))
            m_sz = re.search(r"/(\d+)$", cr)
            if m_sz:
                filesize = int(m_sz.group(1))
            else:
                cl = resp.headers.get("Content-Length") or ""
                filesize = int(cl) if cl.isdigit() else None

            is_audio = bool(ext in DIRECT_AUDIO_EXTS or ct.startswith("audio/"))
            if is_audio:
                if not (ct.startswith("audio/") or "octet-stream" in ct or ext in DIRECT_AUDIO_EXTS):
                    return None
                media_kind = "audio"
                w = h = codec = None
            else:
                is_ebml = head.startswith(b"\x1a\x45\xdf\xa3")
                is_mp4 = b"ftyp" in head[:64]
                if not (is_mp4 or is_ebml or ct.startswith("video/") or "octet-stream" in ct):
                    return None
                media_kind = "video"
                w, h, codec = dc.probe_mp4_header(head) if is_mp4 else (None, None, None)

            final_url = resp.geturl() or u
            prefer_single_high = (
                bc.should_prefer_single_high(filesize, filesize, same_stream=True)
                if media_kind == "video" else False
            )
            return {
                "media_kind": media_kind,
                "url": u,
                "final_url": final_url,
                "ext": ext.lstrip(".") or ("mp3" if is_audio else "mp4"),
                "width": int(w or 0),
                "height": int(h or 0),
                "codec": codec or "",
                "filesize": filesize,
                "accept_ranges": accept_ranges,
                "prefer_single_high": prefer_single_high,
                "headers": ytdlp_format_headers({"User-Agent": bc.UA}),
            }
    except Exception:
        return None


def direct_media_folder_name(url: str) -> str:
    """Build a collision-free output folder name for direct HTTP(S) media URLs."""
    raw = str(url or "").strip()
    parsed = urllib.parse.urlparse(raw)
    qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
    for k in ("t", "start", "time_continue", "start_progress"):
        qs.pop(k, None)
    clean_q = urllib.parse.urlencode(sorted((k, v) for k, vals in qs.items() for v in vals))
    norm = urllib.parse.urlunparse((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path, "", clean_q, ""))
    h8 = hashlib.sha1(norm.encode("utf-8", errors="ignore")).hexdigest()[:8]
    raw_stem = urllib.parse.unquote(Path(parsed.path).stem) or "media"
    return bc.out_name(f"url_{h8}", raw_stem)


def is_playlist_url(url: str, strict_only_playlist: bool = False) -> bool:
    """Detect external playlist URLs.

    - strict_only_playlist=True: match pure playlist pages (auto directory mode).
    - strict_only_playlist=False: also match watch?v=...&list=... (explicit --list-pages).
    """
    s = str(url or "").strip()
    if not bc.is_url(s) or bc.is_bili(s) or dc.is_douyin(s):
        return False
    try:
        parsed = urllib.parse.urlparse(s)
        path_low = parsed.path.lower()
        qs = urllib.parse.parse_qs(parsed.query)
    except Exception:
        return False
    has_list = bool((qs.get("list") or [""])[0].strip())
    has_video = bool((qs.get("v") or [""])[0].strip())
    if not has_list:
        return False
    if strict_only_playlist:
        return bool(path_low.rstrip("/").endswith("/playlist") or not has_video)
    return True


def ytdlp_playlist_items(url: str, timeout: int = 45, max_items: int = 200, run_fn=None) -> dict:
    """Fetch flat playlist entries via yt-dlp without downloading any video."""
    rfn = run_fn or _default_run
    extra = ytdlp_extra_args()
    cmd = [
        "yt-dlp",
        "--flat-playlist",
        "--dump-single-json",
        "--no-warnings",
        "--playlist-end", str(max(1, int(max_items))),
        *extra,
        str(url),
    ]
    try:
        r = rfn(cmd, timeout=timeout)
    except FileNotFoundError:
        raise RuntimeError("未安装 yt-dlp（解析外部播单链接需要安装 yt-dlp）")
    if r.returncode != 0 or not (r.stdout or "").strip():
        diag = classify_ytdlp_error(getattr(r, "stderr", ""))
        raise RuntimeError(f"获取播单目录失败: {diag or _scrub_url_secrets(r.stderr or '').strip()[:300]}")
    d = json.loads(r.stdout)
    if not isinstance(d, dict):
        raise RuntimeError("播单返回数据格式无效")
    entries = d.get("entries") or []
    pages = []
    total_dur = 0.0
    for idx, item in enumerate(entries, 1):
        if not isinstance(item, dict):
            continue
        vid_id = str(item.get("id") or "").strip()
        item_url = str(item.get("url") or item.get("webpage_url") or "").strip()
        if item_url and not bc.is_url(item_url) and vid_id:
            if "youtube" in str(url).lower() or "youtu.be" in str(url).lower():
                item_url = f"https://www.youtube.com/watch?v={vid_id}"
        dur = float(item.get("duration") or 0.0)
        total_dur += dur
        pages.append({
            "page": idx,
            "id": vid_id,
            "part": str(item.get("title") or vid_id or f"#{idx}").strip(),
            "duration": dur,
            "url": item_url,
        })
    return {
        "ok": True,
        "mode": "list_pages",
        "list_kind": "playlist",
        "title": str(d.get("title") or "外部播单").strip(),
        "author": str(d.get("uploader") or d.get("channel") or "").strip(),
        "total_pages": len(pages),
        "total_duration": round(total_dur, 1),
        "pages": pages,
    }
