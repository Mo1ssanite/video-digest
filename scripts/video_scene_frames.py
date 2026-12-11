# -*- coding: utf-8 -*-
"""
Video keyframe extraction: block-max change detection -> stable-frame snapping -> full-res seek.

Design principles:
1. Decouple probing and frame extraction: scan a low-res probe stream to locate scene changes,
   then range-seek only the selected timestamps on the 1080p stream.
2. Score by 8x8 block maximum instead of full-frame average so small local edits
   (e.g. circling a point on a slide, UI popups) are not diluted.
3. Adaptive percentile threshold + coverage guard + stable-frame snapping (avoid transition blur).
4. Auto-detect portrait vs landscape orientation for contact sheets without stretching.

Usage:
    python video_scene_frames.py <video_path_or_url> [-o out_dir] [--json]
    python video_scene_frames.py "https://www.bilibili.com/video/BVxxxx" --dry
    python video_scene_frames.py in.mp4 --max-frames 40 --min-gap 8
"""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bili_common as bc
import douyin_common as dc

DEFAULT_OUT = bc.default_out_root()

_COOKIE = None
_LOG_TO_STDERR = False


def log(msg):
    bc.safe_print(msg, stream=sys.stderr if _LOG_TO_STDERR else sys.stdout)


def _cookie():
    """Lazy-load optional Bilibili cookie; auto-refresh if needed (24h throttle) and fill buvid3."""
    global _COOKIE
    if _COOKIE is None:
        if not os.environ.get("BILIBILI_COOKIE", "").strip():
            try:
                import bili_login as bl
                bl.maybe_auto_refresh(log_fn=log)
            except Exception:
                pass
        _, ck = bc.load_cred_optional()
        _COOKIE = bc.ensure_anon_cookie(ck)
    return _COOKIE


# ---------- Subprocess Helpers ----------

def run(cmd, timeout=None):
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def probe(path):
    """Read local video metadata via ffprobe. Returns dict or None."""
    r = run([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height,r_frame_rate,avg_frame_rate,duration:format=duration",
        "-of", "json", str(path),
    ], timeout=60)
    try:
        d = json.loads(r.stdout)
        st = d["streams"][0]
    except Exception:
        return None
    dur = d.get("format", {}).get("duration") or st.get("duration") or 0
    fps_s = st.get("avg_frame_rate") or st.get("r_frame_rate") or "0/1"
    try:
        num, den = fps_s.split("/")
        fps = float(num) / float(den) if float(den) else 0.0
    except Exception:
        fps = 0.0
    return {
        "width": st.get("width"),
        "height": st.get("height"),
        "fps": round(fps, 3),
        "duration": round(float(dur), 2),
    }


def is_url(s):
    return bc.is_url(s)


def is_bili(s):
    return bc.is_bili(s)


# ---------- Bilibili Path ----------

def stream_duration(stream_url, headers, fallback=0.0):
    """Read real remote stream duration via ffprobe (moov only) to avoid API integer rounding."""
    try:
        r = run([
            "ffprobe", "-v", "error", "-headers", headers,
            "-show_entries", "format=duration",
            "-of", "csv=p=0", stream_url,
        ], timeout=45)
        d = float((r.stdout or "").strip().split("\n")[0])
        if d > 0:
            return d
    except Exception:
        pass
    return float(fallback or 0.0)


def bili_prepare(src, view=None):
    """Fetch Bilibili metadata and low/high DASH stream URLs (supports ?p=N and pre-fetched view)."""
    bvid, page = bc.parse_bili_ref(src)
    if not bvid:
        raise bc.BiliError("从链接里认不出 BV 号: %s" % src)
    if view is None:
        view = bc.get_view(bvid, _cookie())
    if not view:
        raise bc.BiliError("拿不到视频信息（已失效或需要登录）: %s" % bvid)

    page_info = bc.pick_page_info(view, page=page)
    cid = page_info.get("cid")
    dash = bc.playurl_dash(bvid, cid, _cookie(), qn=bc.QN_1080)
    if not dash:
        raise bc.BiliError("这条视频没有 DASH 流（可能太老），请改用本地文件模式")
    low, high = bc.pick_streams(dash)
    if not low or not high:
        raise bc.BiliError("DASH 里没有可用的视频流")

    low_urls = bc.stream_urls(low)
    high_urls = bc.stream_urls(high)
    if not low_urls or not high_urls:
        raise bc.BiliError("DASH 流缺少可用地址")

    api_dur = float(page_info.get("duration") or view.get("duration") or 0)
    real_dur = stream_duration(high_urls[0], bc.ff_headers(_cookie()), api_dur)
    dur_for_est = real_dur or api_dur
    est_low = bc.estimate_dash_bytes(low, dur_for_est)
    est_high = bc.estimate_dash_bytes(high, dur_for_est)
    same_stream = bool(
        low_urls[0] == high_urls[0]
        or (
            low.get("id") and low.get("id") == high.get("id")
            and low.get("width") == high.get("width")
            and low.get("height") == high.get("height")
        )
    )
    prefer_single_high = bc.should_prefer_single_high(est_low, est_high, same_stream=same_stream)

    return {
        "bvid": bvid,
        "page": page_info["page"],
        "part": page_info["part"],
        "total_pages": page_info["total_pages"],
        "cid": cid,
        "title": view.get("title"),
        "duration": api_dur,
        "duration_api": api_dur,
        "duration_stream": real_dur,
        "width": int(high.get("width") or 0),
        "height": int(high.get("height") or 0),
        "fps": 0.0,
        "low_url": low_urls[0],
        "low_urls": low_urls,
        "low_q": "%sx%s" % (low.get("width"), low.get("height")),
        "high_url": high_urls[0],
        "high_urls": high_urls,
        "high_q": "%sx%s" % (high.get("width"), high.get("height")),
        "codec": high.get("codecs"),
        "same_stream": same_stream,
        "prefer_single_high": prefer_single_high,
        "est_low_bytes": est_low,
        "est_high_bytes": est_high,
    }


def _unlink_quiet(path: Path) -> None:
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


def bili_download_probe(stream_urls, dst, retries=3, timeout=180):
    """Download low-res probe stream with backupUrl failover and timeout protection."""
    urls = [stream_urls] if isinstance(stream_urls, str) else [u for u in (stream_urls or []) if u]
    if not urls:
        raise RuntimeError("探路流下载失败：没有可用流地址")

    dst = Path(dst).with_suffix(".mp4")
    last = ""
    for attempt in range(max(1, retries)):
        cur_url = urls[attempt % len(urls)]
        _unlink_quiet(dst)
        try:
            r = run([
                "ffmpeg", "-v", "error", "-y", "-headers", bc.ff_headers(_cookie()),
                "-i", cur_url, "-c", "copy", "-f", "mp4", str(dst),
            ], timeout=timeout)
            if dst.exists() and dst.stat().st_size >= 10240:
                return dst
            last = (r.stderr or "").strip()[:300] or f"exit={r.returncode}"
        except subprocess.TimeoutExpired:
            last = f"timeout ({timeout}s)"
        _unlink_quiet(dst)
        if attempt < retries - 1:
            log(f"      探路流失败（{attempt + 1}/{retries}），切换节点重试...")
            time.sleep(2.0 * (attempt + 1))
    raise RuntimeError(f"探路流下载失败（已试 {retries} 次）: {last}")


# ---------- Douyin Path ----------

def douyin_prepare(src, pre_item=None):
    """Fetch Douyin metadata and (for video posts) probe low/high MP4 stream URLs."""
    if isinstance(pre_item, tuple) and len(pre_item) == 2 and isinstance(pre_item[1], dict):
        aweme_id, item = pre_item
    else:
        aweme_id, item = dc.fetch_douyin_item(src)

    parsed = dc.parse_douyin_item(aweme_id, item)
    if parsed["media_kind"] == "images":
        return parsed

    streams = dc.probe_douyin_streams(parsed)
    api_dur = float(streams.get("duration") or 0.0)
    real_dur = stream_duration(streams["high_url"], dc.ff_headers(), api_dur)
    streams["duration_api"] = api_dur
    streams["duration_stream"] = real_dur
    streams["chapters"] = parsed.get("chapters") or []
    streams["stats"] = parsed.get("stats") or {}
    streams["url"] = parsed.get("url") or f"https://www.douyin.com/video/{aweme_id}"
    return streams


def douyin_download_probe(stream_urls, dst, retries=3, timeout=180):
    """Download low-res Douyin probe MP4 directly via HTTP with failover."""
    urls = [stream_urls] if isinstance(stream_urls, str) else [u for u in (stream_urls or []) if u]
    if not urls:
        raise RuntimeError("抖音探路流下载失败：没有可用流地址")

    dst = Path(dst).with_suffix(".mp4")
    last = ""
    for attempt in range(max(1, retries)):
        cur_url = urls[attempt % len(urls)]
        _unlink_quiet(dst)
        try:
            req = urllib.request.Request(
                cur_url,
                headers={"User-Agent": dc.MOBILE_UA, "Referer": dc.REFERER},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                ct = (resp.headers.get("Content-Type") or "").lower()
                if "text/html" in ct:
                    raise RuntimeError("返回非视频内容(text/html)")
                with open(dst, "wb") as f:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        f.write(chunk)
            if dst.exists() and dst.stat().st_size >= 10240:
                return dst
            last = "文件过小或为空"
        except Exception as e:
            last = str(e)[:200]
        _unlink_quiet(dst)
        if attempt < retries - 1:
            log(f"      探路流失败（{attempt + 1}/{retries}），切换节点重试...")
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"抖音探路流下载失败（已试 {retries} 次）: {last}")


def effective_min_gap(duration: float, min_gap=None, max_frames: int = 60) -> float:
    """Compute effective minimum frame interval, tightening automatically for short videos (<60s)."""
    dur = max(0.0, float(duration or 0.0))
    span_cap = dur / max(1.0, float(max_frames or 1) * 1.2)
    if min_gap is not None:
        return max(1.0, min(float(min_gap), span_cap))
    if dur <= 15.0:
        cap, floor = 1.5, 0.8
    elif dur <= 25.0:
        cap, floor = 2.0, 1.0
    elif dur <= 60.0:
        cap, floor = 3.0, 1.0
    else:
        cap, floor = 8.0, 1.0
    return max(floor, min(cap, span_cap))


def effective_max_frames(duration: float, max_frames=None, default_max: int = 60) -> int:
    """Compute adaptive frame budget across short (<60s), standard (1-20m), and long (>=20m) videos."""
    if max_frames is not None:
        return max(2, int(max_frames))
    dur = max(0.0, float(duration or 0.0))
    dmax = max(2, int(default_max or 60))
    if dur <= 15.0:
        return min(dmax, 8)
    if dur <= 30.0:
        return min(dmax, 12)
    if dur <= 60.0:
        return min(dmax, 18)
    if dur <= 1200.0:
        return dmax
    if dur <= 2700.0:
        return max(dmax, 54)
    if dur <= 5400.0:
        return max(dmax, 72)
    return max(dmax, 90)


def effective_sample_fps(duration: float, sample_fps=None) -> float:
    """Choose probe sampling fps: 3.0 for <=20m, 1.5 for 20-60m, 1.0 for >60m unless overridden."""
    if sample_fps is not None:
        return max(0.2, float(sample_fps))
    dur = max(0.0, float(duration or 0.0))
    if dur <= 1200.0:
        return 3.0
    if dur <= 3600.0:
        return 1.5
    return 1.0


def effective_probe_timeout(duration: float, base_timeout: int = 180) -> int:
    """Scale probe download timeout smoothly for multi-hour videos, capped at 900s."""
    dur = max(0.0, float(duration or 0.0))
    return min(900, max(int(base_timeout or 180), int(dur * 0.15) + 120))


# ---------- Non-Bilibili URL Support (optional yt-dlp) ----------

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


def ytdlp_meta(url, timeout=45) -> dict:
    """Fetch metadata (including chapters & format streams) for a non-Bilibili URL via yt-dlp."""
    try:
        r = run([
            "yt-dlp", "--dump-single-json", "--no-playlist",
            "--no-warnings", "--skip-download", str(url),
        ], timeout=timeout)
        if r.returncode != 0 or not (r.stdout or "").strip():
            return {}
        d = json.loads(r.stdout)
        if not isinstance(d, dict):
            return {}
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
        }
    except Exception:
        return {}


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
    prefer_single_high = bc.should_prefer_single_high(est_low, est_high, same_stream=same_stream)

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


def ytdlp_download_probe(stream_url, dst, headers="", retries=2, timeout=180):
    """Download direct HTTP video stream via ffmpeg stream copy (preserves source container)."""
    url = str(stream_url or "").strip()
    if not url:
        raise RuntimeError("外链探路流地址为空")
    dst = Path(dst)
    last = ""
    for attempt in range(max(1, retries)):
        _unlink_quiet(dst)
        cmd = ["ffmpeg", "-v", "error", "-y"]
        if headers:
            cmd += ["-headers", headers]
        cmd += ["-i", url, "-c", "copy", str(dst)]
        try:
            r = run(cmd, timeout=timeout)
            if dst.exists() and dst.stat().st_size >= 10240:
                return dst
            last = (r.stderr or "").strip()[:300] or f"exit={r.returncode}"
        except subprocess.TimeoutExpired:
            last = f"timeout ({timeout}s)"
        _unlink_quiet(dst)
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


def fetch_url(url, workdir, quality="low", timeout=600):
    workdir.mkdir(parents=True, exist_ok=True)
    tmpl = str(workdir / ("probe.%(ext)s" if quality == "low" else "full.%(ext)s"))
    fmt = (
        "worst[ext=mp4]/worst"
        if quality == "low"
        else "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080]/best"
    )
    cmd = [
        "yt-dlp", "-f", fmt, "-o", tmpl, "--no-playlist", "--no-warnings",
        "--no-part", "--force-overwrites",
    ]
    if quality == "high":
        cmd += ["--merge-output-format", "mp4"]
    cmd.append(url)
    try:
        r = run(cmd, timeout=timeout)
    except FileNotFoundError:
        raise RuntimeError("未安装 yt-dlp（解析非 B 站链接需要安装 yt-dlp）")
    if r.returncode != 0:
        raise RuntimeError(f"下载失败({quality}): {r.stderr.strip()[:500]}")
    files = sorted(
        workdir.glob("probe.*" if quality == "low" else "full.*"),
        key=lambda p: p.stat().st_size,
        reverse=True,
    )
    if not files:
        raise RuntimeError(f"下载完成但找不到输出文件: {workdir}")
    return files[0]


# ---------- Step 1: Probe Scan ----------

def scan_scores(
    path,
    fps=3.0,
    width=256,
    height=144,
    tiles=8,
    start_sec=None,
    end_sec=None,
    headers=None,
):
    """Downscale to width x height grayscale (local file or remote HTTP Range) and compute 8x8 block-max diffs."""
    cmd = ["ffmpeg", "-v", "error"]
    if headers:
        cmd += ["-headers", headers]
    base = max(0.0, float(start_sec or 0.0)) if start_sec is not None else 0.0
    if start_sec is not None and base > 0.0:
        cmd += ["-ss", f"{base:.3f}"]
    if end_sec is not None:
        span = float(end_sec) - base
        if span > 0.0:
            cmd += ["-t", f"{span:.3f}"]
    cmd += [
        "-i", str(path),
        "-vf", f"fps={fps},scale={width}:{height},format=gray",
        "-f", "rawvideo", "-",
    ]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    frame_bytes = width * height
    th, tw = height // tiles, width // tiles
    prev = None
    scores, times, areas = [], [], []
    i = 0
    try:
        while True:
            buf = p.stdout.read(frame_bytes)
            if len(buf) < frame_bytes:
                break
            cur = np.frombuffer(buf, dtype=np.uint8).reshape(height, width).astype(np.int16)
            if prev is not None:
                diff = np.abs(cur - prev)
                blk = diff[:th * tiles, :tw * tiles].reshape(tiles, th, tiles, tw)
                per_block = blk.mean(axis=(1, 3))
                scores.append(float(per_block.max()))
                areas.append(float((per_block > 6.0).mean()))
                times.append(base + (i / fps))
            prev = cur
            i += 1
    finally:
        if p.stdout:
            p.stdout.close()
        p.wait()
    return (
        np.array(scores, dtype=np.float32),
        np.array(times, dtype=np.float32),
        np.array(areas, dtype=np.float32),
    )


def apply_visual_cue_boost(scores, times, cue_times, boost: float = 1.45, window: float = 1.5):
    """Moderately boost change scores near subtitle visual cues without promoting static zero-diff frames."""
    arr = np.array(scores, dtype=np.float32, copy=True)
    if len(arr) == 0 or not cue_times or len(times) != len(arr):
        return arr
    t_arr = np.asarray(times, dtype=np.float32)
    mask = np.zeros(len(arr), dtype=bool)
    win = max(0.2, float(window or 1.5))
    for ct in cue_times:
        try:
            cv = float(ct)
        except (TypeError, ValueError):
            continue
        mask |= (np.abs(t_arr - cv) <= win)
    if mask.any():
        arr[mask] *= float(boost)
    return arr


# ---------- Step 2: Point Selection & Stable-Frame Snapping ----------

def snap_to_stable(idx, scores, times, fps=3.0, max_lookahead=1.2, median_score=None):
    """
    Shift a transition/blur peak forward to the first calm post-transition frame.
    During continuous high motion without settling, keep the original peak timestamp.
    """
    n = len(scores)
    if n == 0 or idx < 0 or idx >= n:
        return float(times[0]) if len(times) else 0.0

    peak = float(scores[idx])
    med = float(np.median(scores)) if median_score is None else float(median_score)
    if peak <= max(med * 1.3, 4.0):
        return float(times[idx])

    steps = max(1, int(round(max_lookahead * max(0.5, float(fps)))))
    limit = min(n - 1, idx + steps)
    for j in range(idx + 1, limit + 1):
        s_j = float(scores[j])
        if s_j <= peak * 0.45:
            return float(times[j])
        if s_j <= peak * 0.65 and j + 1 < n and float(scores[j + 1]) > s_j:
            return float(times[j])
    return float(times[idx])


def pick_points(
    scores,
    times,
    pct=90.0,
    max_frames=60,
    min_gap=8.0,
    duration=None,
    cover_ratio=0.5,
    sample_fps=3.0,
    snap_stable=True,
    must_include=None,
    cue_times=None,
    local_window_sec=None,
):
    """Allocate frame budget: coverage guard (+ anchors), visual cue boost, and local-normalized peaks."""
    if len(scores) == 0:
        return []
    end = float(duration) if duration else (float(times[-1]) if len(times) else 0.0)
    if end <= 0:
        return []

    work_scores = apply_visual_cue_boost(scores, times, cue_times) if cue_times else np.asarray(scores, dtype=np.float32)

    n_budget = max(2, int(max_frames))
    n_cover = max(2, int(round(n_budget * max(0.2, min(cover_ratio, 1.0)))))
    cover_gap = end / n_cover
    eff_gap = max(0.5, min(min_gap, cover_gap * 0.5))
    med = float(np.median(work_scores))

    def _pick_at(idx):
        if snap_stable:
            return snap_to_stable(idx, work_scores, times, fps=sample_fps, median_score=med)
        return float(times[idx])

    guard = []
    cursor = 0.0
    while cursor < end:
        nxt = min(cursor + cover_gap, end)
        mask = (times >= cursor) & (times < nxt)
        if mask.any():
            local = np.where(mask)[0]
            best_idx = int(local[int(np.argmax(work_scores[local]))])
            guard.append(_pick_at(best_idx))
        else:
            guard.append(cursor)
        cursor = nxt
    guard = sorted(set(guard))[:n_cover]

    must_pts = []
    for mt in (must_include or []):
        try:
            mv = round(float(mt), 3)
            if 0.0 <= mv <= end:
                must_pts.append(mv)
        except (TypeError, ValueError):
            pass
    must_set = set(must_pts)
    if must_set:
        merged_guard = sorted(set(guard) | must_set)
        if len(merged_guard) > n_budget:
            extra = [x for x in guard if x not in must_set]
            keep_extra = max(0, n_budget - len(must_set))
            guard = sorted(must_set | set(extra[:keep_extra]))[:n_budget]
        else:
            guard = merged_guard

    picked = list(guard)
    if len(picked) < n_budget:
        if local_window_sec is not None:
            use_local = float(local_window_sec) > 0
            win = float(local_window_sec)
        else:
            use_local = end >= 180.0
            win = min(600.0, max(60.0, end / 4.0))

        if use_local:
            global_p75 = float(np.percentile(work_scores, 75.0))
            noise_floor = min(8.0, max(2.0, global_p75 * 0.5))
            win_queues = []
            w_cur = float(times[0]) if len(times) else 0.0
            t_end = float(times[-1]) if len(times) else end
            w_cur = min(0.0, w_cur) if w_cur <= 0 else w_cur
            while w_cur <= t_end + 1e-6:
                w_nxt = w_cur + win
                is_last = w_nxt >= t_end - 1e-6
                w_mask = (times >= w_cur) & (times <= t_end + 1e-6 if is_last else times < w_nxt)
                if w_mask.any():
                    w_idxs = np.where(w_mask)[0]
                    w_sc = work_scores[w_idxs]
                    w_thr = float(np.percentile(w_sc, pct))
                    w_med = max(float(np.median(w_sc)), 2.0)
                    floor_thr = max(w_thr, noise_floor)
                    q = [
                        (float(work_scores[li]) / w_med, float(work_scores[li]), int(li))
                        for li in w_idxs
                        if float(work_scores[li]) >= floor_thr
                    ]
                    if q:
                        q.sort(key=lambda x: (x[0], x[1]), reverse=True)
                        win_queues.append(q)
                if is_last:
                    break
                w_cur = w_nxt

            pointers = [0] * len(win_queues)
            while len(picked) < n_budget:
                active = [
                    (win_queues[wi][pointers[wi]][0], win_queues[wi][pointers[wi]][1], wi)
                    for wi in range(len(win_queues))
                    if pointers[wi] < len(win_queues[wi])
                ]
                if not active:
                    break
                active.sort(key=lambda x: (x[0], x[1]), reverse=True)
                progressed = False
                for _, _, wi in active:
                    if len(picked) >= n_budget:
                        break
                    q = win_queues[wi]
                    while pointers[wi] < len(q):
                        idx = q[pointers[wi]][2]
                        pointers[wi] += 1
                        t = _pick_at(idx)
                        if all(abs(t - p) >= eff_gap for p in picked):
                            picked.append(t)
                            progressed = True
                            break
                if not progressed:
                    break
        else:
            thr = float(np.percentile(work_scores, pct))
            cand = np.where(work_scores >= thr)[0]
            cand_indices = [int(idx) for idx in cand[np.argsort(-work_scores[cand])]]
            for idx in cand_indices:
                if len(picked) >= n_budget:
                    break
                t = _pick_at(idx)
                if all(abs(t - p) >= eff_gap for p in picked):
                    picked.append(t)

    merged = sorted(set(picked))
    if len(merged) > n_budget:
        t0_ref = float(times[0]) if len(times) else 0.0
        span = max(float(times[-1]) - t0_ref, 1e-6)

        def score_of(t):
            i = min(max(0, int((t - t0_ref) * len(work_scores) / span)), len(work_scores) - 1)
            return float(work_scores[i])

        keep = set(guard)
        for t in sorted((x for x in merged if x not in keep), key=score_of, reverse=True):
            if len(keep) >= n_budget:
                break
            keep.add(t)
        merged = sorted(keep)
    return merged


# ---------- Step 3: Frame Extraction ----------

def grab_frames(
    points,
    outdir,
    src_path=None,
    stream_url=None,
    headers=None,
    prefix="f",
    quality=2,
    gap=0.5,
    retries=3,
    timeout=45,
    backup_urls=None,
    reuse_existing=True,
):
    """Extract one full-res JPEG per timestamp; supports resume/reuse on disk & backupUrl failover."""
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    cand_urls = []
    for u in [stream_url, *(backup_urls or [])]:
        if u and u not in cand_urls:
            cand_urls.append(u)

    got = []
    last_err = ""
    for i, t in enumerate(points):
        dst = outdir / f"{prefix}{t:08.2f}s.jpg"
        if reuse_existing and dst.exists() and dst.stat().st_size > 0:
            got.append((t, str(dst)))
            continue
        ok = False
        for attempt in range(max(1, retries)):
            if cand_urls:
                cur_url = cand_urls[attempt % len(cand_urls)]
                cmd = [
                    "ffmpeg", "-v", "error", "-y", "-headers", headers or "",
                    "-ss", f"{t:.3f}", "-i", cur_url,
                    "-frames:v", "1", "-q:v", str(quality),
                    "-strict", "unofficial", str(dst),
                ]
            else:
                cmd = [
                    "ffmpeg", "-v", "error", "-y", "-ss", f"{t:.3f}", "-i", str(src_path),
                    "-frames:v", "1", "-q:v", str(quality),
                    "-strict", "unofficial", str(dst),
                ]
            try:
                r = run(cmd, timeout=timeout)
                if dst.exists() and dst.stat().st_size > 0:
                    ok = True
                    break
                last_err = (r.stderr or "").strip()[:120] or f"exit={r.returncode}"
            except subprocess.TimeoutExpired:
                last_err = f"timeout ({timeout}s)"
            if dst.exists() and dst.stat().st_size == 0:
                _unlink_quiet(dst)
            if attempt < retries - 1:
                time.sleep(1.5 * (attempt + 1))
        if ok:
            got.append((t, str(dst)))
        else:
            _unlink_quiet(dst)
            log(f"  [warn] {t:.2f}s 取帧失败（已试 {retries} 次）: {last_err}")
        if cand_urls and i < len(points) - 1:
            time.sleep(gap)
    return got


# ---------- Step 4: Sliding-Window Dedupe & Portrait/Landscape Contact Sheets ----------

def _frame_signature(path, size=(16, 16)):
    """16x16 grayscale fingerprint (square grid works cleanly for both portrait and landscape)."""
    try:
        from PIL import Image
        with Image.open(path) as im:
            return im.convert("L").resize(size, Image.Resampling.BILINEAR).tobytes()
    except Exception:
        return None


def dedupe_frames(frames, threshold=1.5, keep_at_least=4, max_keep=None, window=6):
    """
    Mark representative frames using a sliding window of recent kept signatures
    (suppresses A -> B -> A talking-head repetition; never deletes files on disk).
    Returns (kept_frames, skipped_frames).
    """
    if len(frames) < 2:
        return list(frames), []

    kept, skipped = [], []
    recent_sigs = []
    win = max(1, int(window or 1))

    for t, path in frames:
        sig = _frame_signature(path)
        dup = False
        if sig is not None and recent_sigs:
            min_diff = min(
                sum(abs(a - b) for a, b in zip(sig, prev_sig)) / len(sig)
                for prev_sig in recent_sigs
                if len(prev_sig) == len(sig)
            )
            dup = min_diff < threshold
        if dup:
            skipped.append((t, path))
        else:
            kept.append((t, path))
            if sig is not None:
                recent_sigs.append(sig)
                if len(recent_sigs) > win:
                    recent_sigs.pop(0)

    if len(kept) < min(keep_at_least, len(frames)):
        log("      去重：差点删光（%d → %d），还原" % (len(frames), len(kept)))
        kept, skipped = list(frames), []

    if max_keep and max_keep > 1 and len(kept) > max_keep:
        n = len(kept)
        idx = sorted(set(round(i * (n - 1) / (max_keep - 1)) for i in range(max_keep)))
        for i, item in enumerate(kept):
            if i not in idx:
                skipped.append(item)
        kept = [kept[i] for i in idx]

    if skipped:
        log("      代表帧：%d → %d（其余 %d 张保留在磁盘，未删）"
            % (len(frames), len(kept), len(skipped)))
    return kept, skipped


def _detect_portrait(frames) -> bool:
    from PIL import Image
    for _t, path in frames:
        try:
            with Image.open(path) as im:
                w, h = im.size
                if w and h:
                    return h > w
        except Exception:
            continue
    return False


def build_contact_sheets(frames, outdir, label_mode="time", prefix="sheet"):
    """
    Build contact sheets with automatic portrait/landscape cell layout and aspect-preserving padding.
    Returns (sheets, sheet_meta) including per-page timestamp span metadata.
    """
    try:
        from PIL import Image, ImageDraw, ImageFont, ImageOps
    except ImportError:
        return [], {}
    if not frames:
        return [], {}

    n = len(frames)
    is_portrait = _detect_portrait(frames)
    use_hours = max(float(t or 0.0) for t, _ in frames) >= 3600.0

    if is_portrait:
        grid = {
            1: (1, 1), 2: (2, 1), 3: (3, 1), 4: (2, 2),
            5: (3, 2), 6: (3, 2),
        }
        cols, rows = grid.get(n, (3, 2))
        cell = (540, 960) if n <= 2 else (450, 800)
    else:
        grid = {
            1: (1, 1), 2: (2, 1), 3: (3, 1), 4: (2, 2),
            5: (3, 2), 6: (3, 2), 7: (3, 3), 8: (3, 3),
            9: (3, 3),
        }
        cols, rows = grid.get(n, (3, 3))
        cell = (960, 540) if cols <= 2 else (640, 360)

    try:
        font = ImageFont.load_default(size=30)
    except Exception:
        font = ImageFont.load_default()

    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    per = cols * rows
    sheets = []
    pages_meta = []
    bg = (18, 18, 20)
    pad_x, pad_y, margin = 10, 6, 6
    for gi in range(0, len(frames), per):
        group = frames[gi:gi + per]
        page_cols = min(cols, len(group))
        page_rows = max(1, math.ceil(len(group) / page_cols))
        sheet = Image.new("RGB", (cell[0] * page_cols, cell[1] * page_rows), bg)
        draw = ImageDraw.Draw(sheet)
        for idx, (t, path) in enumerate(group):
            try:
                with Image.open(path) as im:
                    tile = ImageOps.pad(
                        im.convert("RGB"),
                        cell,
                        method=Image.Resampling.LANCZOS,
                        color=bg,
                    )
            except Exception:
                continue
            x, y = (idx % page_cols) * cell[0], (idx // page_cols) * cell[1]
            sheet.paste(tile, (x, y))
            if label_mode == "index":
                label = "#%02d" % (gi + idx + 1)
            elif use_hours:
                label = bc.format_ts_label(t, include_decimal=False, force_hours=True)
            else:
                label = "%02d:%04.1f" % (int(t) // 60, t - (int(t) // 60) * 60)
            l_bb, t_bb, r_bb, b_bb = draw.textbbox((0, 0), label, font=font)
            tw, th = r_bb - l_bb, b_bb - t_bb
            bx1 = x + cell[0] - margin
            by1 = y + cell[1] - margin
            bx0 = bx1 - (tw + pad_x * 2)
            by0 = by1 - (th + pad_y * 2)
            draw.rectangle([bx0, by0, bx1, by1], fill=(0, 0, 0))
            draw.text((bx0 + pad_x - l_bb, by0 + pad_y - t_bb), label, font=font, fill=(255, 255, 255))
            tile.close()
        out = outdir / ("%s_%02d.jpg" % (prefix, len(sheets) + 1))
        sheet.save(out, quality=88)
        sheet.close()
        sheets.append(str(out))
        pages_meta.append({
            "file": str(out),
            "name": out.name,
            "count": len(group),
            "start": round(float(group[0][0]), 2),
            "end": round(float(group[-1][0]), 2),
        })

    sheet_meta = {
        "orientation": "portrait" if is_portrait else "landscape",
        "cols": cols,
        "rows": rows,
        "cell": list(cell),
        "pages": pages_meta,
    }
    return sheets, sheet_meta


def detect_bottom_hard_subs_from_arrays(frames_rgb, is_portrait: bool = False) -> dict:
    """Detect whether frames contain changing bottom burned-in subtitles without OCR."""
    if not frames_rgb:
        return {"detected": False, "samples": 0}

    if is_portrait:
        y0_r, y1_r, x0_r, x1_r = 0.64, 0.88, 0.08, 0.92
    else:
        y0_r, y1_r, x0_r, x1_r = 0.78, 0.96, 0.12, 0.88

    dx_list, dy_list, row_peaks, strip_diffs = [], [], [], []
    prev_strip = None
    for frame in frames_rgb:
        arr = np.asarray(frame)
        if arr.ndim == 3 and arr.shape[2] >= 3:
            gray = (
                0.299 * arr[:, :, 0].astype(np.float32)
                + 0.587 * arr[:, :, 1].astype(np.float32)
                + 0.114 * arr[:, :, 2].astype(np.float32)
            )
        elif arr.ndim == 2:
            gray = arr.astype(np.float32)
        else:
            continue

        h, w = gray.shape
        y0, y1 = max(0, int(h * y0_r)), min(h, int(h * y1_r))
        x0, x1 = max(0, int(w * x0_r)), min(w, int(w * x1_r))
        if y1 <= y0 + 1 or x1 <= x0 + 1:
            continue
        strip = gray[y0:y1, x0:x1]
        dx = np.abs(np.diff(strip, axis=1)) > 28.0
        dy = np.abs(np.diff(strip, axis=0)) > 28.0
        dx_list.append(float(dx.mean()))
        dy_list.append(float(dy.mean()))
        row_peaks.append(float(dx.mean(axis=1).max()))
        if prev_strip is not None and prev_strip.shape == strip.shape:
            strip_diffs.append(float(np.abs(strip - prev_strip).mean()))
        prev_strip = strip

    n = len(dx_list)
    if n == 0:
        return {"detected": False, "samples": 0}

    med_dx = float(np.median(dx_list))
    p75_dx = float(np.percentile(dx_list, 75))
    med_dy = float(np.median(dy_list))
    max_row_dx = float(np.median(row_peaks))
    med_diff = float(np.median(strip_diffs)) if strip_diffs else 0.0
    detected = bool(
        n >= 3
        and p75_dx >= 0.035
        and med_dx >= 0.018
        and med_dy >= 0.018
        and max_row_dx >= 0.06
        and med_diff >= 3.0
    )
    return {
        "detected": detected,
        "med_dx": round(med_dx, 4),
        "p75_dx": round(p75_dx, 4),
        "med_dy": round(med_dy, 4),
        "max_row_dx": round(max_row_dx, 4),
        "med_diff": round(med_diff, 2),
        "samples": n,
    }


def detect_bottom_hard_subs(video_path, duration: float = 0.0, num_samples: int = 12) -> dict:
    """Sample a few low-res frames from local video to detect bottom burned-in subtitles."""
    try:
        meta = probe(video_path) or {}
        w = int(meta.get("width") or 640)
        h = int(meta.get("height") or 360)
        dur = float(duration or meta.get("duration") or 60.0)
        is_portrait = bool(h > w and w > 0)
        if w > 0 and h > 0:
            scale = 360.0 / float(min(w, h))
            nw = max(16, int(round(w * scale)) // 2 * 2)
            nh = max(16, int(round(h * scale)) // 2 * 2)
        else:
            nw, nh = 640, 360

        fps = max(0.05, min(0.5, float(num_samples) / max(dur, 10.0)))
        cmd = [
            "ffmpeg", "-v", "error", "-i", str(video_path),
            "-vf", f"fps={fps:.4f},scale={nw}:{nh}",
            "-frames:v", str(int(num_samples)),
            "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
        ]
        r = subprocess.run(cmd, capture_output=True, timeout=45)
        raw = r.stdout or b""
        frame_bytes = nw * nh * 3
        if frame_bytes <= 0 or len(raw) < frame_bytes:
            return {"detected": False, "samples": 0}
        count = min(int(num_samples), len(raw) // frame_bytes)
        frames_rgb = [
            np.frombuffer(raw[i * frame_bytes:(i + 1) * frame_bytes], dtype=np.uint8).reshape((nh, nw, 3))
            for i in range(count)
        ]
        return detect_bottom_hard_subs_from_arrays(frames_rgb, is_portrait=is_portrait)
    except Exception as e:
        return {"detected": False, "samples": 0, "error": str(e)[:120]}


def select_subtitle_strip_times(duration: float, segments=None, max_strips: int = 48):
    """Select representative timestamps for bottom subtitle strips, capped at max_strips."""
    max_n = max(1, int(max_strips))
    dur = float(duration or 0.0)
    pts = []
    if segments:
        for seg in segments:
            f, to, txt = _seg_fields(seg)
            if not txt:
                continue
            mid = round((f + to) / 2.0, 2) if to >= f else round(f, 2)
            if pts and abs(mid - pts[-1]) < 1.5:
                continue
            pts.append(max(0.0, mid))
        if len(pts) > max_n:
            idx = np.linspace(0, len(pts) - 1, max_n).round().astype(int)
            seen_i = set()
            pts = [pts[int(i)] for i in idx if not (int(i) in seen_i or seen_i.add(int(i)))]
        return pts

    end = max(1.0, dur - 1.0) if dur > 2.0 else max(0.5, dur * 0.8)
    step = max(2.5, end / float(max_n))
    t = min(1.0, end * 0.5)
    while t <= end + 1e-6 and len(pts) < max_n:
        pts.append(round(t, 2))
        t += step
    return pts


def render_subtitle_strip_sheets(
    strip_items,
    out_dir: Path,
    rows_per_sheet: int = 16,
    max_sheets: int = 3,
    strip_width: int = 960,
):
    """Stack (timestamp, PIL.Image) subtitle strips vertically with timestamp rail; shrink trailing page."""
    from PIL import Image, ImageDraw, ImageFont

    cap = max(1, int(rows_per_sheet)) * max(1, int(max_sheets))
    items = list(strip_items or [])[:cap]
    if not items:
        return [], {
            "sheets": 0,
            "strips": 0,
            "rows_per_sheet": rows_per_sheet,
            "max_sheets": max_sheets,
        }

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        font = ImageFont.load_default(size=22)
    except Exception:
        font = ImageFont.load_default()
    label_w = 92
    gap_px = 2
    sheets = []

    for start_i in range(0, len(items), rows_per_sheet):
        chunk = items[start_i:start_i + rows_per_sheet]
        resized = []
        total_h = gap_px * max(0, len(chunk) - 1)
        for t, im in chunk:
            iw, ih = im.size
            if iw <= 0 or ih <= 0:
                continue
            nh = max(24, int(round(ih * (strip_width / float(iw)))))
            resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)
            tile = im.convert("RGB").resize((strip_width, nh), resample)
            resized.append((t, tile, nh))
            total_h += nh
        if not resized:
            continue

        canvas = Image.new("RGB", (label_w + strip_width, total_h), (24, 28, 38))
        draw = ImageDraw.Draw(canvas)
        y = 0
        for row_idx, (t, tile, nh) in enumerate(resized):
            draw.rectangle([0, y, label_w - 1, y + nh - 1], fill=(20, 24, 33))
            label = "%02d:%02d" % (int(t) // 60, int(t) % 60)
            l_bb, t_bb, r_bb, b_bb = draw.textbbox((0, 0), label, font=font)
            tw, th = r_bb - l_bb, b_bb - t_bb
            tx = max(4, (label_w - tw) // 2 - l_bb)
            ty = y + max(2, (nh - th) // 2 - t_bb)
            draw.text((tx, ty), label, font=font, fill=(240, 244, 248))
            canvas.paste(tile, (label_w, y))
            tile.close()
            y += nh
            if row_idx < len(resized) - 1:
                draw.rectangle([0, y, label_w + strip_width - 1, y + gap_px - 1], fill=(70, 75, 85))
                y += gap_px

        out_p = out_dir / f"sub_strip_{len(sheets) + 1:02d}.jpg"
        canvas.save(str(out_p), quality=88)
        canvas.close()
        sheets.append(str(out_p))

    return sheets, {
        "sheets": len(sheets),
        "strips": len(items),
        "rows_per_sheet": rows_per_sheet,
        "max_sheets": max_sheets,
    }


def build_subtitle_strip_sheets(
    video_path,
    duration: float,
    out_dir: Path,
    segments=None,
    rows_per_sheet: int = 16,
    max_sheets: int = 3,
):
    """Extract bottom subtitle strips from local low-res video in a single sequential pass."""
    from PIL import Image

    cap = max(1, int(rows_per_sheet)) * max(1, int(max_sheets))
    targets = select_subtitle_strip_times(duration, segments=segments, max_strips=cap)
    if not targets:
        return [], {"sheets": 0, "strips": 0, "rows_per_sheet": rows_per_sheet, "max_sheets": max_sheets}

    meta = probe(video_path) or {}
    w = int(meta.get("width") or 640)
    h = int(meta.get("height") or 360)
    is_portrait = bool(h > w and w > 0)
    if w > 0 and h > 0:
        scale = 360.0 / float(min(w, h))
        nw = max(16, int(round(w * scale)) // 2 * 2)
        nh = max(16, int(round(h * scale)) // 2 * 2)
    else:
        nw, nh = 640, 360

    if is_portrait:
        cy = int(nh * 0.65)
        ch = max(16, int(nh * 0.23) // 2 * 2)
    else:
        cy = int(nh * 0.78)
        ch = max(16, int(nh * 0.20) // 2 * 2)
    ch = min(ch, nh - cy)
    cw = nw
    sample_fps = 1.0
    frame_bytes = cw * ch * 3
    if frame_bytes <= 0:
        return [], {"sheets": 0, "strips": 0, "rows_per_sheet": rows_per_sheet, "max_sheets": max_sheets}

    target_idxs = [max(0, int(round(ts * sample_fps))) for ts in targets]
    needed_idxs = set(target_idxs)
    max_needed_idx = max(needed_idxs)
    cmd = [
        "ffmpeg", "-v", "error", "-i", str(video_path),
        "-vf", f"fps={sample_fps:.2f},scale={nw}:{nh},crop={cw}:{ch}:0:{cy}",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
    ]
    kept_frames = {}
    last_arr = None
    frame_idx = 0
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        while True:
            buf = p.stdout.read(frame_bytes)
            if len(buf) < frame_bytes:
                break
            arr_cur = np.frombuffer(buf, dtype=np.uint8).reshape((ch, cw, 3))
            if frame_idx in needed_idxs:
                kept_frames[frame_idx] = arr_cur.copy()
            last_arr = arr_cur.copy()
            frame_idx += 1
            if frame_idx > max_needed_idx:
                break
    finally:
        if p.stdout:
            try:
                p.stdout.close()
            except Exception:
                pass
        if p.poll() is None:
            try:
                p.terminate()
            except Exception:
                pass
        p.wait()

    if not kept_frames and last_arr is None:
        return [], {"sheets": 0, "strips": 0, "rows_per_sheet": rows_per_sheet, "max_sheets": max_sheets}

    strip_items = []
    prev_arr = None
    for ts, idx in zip(targets, target_idxs):
        arr = kept_frames.get(idx, last_arr)
        if arr is None:
            continue
        if not segments and prev_arr is not None:
            if float(np.abs(arr.astype(np.float32) - prev_arr.astype(np.float32)).mean()) < 2.5:
                continue
        prev_arr = arr
        strip_items.append((ts, Image.fromarray(arr)))

    try:
        return render_subtitle_strip_sheets(
            strip_items,
            out_dir,
            rows_per_sheet=rows_per_sheet,
            max_sheets=max_sheets,
        )
    finally:
        for _, im in strip_items:
            try:
                im.close()
            except Exception:
                pass


# ---------- Main Pipeline ----------

def process(
    src,
    outroot,
    max_frames=None,
    default_max_frames=60,
    min_gap=None,
    pct=90.0,
    sample_fps=None,
    dry=False,
    gap=0.5,
    force=False,
    snap_stable=True,
    name_override=None,
    bili_view=None,
    douyin_item=None,
    url_meta=None,
    must_include=None,
    subtitle_strip="off",
    subtitle_segments=None,
    max_strip_sheets=3,
):
    tmpdir = None
    bili = None
    dy = None
    url_stream = None
    name = None
    outroot = Path(outroot)

    try:
        if dc.is_douyin(src):
            log("[1/4] 抖音：获取作品元数据...")
            dy = douyin_prepare(src, pre_item=douyin_item)
            name = name_override or bc.out_name(f"dy_{dy['aweme_id']}", dy["title"])
            if dy.get("media_kind") == "images":
                meta = {
                    "width": int(dy.get("width") or 0),
                    "height": int(dy.get("height") or 0),
                    "fps": 0.0,
                    "duration": 0.0,
                }
                log(f"      {dy['title']}（图文 {len(dy.get('images') or [])} 张）")
                if not force and bc.frames_done(outroot / name):
                    log(f"      [跳过] 已有图文画面: {outroot / name}（--force 重跑）")
                    prev_frames, prev_sheets, prev_layout = [], [], {}
                    prev_meta = outroot / name / "meta.json"
                    if prev_meta.exists():
                        try:
                            j = json.loads(prev_meta.read_text(encoding="utf-8"))
                            prev_frames = bc.normalize_frames(j.get("frames"), representative_only=True)
                            prev_sheets = j.get("contact_sheets") or []
                            prev_layout = j.get("sheet_layout") or {}
                        except Exception as e:
                            log(f"      跳过时读旧 meta 失败: {e}")
                    return {
                        "meta": meta, "name": name, "points": [],
                        "frames": prev_frames, "contact_sheets": prev_sheets,
                        "sheet_layout": prev_layout, "subtitle_strips": [],
                        "hard_sub_detection": None, "media_kind": "images",
                        "video_kind": "图文笔记", "skipped": True,
                    }
                if dry:
                    log("[2/4] --dry，不下载图片")
                    return {
                        "meta": meta, "points": [], "frames": [], "name": name,
                        "sheet_layout": {}, "media_kind": "images", "video_kind": "图文笔记",
                    }
                outdir = outroot / name
                log(f"[2/4] 下载高清原图（共 {len(dy.get('images') or [])} 张，无需 ffmpeg）...")
                t0 = time.time()
                frames = dc.download_douyin_images(dy.get("images") or [], outdir / "frames")
                sheets, sheet_meta = build_contact_sheets(frames, outdir / "sheets", label_mode="index")
                if sheets:
                    orient = "竖屏" if sheet_meta.get("orientation") == "portrait" else "横屏"
                    log(f"      联系表 {len(sheets)} 张（{sheet_meta.get('cols')}×{sheet_meta.get('rows')} {orient}，按序号）")
                info = {
                    "source": str(src),
                    "name": name,
                    "media_kind": "images",
                    "probe": meta,
                    "douyin": {
                        "aweme_id": dy["aweme_id"],
                        "title": dy["title"],
                        "author": dy.get("author") or "",
                        "media_kind": "images",
                        "image_count": len(frames),
                    },
                    "video_kind": "图文笔记",
                    "avg_change_area": 0.0,
                    "params": {},
                    "points": [],
                    "contact_sheets": sheets,
                    "sheet_layout": sheet_meta,
                    "subtitle_strips": [],
                    "hard_sub_detection": None,
                    "frames": [{"t": t, "file": f, "representative": True} for t, f in frames],
                }
                outdir.mkdir(parents=True, exist_ok=True)
                bc.atomic_write(outdir / "meta.json", json.dumps(info, ensure_ascii=False, indent=2))
                log(f"      完成: {len(frames)} 张原图（用时 {time.time() - t0:.1f}s）→ {outdir}")
                return info

            bc.require_ffmpeg(need_ffprobe=True)
            real_dur = float(dy.get("duration_stream") or dy.get("duration") or 0)
            meta = {
                "width": dy["width"], "height": dy["height"],
                "fps": 0.0, "duration": round(real_dur, 3),
            }
            log(f"      {dy['title']}")
            log(f"      探路 {dy['low_q']} / 取帧 {dy['high_q']} {dy.get('codec') or ''}".rstrip())
            if not force and bc.frames_done(outroot / name):
                log(f"      [跳过] 已有画面帧: {outroot / name}（--force 重跑）")
                prev_frames, prev_sheets, prev_layout = [], [], {}
                prev_strips, prev_det = [], None
                prev_meta = outroot / name / "meta.json"
                if prev_meta.exists():
                    try:
                        j = json.loads(prev_meta.read_text(encoding="utf-8"))
                        prev_frames = bc.normalize_frames(j.get("frames"), representative_only=True)
                        prev_sheets = j.get("contact_sheets") or []
                        prev_layout = j.get("sheet_layout") or {}
                        prev_strips = j.get("subtitle_strips") or []
                        prev_det = j.get("hard_sub_detection")
                    except Exception as e:
                        log(f"      跳过时读旧 meta 失败: {e}")
                return {
                    "meta": meta, "name": name, "points": [],
                    "frames": prev_frames, "contact_sheets": prev_sheets,
                    "sheet_layout": prev_layout, "subtitle_strips": prev_strips,
                    "hard_sub_detection": prev_det, "media_kind": "video", "skipped": True,
                }
            tmpdir = Path(tempfile.mkdtemp(prefix="vsf_dy_"))
            dy_timeout = effective_probe_timeout(real_dur)
            if dy.get("prefer_single_high") and not dry:
                log(f"      探路+取帧合并直拉（{dy['high_q']}，免逐帧 seek）...")
                t0 = time.time()
                probe_file = douyin_download_probe(dy.get("high_urls") or dy["high_url"], tmpdir / "probe.mp4", timeout=dy_timeout)
                size_mb = probe_file.stat().st_size / 1024 / 1024
                log(f"      直拉流 {size_mb:.1f}MB，用时 {time.time() - t0:.1f}s")
            else:
                log(f"      下探路流（{dy['low_q']} 整段）...")
                t0 = time.time()
                probe_file = douyin_download_probe(dy.get("low_urls") or dy["low_url"], tmpdir / "probe.mp4", timeout=dy_timeout)
                size_mb = probe_file.stat().st_size / 1024 / 1024
                log(f"      探路流 {size_mb:.1f}MB，用时 {time.time() - t0:.1f}s")

        elif is_bili(src):
            bc.require_ffmpeg(need_ffprobe=True)
            log("[1/4] B站：取元数据与流地址...")
            bili = bili_prepare(src, view=bili_view)
            name = name_override or bc.out_name(bili["bvid"], bili["title"], page=bili["page"])
            real_dur = float(bili.get("duration_stream") or bili.get("duration") or 0)
            meta = {
                "width": bili["width"], "height": bili["height"],
                "fps": 0.0, "duration": round(real_dur, 3),
            }
            page_note = f" [P{bili['page']}/{bili['total_pages']}]" if bili.get("total_pages", 1) > 1 else ""
            log(f"      {bili['title']}{page_note}")
            log(f"      探路 {bili['low_q']} / 取帧 {bili['high_q']} {bili['codec']}")
            if bili.get("duration_stream"):
                log(f"      真实时长 {bili['duration_stream']:.2f}s（API 报 {bili['duration_api']:.0f}s）")
            if not force and bc.frames_done(outroot / name):
                log(f"      [跳过] 已有画面帧: {outroot / name}（--force 重跑）")
                prev_frames, prev_sheets, prev_layout = [], [], {}
                prev_strips, prev_det = [], None
                prev_meta = outroot / name / "meta.json"
                if prev_meta.exists():
                    try:
                        j = json.loads(prev_meta.read_text(encoding="utf-8"))
                        prev_frames = bc.normalize_frames(j.get("frames"), representative_only=True)
                        prev_sheets = j.get("contact_sheets") or []
                        prev_layout = j.get("sheet_layout") or {}
                        prev_strips = j.get("subtitle_strips") or []
                        prev_det = j.get("hard_sub_detection")
                    except Exception as e:
                        log(f"      跳过时读旧 meta 失败: {e}")
                return {
                    "meta": meta, "name": name, "points": [],
                    "frames": prev_frames, "contact_sheets": prev_sheets,
                    "sheet_layout": prev_layout, "subtitle_strips": prev_strips,
                    "hard_sub_detection": prev_det, "skipped": True,
                }
            tmpdir = Path(tempfile.mkdtemp(prefix="vsf_"))
            bili_timeout = effective_probe_timeout(real_dur)
            if bili.get("prefer_single_high") and not dry:
                log(f"      探路+取帧合并直拉（{bili['high_q']}，免逐帧 seek）...")
                t0 = time.time()
                probe_file = bili_download_probe(bili.get("high_urls") or bili["high_url"], tmpdir / "probe.m4s", timeout=bili_timeout)
                size_mb = probe_file.stat().st_size / 1024 / 1024
                log(f"      直拉流 {size_mb:.1f}MB，用时 {time.time() - t0:.1f}s")
            else:
                log(f"      下探路流（{bili['low_q']} 整段）...")
                t0 = time.time()
                probe_file = bili_download_probe(bili.get("low_urls") or bili["low_url"], tmpdir / "probe.m4s", timeout=bili_timeout)
                size_mb = probe_file.stat().st_size / 1024 / 1024
                log(f"      探路流 {size_mb:.1f}MB，用时 {time.time() - t0:.1f}s")

        elif is_url(src):
            bc.require_ffmpeg(need_ffprobe=True)
            tmpdir = Path(tempfile.mkdtemp(prefix="vsf_"))
            raw_url_meta = url_meta if isinstance(url_meta, dict) else ({} if name_override else ytdlp_meta(src))
            name = name_override or url_folder_name(src, raw_url_meta)
            if not force and bc.frames_done(outroot / name):
                log(f"      [跳过] 已有画面帧: {outroot / name}（--force 重跑）")
                prev_frames, prev_sheets, prev_layout = [], [], {}
                prev_strips, prev_det = [], None
                prev_meta = outroot / name / "meta.json"
                if prev_meta.exists():
                    try:
                        j = json.loads(prev_meta.read_text(encoding="utf-8"))
                        prev_frames = bc.normalize_frames(j.get("frames"), representative_only=True)
                        prev_sheets = j.get("contact_sheets") or []
                        prev_layout = j.get("sheet_layout") or {}
                        prev_strips = j.get("subtitle_strips") or []
                        prev_det = j.get("hard_sub_detection")
                        meta = j.get("probe") or {"duration": raw_url_meta.get("duration") or 0}
                    except Exception:
                        meta = {"duration": raw_url_meta.get("duration") or 0}
                else:
                    meta = {"duration": raw_url_meta.get("duration") or 0}
                return {
                    "meta": meta, "name": name, "points": [],
                    "frames": prev_frames, "contact_sheets": prev_sheets,
                    "sheet_layout": prev_layout, "subtitle_strips": prev_strips,
                    "hard_sub_detection": prev_det, "skipped": True,
                }
            url_stream = ytdlp_pick_streams(raw_url_meta)
            probe_file = None
            if url_stream:
                url_dur = float(url_stream.get("duration") or raw_url_meta.get("duration") or 0.0)
                url_timeout = effective_probe_timeout(url_dur)
                ext_tag = (url_stream.get("high_ext") if (url_stream.get("prefer_single_high") and not dry) else url_stream.get("low_ext")) or "mkv"
                try:
                    if url_stream.get("prefer_single_high") and not dry:
                        log(f"[1/4] 外链：探路+取帧合并直拉（{url_stream['high_q']}，免逐帧 seek）...")
                        t0 = time.time()
                        probe_file = ytdlp_download_probe(
                            url_stream["high_url"],
                            tmpdir / f"probe.{ext_tag}",
                            headers=url_stream.get("high_headers") or "",
                            timeout=url_timeout,
                        )
                        size_mb = probe_file.stat().st_size / 1024 / 1024
                        log(f"      直拉流 {size_mb:.1f}MB，用时 {time.time() - t0:.1f}s")
                    else:
                        log(f"[1/4] 外链：下探路流（{url_stream['low_q']} 整段）...")
                        t0 = time.time()
                        probe_file = ytdlp_download_probe(
                            url_stream["low_url"],
                            tmpdir / f"probe.{ext_tag}",
                            headers=url_stream.get("low_headers") or "",
                            timeout=url_timeout,
                        )
                        size_mb = probe_file.stat().st_size / 1024 / 1024
                        log(f"      探路流 {size_mb:.1f}MB，用时 {time.time() - t0:.1f}s")
                except Exception as e:
                    log(f"      [回退] 外链直链探路失败（{e}），改用 yt-dlp 下载探路...")
                    url_stream = None
                    probe_file = None
            if probe_file is None:
                log("[1/4] 下载探路流（最低清晰度）...")
                probe_file = fetch_url(src, tmpdir, "low")
            meta = probe(probe_file)
            if not meta or not meta.get("duration"):
                raise RuntimeError(f"读不出视频元数据: {probe_file}")
        else:
            bc.require_ffmpeg(need_ffprobe=True)
            probe_file = Path(src)
            if not probe_file.exists():
                raise RuntimeError(f"文件不存在: {src}")
            name = name_override or bc.out_name("", probe_file.stem)
            meta = probe(probe_file)
            if not meta or not meta.get("duration"):
                raise RuntimeError(f"读不出视频元数据: {probe_file}")

        if bili:
            log(f"[2/4] 元数据: {meta['duration']}s")
        elif dy:
            log(f"[2/4] 元数据: {dy['width']}x{dy['height']} {meta['duration']}s")
        else:
            log(f"[2/4] 元数据: {meta.get('width')}x{meta.get('height')} {meta.get('fps')}fps {meta['duration']}s")

        eff_fps = effective_sample_fps(meta["duration"], sample_fps=sample_fps)
        log(f"[3/4] 分块变化扫描（{eff_fps:.1f}fps 采样）...")
        t0 = time.time()
        scores, times, areas = scan_scores(probe_file, fps=eff_fps)
        if len(scores) == 0:
            raise RuntimeError("扫描没有拿到任何帧，视频可能损坏")
        log(f"      用时 {time.time() - t0:.1f}s，得分 中位 {np.median(scores):.2f} "
            f"P{pct:.0f} {np.percentile(scores, pct):.2f} 最大 {scores.max():.2f}")

        avg_area = float(areas.mean()) if len(areas) else 0.0
        kind = "实拍/剪辑" if avg_area >= 0.25 else "讲解/录屏"
        cover_ratio = 0.5 if kind == "实拍/剪辑" else 0.4
        dedupe_thr = 1.5
        eff_max = effective_max_frames(meta["duration"], max_frames=max_frames, default_max=default_max_frames)
        eff_gap = effective_min_gap(meta["duration"], min_gap=min_gap, max_frames=eff_max)
        cue_times = bc.extract_visual_cue_times(subtitle_segments) if subtitle_segments else []
        cue_note = f"，视觉指向加权 {len(cue_times)} 处" if cue_times else ""
        log(f"      类型：{kind}（整幅变化占比 {avg_area:.0%}）"
            f" → 预算 {eff_max} 帧，覆盖比 {cover_ratio:.0%}，最小间隔 {eff_gap:.1f}s{cue_note}")

        points = pick_points(
            scores, times, pct=pct, max_frames=eff_max,
            min_gap=eff_gap, duration=meta["duration"],
            cover_ratio=cover_ratio, sample_fps=eff_fps,
            snap_stable=snap_stable, must_include=must_include,
            cue_times=cue_times,
        )
        points = [round(float(t), 3) for t in points]
        log("      选出 %d 个时刻: %s%s" % (
            len(points),
            ", ".join(f"{t:.1f}s" for t in points[:12]),
            " ..." if len(points) > 12 else "",
        ))

        if bili:
            real_dur = float(bili.get("duration_stream") or bili.get("duration") or 0)
        elif dy:
            real_dur = float(dy.get("duration_stream") or dy.get("duration") or meta.get("duration") or 0)
        elif url_stream:
            real_dur = float(url_stream.get("duration") or meta.get("duration") or 0)
        else:
            real_dur = float(meta.get("duration") or 0)
        if real_dur > 0.2:
            limit = real_dur - 0.15
            clamped = sorted(set(round(min(t, limit), 2) for t in points if t <= real_dur))
            if len(clamped) != len(points):
                if bili:
                    log(f"      按流时长 {real_dur:.2f}s 校正（API 报 {bili.get('duration_api', 0):.0f}s），"
                        f"去掉 {len(points) - len(clamped)} 个超界点")
                else:
                    log(f"      按视频时长 {real_dur:.2f}s 校正，去掉 {len(points) - len(clamped)} 个超界点")
            points = clamped

        if dry:
            log("[4/4] --dry，不取帧")
            return {"meta": meta, "points": points, "frames": [], "name": name, "sheet_layout": {}}

        outdir = outroot / name
        if bili:
            if bili.get("prefer_single_high") or bili.get("same_stream"):
                log(f"[4/4] 直接从本地已拉取的高清流截帧（{bili['high_q']}，零额外流量）...")
                t0 = time.time()
                frames = grab_frames(points, outdir / "frames", src_path=probe_file)
            else:
                log(f"[4/4] 按需取帧（对着 {bili['high_q']} 流逐个 seek，不下载整段）...")
                t0 = time.time()
                frames = grab_frames(
                    points, outdir / "frames",
                    stream_url=bili["high_url"],
                    backup_urls=bili.get("high_urls"),
                    headers=bc.ff_headers(_cookie()),
                    gap=gap,
                    reuse_existing=not force,
                )
            log(f"      用时 {time.time() - t0:.1f}s")
        elif dy:
            if dy.get("same_stream") or dy.get("prefer_single_high"):
                log(f"[4/4] 直接从本地已拉取的高清流截帧（{dy['high_q']}，零额外流量）...")
                t0 = time.time()
                frames = grab_frames(points, outdir / "frames", src_path=probe_file)
            else:
                log(f"[4/4] 按需取帧（对着 {dy['high_q']} 流逐个 seek，不下载整段）...")
                t0 = time.time()
                frames = grab_frames(
                    points, outdir / "frames",
                    stream_url=dy["high_url"],
                    backup_urls=dy.get("high_urls"),
                    headers=dc.ff_headers(),
                    gap=gap,
                    reuse_existing=not force,
                )
            log(f"      用时 {time.time() - t0:.1f}s")
        elif url_stream:
            if url_stream.get("prefer_single_high") or url_stream.get("same_stream"):
                log(f"[4/4] 直接从本地已拉取的高清流截帧（{url_stream['high_q']}，零额外流量）...")
                t0 = time.time()
                frames = grab_frames(points, outdir / "frames", src_path=probe_file)
            else:
                log(f"[4/4] 按需取帧（对着 {url_stream['high_q']} 外链直链逐个 seek，不下载整段）...")
                t0 = time.time()
                frames = grab_frames(
                    points,
                    outdir / "frames",
                    stream_url=url_stream["high_url"],
                    headers=url_stream.get("high_headers") or "",
                    gap=gap,
                    reuse_existing=not force,
                )
                if not frames and points:
                    log("      [回退] 外链远程 Range 取帧失败，改为 yt-dlp 下载高清流本地截帧...")
                    full_file = fetch_url(src, tmpdir, "high")
                    frames = grab_frames(points, outdir / "frames", src_path=full_file, reuse_existing=not force)
            log(f"      用时 {time.time() - t0:.1f}s")
        else:
            if is_url(src):
                log("[4/4] 下载高清流用于取帧...")
                full_file = fetch_url(src, tmpdir, "high")
            else:
                full_file = probe_file
            t0 = time.time()
            frames = grab_frames(points, outdir / "frames", src_path=full_file)
            log(f"      用时 {time.time() - t0:.1f}s")

        frames, skipped = dedupe_frames(frames, threshold=dedupe_thr, max_keep=eff_max)
        sheets, sheet_meta = build_contact_sheets(frames, outdir / "sheets")
        if sheets:
            orient = "竖屏" if sheet_meta.get("orientation") == "portrait" else "横屏"
            log(f"      联系表 {len(sheets)} 张（{sheet_meta.get('cols')}×{sheet_meta.get('rows')} {orient}，精确到 0.1s）")

        subtitle_strips = []
        hard_sub_det = None
        strip_mode = str(subtitle_strip or "off").strip().lower()
        if strip_mode in ("auto", "on") and probe_file and Path(probe_file).is_file():
            if strip_mode == "auto":
                hard_sub_det = detect_bottom_hard_subs(probe_file, duration=real_dur)
                run_strip = bool(hard_sub_det.get("detected"))
                log(
                    "      硬字幕探测：%s（edge=%.3f, diff=%.1f）"
                    % ("检测到，生成字幕条拼图" if run_strip else "未检测到明显底部硬字幕，跳过",
                       hard_sub_det.get("p75_dx") or 0.0, hard_sub_det.get("med_diff") or 0.0)
                )
            else:
                hard_sub_det = {"mode": "on", "detected": True}
                run_strip = True
            if run_strip:
                subtitle_strips, strip_meta = build_subtitle_strip_sheets(
                    probe_file,
                    real_dur,
                    outdir / "sheets",
                    segments=subtitle_segments,
                    max_sheets=max_strip_sheets,
                )
                if subtitle_strips:
                    log(f"      字幕条拼图 {len(subtitle_strips)} 张（{strip_meta.get('strips')} 句，零额外流量）")

        info = {
            "source": str(src),
            "name": name,
            "media_kind": "video",
            "probe": meta,
            "bili": {
                k: bili[k]
                for k in ("bvid", "page", "part", "total_pages", "cid", "title", "low_q", "high_q", "codec", "prefer_single_high")
                if k in bili
            } if bili else None,
            "douyin": {
                k: dy[k]
                for k in ("aweme_id", "title", "author", "media_kind", "low_q", "high_q", "codec", "same_stream")
            } if dy else None,
            "url_stream": {
                k: url_stream[k]
                for k in ("low_q", "high_q", "width", "height", "prefer_single_high", "same_stream")
            } if url_stream else None,
            "video_kind": kind,
            "avg_change_area": round(avg_area, 3),
            "params": {
                "max_frames": eff_max, "min_gap": eff_gap,
                "cover_ratio": cover_ratio, "dedupe_threshold": dedupe_thr,
                "pct": pct, "sample_fps": eff_fps, "snap_stable": snap_stable,
            },
            "points": points,
            "contact_sheets": sheets,
            "sheet_layout": sheet_meta,
            "subtitle_strips": subtitle_strips,
            "hard_sub_detection": hard_sub_det,
            "frames": (
                [{"t": t, "file": f, "representative": True} for t, f in frames]
                + [{"t": t, "file": f, "representative": False} for t, f in skipped]
            ),
        }
        outdir.mkdir(parents=True, exist_ok=True)
        bc.atomic_write(outdir / "meta.json", json.dumps(info, ensure_ascii=False, indent=2))
        log(f"      完成: {len(frames)} 帧 → {outdir}")
        return info

    finally:
        if tmpdir and tmpdir.exists():
            shutil.rmtree(tmpdir, ignore_errors=True)


def parse_timestamps(spec: str):
    """解析逗号/空格分隔的时间点字符串（支持秒数或 mm:ss / hh:mm:ss），返回去重升序秒数列表。"""
    tokens = [x.strip() for x in re.split(r"[\s,，;；]+", str(spec or "").strip()) if x.strip()]
    if not tokens:
        raise ValueError("未提供有效时间点（示例：--at 02:40,165.5）")
    vals = []
    for tok in tokens:
        if ":" in tok:
            parts = tok.split(":")
            if len(parts) not in (2, 3):
                raise ValueError(f"无法解析时间格式: {tok}")
            try:
                nums = [float(p) for p in parts]
            except ValueError:
                raise ValueError(f"无法解析时间格式: {tok}")
            if any(math.isnan(x) or math.isinf(x) or x < 0 for x in nums):
                raise ValueError(f"时间点不能为负数或无效值: {tok}")
            if len(nums) == 2:
                m, s = nums
                if s >= 60:
                    raise ValueError(f"秒数应小于 60: {tok}")
                sec = m * 60.0 + s
            else:
                h, m, s = nums
                if m >= 60 or s >= 60:
                    raise ValueError(f"分/秒应小于 60: {tok}")
                sec = h * 3600.0 + m * 60.0 + s
        else:
            try:
                sec = float(tok)
            except ValueError:
                raise ValueError(f"无法解析时间格式: {tok}")
            if math.isnan(sec) or math.isinf(sec) or sec < 0:
                raise ValueError(f"时间点不能为负数或无效值: {tok}")
        vals.append(round(sec, 3))
    return sorted(set(vals))


_CROP_PRESETS = {
    "bottom": (0.0, 0.72, 1.0, 0.28),
    "top": (0.0, 0.0, 1.0, 0.28),
    "center": (0.15, 0.15, 0.70, 0.70),
    "left": (0.0, 0.0, 0.50, 1.0),
    "right": (0.50, 0.0, 0.50, 1.0),
}


def parse_crop_spec(spec: str):
    """Parse --crop preset (bottom/top/center/left/right) or normalized/pixel x,y,w,h."""
    s = str(spec or "").strip()
    if not s:
        raise ValueError("未提供有效的 --crop 区域")
    key = s.lower()
    if key in _CROP_PRESETS:
        x, y, w, h = _CROP_PRESETS[key]
        return ("ratio", x, y, w, h, key)

    parts = [p.strip() for p in re.split(r"[,，\s]+", s) if p.strip()]
    if len(parts) != 4:
        raise ValueError(f"无法解析 --crop 参数: {spec}（支持 bottom/top/center/left/right 或 x,y,w,h）")
    try:
        x, y, w, h = [float(p) for p in parts]
    except ValueError:
        raise ValueError(f"无法解析 --crop 数值: {spec}")
    if any(math.isnan(v) or math.isinf(v) for v in (x, y, w, h)):
        raise ValueError(f"--crop 包含无效数值: {spec}")
    if x < 0 or y < 0 or w <= 0 or h <= 0:
        raise ValueError(f"--crop 坐标须非负且宽高须大于 0: {spec}")

    if max(x, y, w, h) <= 1.0 and x + w <= 1.001 and y + h <= 1.001:
        return ("ratio", x, y, w, h, "crop")
    if w < 1 or h < 1:
        raise ValueError(f"像素模式 --crop 宽高须至少为 1: {spec}")
    return ("px", x, y, w, h, "crop")


def crop_frame_file(img_path, crop_parsed, crops_dir: Path) -> str:
    """Crop a region from img_path using Pillow and upscale small strips for readability."""
    from PIL import Image

    mode, x, y, w, h, tag = crop_parsed
    crops_dir = Path(crops_dir)
    crops_dir.mkdir(parents=True, exist_ok=True)
    src_p = Path(img_path)
    out_p = crops_dir / f"{src_p.stem}_{tag}.jpg"

    with Image.open(src_p) as im:
        iw, ih = im.size
        if mode == "ratio":
            left = int(round(x * iw))
            top = int(round(y * ih))
            right = int(round((x + w) * iw))
            bottom = int(round((y + h) * ih))
        else:
            left = int(round(x))
            top = int(round(y))
            right = int(round(x + w))
            bottom = int(round(y + h))

        left = max(0, min(left, max(0, iw - 1)))
        top = max(0, min(top, max(0, ih - 1)))
        right = max(left + 1, min(right, iw))
        bottom = max(top + 1, min(bottom, ih))

        cropped = im.crop((left, top, right, bottom)).convert("RGB")
        cw, ch = cropped.size
        if ch < 360 and cw < 1200 and max(cw, ch) > 0:
            scale = min(2.0, 1920.0 / float(max(cw, ch)))
            if scale > 1.05:
                resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)
                cropped = cropped.resize(
                    (max(1, int(round(cw * scale))), max(1, int(round(ch * scale)))),
                    resample,
                )
        cropped.save(str(out_p), quality=92)
    return str(out_p)


def expand_with_pad(points, pad_sec: float = 0.0, duration: float = 0.0):
    """Expand target timestamps with +/- pad_sec envelope, clamped to [0, duration - 0.15]."""
    pts = [float(t) for t in (points or []) if float(t) >= 0]
    pad = float(pad_sec or 0.0)
    if math.isnan(pad) or math.isinf(pad) or pad < 0:
        raise ValueError(f"--pad 不能为负数或无效值: {pad_sec}")
    if pad <= 0:
        out = []
        for t in pts:
            v = min(t, duration - 0.15) if duration > 0.2 else t
            out.append(round(max(0.0, v), 3))
        return sorted(set(out))

    expanded = []
    limit = (duration - 0.15) if duration > 0.2 else None
    for t in pts:
        for cand in (max(0.0, t - pad), t, t + pad):
            if limit is not None:
                cand = min(cand, limit)
            expanded.append(round(max(0.0, cand), 2))
    return sorted(set(expanded))


def grab_at(src, outroot, timestamps, gap=0.5, name_override=None, bili_view=None, pad=0.0, crop_spec=None):
    """按指定时间点直接补抽原尺寸帧（跳过 360p 探路流与全片扫描，不覆盖现有 meta.json/sheets）。"""
    crop_parsed = parse_crop_spec(crop_spec) if crop_spec else None
    points = sorted(set(round(float(t), 3) for t in (timestamps or [])))
    if not points:
        raise ValueError("未提供有效时间点")
    if any(t < 0 for t in points):
        raise ValueError("时间点不能为负数")
    pad_val = float(pad or 0.0)
    if math.isnan(pad_val) or math.isinf(pad_val) or pad_val < 0:
        raise ValueError("--pad 不能为负数或无效值")

    bc.require_ffmpeg(need_ffprobe=True)

    tmpdir = None
    outroot = Path(outroot)
    try:
        bili = None
        dy = None
        url_stream = None
        src_path = None
        if is_bili(src):
            log("[1/2] B站：取元数据与流地址（跳过探路流）...")
            bili = bili_prepare(src, view=bili_view)
            name = name_override or bc.out_name(bili["bvid"], bili["title"], page=bili.get("page", 1))
            real_dur = float(bili.get("duration_stream") or bili.get("duration") or 0)
        elif dc.is_douyin(src):
            log("[1/2] 抖音：取元数据与流地址（跳过探路流）...")
            dy = douyin_prepare(src)
            if dy.get("media_kind") == "images":
                raise RuntimeError("该抖音链接为图文作品，无需按时间点补抽视频帧")
            name = name_override or bc.out_name(f"dy_{dy['aweme_id']}", dy["title"])
            real_dur = float(dy.get("duration_stream") or dy.get("duration") or 0)
        elif is_url(src):
            tmpdir = Path(tempfile.mkdtemp(prefix="vsf_at_"))
            url_meta = ytdlp_meta(src)
            name = name_override or url_folder_name(src, url_meta)
            url_stream = ytdlp_pick_streams(url_meta)
            if url_stream:
                log(f"[1/2] 外链：解析高画质直链（{url_stream['high_q']}，跳过整片下载）...")
                real_dur = float(url_stream.get("duration") or url_meta.get("duration") or 0)
            else:
                log("[1/2] 下载高清流用于定点抽帧...")
                src_path = fetch_url(src, tmpdir, "high")
                meta = probe(src_path) or {}
                real_dur = float(meta.get("duration") or url_meta.get("duration") or 0)
        else:
            src_path = Path(src)
            if not src_path.exists():
                raise RuntimeError(f"文件不存在: {src}")
            name = name_override or bc.out_name("", src_path.stem)
            meta = probe(src_path) or {}
            real_dur = float(meta.get("duration") or 0)

        if real_dur > 0.2:
            valid_raw = [t for t in points if t <= real_dur]
            if not valid_raw:
                raise RuntimeError(f"指定时间点均超出视频时长 ({real_dur:.1f}s)")
            points = valid_raw
        points = expand_with_pad(points, pad_sec=pad_val, duration=real_dur)

        outdir = outroot / name
        log(f"[2/2] 按需定点抽帧（{len(points)} 个时刻: {', '.join(f'{t:.2f}s' for t in points)}）...")
        if bili:
            frames = grab_frames(
                points, outdir / "frames",
                stream_url=bili["high_url"],
                backup_urls=bili.get("high_urls"),
                headers=bc.ff_headers(_cookie()),
                gap=gap,
            )
        elif dy:
            frames = grab_frames(
                points, outdir / "frames",
                stream_url=dy["high_url"],
                backup_urls=dy.get("high_urls"),
                headers=dc.ff_headers(),
                gap=gap,
            )
        elif url_stream:
            frames = grab_frames(
                points, outdir / "frames",
                stream_url=url_stream["high_url"],
                headers=url_stream.get("high_headers") or "",
                gap=gap,
            )
            if not frames and points:
                log("      [回退] 外链定点 Range 取帧失败，改为 yt-dlp 下载高清流本地截帧...")
                src_path = fetch_url(src, tmpdir, "high")
                frames = grab_frames(points, outdir / "frames", src_path=src_path)
        else:
            frames = grab_frames(points, outdir / "frames", src_path=src_path)

        frame_items = []
        crops = []
        for t, f in frames:
            item = {"t": t, "file": f}
            if crop_parsed:
                cp = crop_frame_file(f, crop_parsed, outdir / "crops")
                item["crop_file"] = cp
                crops.append(cp)
            frame_items.append(item)

        log(f"      完成: {len(frames)} 帧 → {outdir / 'frames'}")
        return {
            "name": name,
            "out_dir": str(outdir),
            "points": points,
            "frames": frame_items,
            "crops": crops,
            "duration": real_dur,
        }
    finally:
        if tmpdir and tmpdir.exists():
            shutil.rmtree(tmpdir, ignore_errors=True)


def _resolve_archive_dir(src: str, outroot: Path) -> Path:
    raw = str(src or "").strip()
    if raw:
        p = Path(raw).expanduser()
        if p.is_dir() and (p / "meta.json").is_file():
            return p
        if p.is_file() and p.name in ("meta.json", "index.md") and (p.parent / "meta.json").is_file():
            return p.parent

    clean = bc.extract_source(raw)
    outroot = Path(outroot)
    if outroot.is_dir():
        candidates = sorted(
            [d for d in outroot.iterdir() if d.is_dir() and (d / "meta.json").is_file()],
            key=lambda d: d.stat().st_mtime,
            reverse=True,
        )
        bvid, page = bc.parse_bili_ref(clean)
        if bvid:
            page_prefix = f"{bvid}_P{int(page)}_" if int(page or 1) > 1 else f"{bvid}_"
            for d in candidates:
                if d.name.startswith(page_prefix) and not (int(page or 1) == 1 and re.match(rf"^{re.escape(bvid)}_P\d+_", d.name)):
                    return d
            for d in candidates:
                if d.name.startswith(f"{bvid}_"):
                    return d
            for d in candidates:
                try:
                    mj = json.loads((d / "meta.json").read_text(encoding="utf-8"))
                    if (mj.get("info") or {}).get("bvid") == bvid:
                        return d
                except Exception:
                    pass
        elif dc.is_douyin(clean):
            dy_id = dc.extract_aweme_id_from_url(clean)
            if not dy_id:
                try:
                    dy_id = dc.resolve_aweme_id(clean)
                except Exception:
                    dy_id = ""
            if dy_id:
                for d in candidates:
                    if d.name.startswith(f"dy_{dy_id}_") or d.name == f"dy_{dy_id}":
                        return d
                for d in candidates:
                    try:
                        mj = json.loads((d / "meta.json").read_text(encoding="utf-8"))
                        info_d = mj.get("info") or {}
                        dy_d = mj.get("douyin") or {}
                        if str(info_d.get("aweme_id") or dy_d.get("aweme_id") or "") == dy_id:
                            return d
                    except Exception:
                        pass
        else:
            stem_name = bc.out_name("", Path(clean).stem)
            for d in candidates:
                if d.name == stem_name or d.name.startswith(f"{stem_name}_"):
                    return d
            for d in candidates:
                try:
                    mj = json.loads((d / "meta.json").read_text(encoding="utf-8"))
                    info_url = (mj.get("info") or {}).get("url") or ""
                    if clean and (mj.get("source") == clean or info_url == clean):
                        return d
                except Exception:
                    pass

    raise RuntimeError("未找到对应的已归档目录（meta.json），请先运行 video_digest.py 生成档案，或直接传入档案目录路径")


def _collect_existing_frames(archive_dir: Path, meta: dict):
    found = {}
    for item in (meta.get("frames") or []):
        if isinstance(item, dict):
            f = item.get("file") or item.get("path")
            if not f:
                continue
            fp = Path(f)
            if not fp.is_file():
                alt = archive_dir / "frames" / fp.name
                if alt.is_file():
                    fp = alt
            if fp.is_file() and fp.stat().st_size > 0:
                t = round(float(item.get("t") or 0.0), 3)
                found[str(fp.resolve())] = (t, str(fp))

    fdir = archive_dir / "frames"
    if fdir.is_dir():
        for fp in fdir.iterdir():
            if not fp.is_file() or fp.stat().st_size <= 0:
                continue
            m = re.match(r"^f(\d+(?:\.\d+)?)s\.(?:jpe?g|png)$", fp.name, re.I)
            if m:
                key = str(fp.resolve())
                if key not in found:
                    found[key] = (round(float(m.group(1)), 3), str(fp))

    return sorted(found.values(), key=lambda x: x[0])


def _norm_sub_text(s: str) -> str:
    return re.sub(r"\s+", "", str(s or "")).lower()


def _seg_fields(seg):
    if isinstance(seg, dict):
        return (
            float(seg.get("from") if seg.get("from") is not None else seg.get("start") or 0.0),
            float(seg.get("to") if seg.get("to") is not None else seg.get("end") or 0.0),
            str(seg.get("content") if seg.get("content") is not None else seg.get("text") or "").strip(),
        )
    if isinstance(seg, (list, tuple)) and len(seg) >= 3:
        return float(seg[0] or 0.0), float(seg[1] or 0.0), str(seg[2] or "").strip()
    return 0.0, 0.0, ""


def _match_segments_for_term(segments, term: str, max_hits: int = 3):
    q = _norm_sub_text(term)
    if not q:
        return []
    parsed = [_seg_fields(s) for s in (segments or [])]
    parsed = [(f, to, txt) for (f, to, txt) in parsed if txt]

    raw_hits = []
    for f, to, txt in parsed:
        if q in _norm_sub_text(txt):
            mid = round((f + to) / 2.0, 2) if to >= f else round(f, 2)
            raw_hits.append({"start": round(f, 2), "end": round(to, 2), "t": mid, "text": txt})

    if not raw_hits:
        for i in range(len(parsed) - 1):
            f1, to1, t1 = parsed[i]
            f2, to2, t2 = parsed[i + 1]
            if q in _norm_sub_text(t1 + t2):
                boundary = round(to1 if to1 > 0 else (f1 + to2) / 2.0, 2)
                raw_hits.append({
                    "start": round(f1, 2),
                    "end": round(max(to1, to2), 2),
                    "t": boundary,
                    "text": f"{t1}{t2}",
                })

    deduped = []
    for h in raw_hits:
        if deduped and abs(h["t"] - deduped[-1]["t"]) < 3.0:
            continue
        deduped.append(h)
        if len(deduped) >= max_hits:
            break
    return deduped


def find_and_grab(
    src,
    outroot,
    query_spec: str,
    pad: float = 0.0,
    crop_spec=None,
    reuse_tol: float = 2.0,
    max_per_term: int = 3,
    gap: float = 0.5,
):
    """Locate terms in archived meta.json subtitle segments, reuse nearby frames or grab missing ones."""
    terms = []
    seen_terms = set()
    for tok in re.split(r"[,，;；|]+", str(query_spec or "")):
        tk = tok.strip()
        if tk and tk not in seen_terms:
            seen_terms.add(tk)
            terms.append(tk)
    if not terms:
        raise ValueError("未提供有效检索词（示例：--find \"蓝牙版式,地理关系\"）")

    crop_parsed = parse_crop_spec(crop_spec) if crop_spec else None
    pad_val = float(pad or 0.0)
    if math.isnan(pad_val) or math.isinf(pad_val) or pad_val < 0:
        raise ValueError("--pad 不能为负数或无效值")

    archive_dir = _resolve_archive_dir(src, Path(outroot))
    meta = json.loads((archive_dir / "meta.json").read_text(encoding="utf-8"))
    info = meta.get("info") if isinstance(meta.get("info"), dict) else {}
    segments = info.get("segments") or meta.get("segments") or []
    if not segments:
        raise RuntimeError(f"档案中缺少带时间轴的字幕 segments: {archive_dir}")

    existing = _collect_existing_frames(archive_dir, meta)
    duration = float(info.get("duration") or (meta.get("probe") or {}).get("duration") or 0.0)

    term_hits = {}
    unmatched = []
    target_pool = []
    for term in terms:
        hits = _match_segments_for_term(segments, term, max_hits=max_per_term)
        if not hits:
            unmatched.append(term)
            continue
        term_hits[term] = hits
        for h in hits:
            targets = expand_with_pad([h["t"]], pad_sec=pad_val, duration=duration)
            h["target_points"] = targets
            target_pool.extend(targets)

    unique_targets = sorted(set(target_pool))
    resolved_by_target = {}
    missing_points = []
    reused_files = set()
    for tt in unique_targets:
        best = min(existing, key=lambda item: abs(item[0] - tt)) if existing else None
        if best is not None and abs(best[0] - tt) <= reuse_tol:
            resolved_by_target[tt] = {"t": best[0], "target_t": tt, "file": best[1], "reused": True}
            reused_files.add(best[1])
        else:
            missing_points.append(tt)

    grabbed_files = set()
    if missing_points:
        origin_src = info.get("url") or meta.get("source") or ""
        if not origin_src or Path(str(origin_src)) == archive_dir:
            if not is_bili(str(src)) and not is_url(str(src)):
                raise RuntimeError("档案缺少原始视频链接或路径（url/source），无法补抽缺失时刻")
            origin_src = src
        log(f"[--find] 复用 {len(reused_files)} 帧，补抽 {len(missing_points)} 个缺失时刻...")
        grabbed = grab_at(
            origin_src,
            archive_dir.parent,
            missing_points,
            gap=gap,
            name_override=archive_dir.name,
        )
        for gf in (grabbed.get("frames") or []):
            gt = float(gf.get("t") or 0.0)
            gpath = gf.get("file")
            if gpath:
                grabbed_files.add(gpath)
            # Match back to closest requested missing point
            cand_targets = [mp for mp in missing_points if mp not in resolved_by_target]
            if cand_targets:
                nearest_mp = min(cand_targets, key=lambda mp: abs(mp - gt))
                if abs(nearest_mp - gt) <= max(reuse_tol, 2.5):
                    resolved_by_target[nearest_mp] = {"t": gt, "target_t": nearest_mp, "file": gpath, "reused": False}
        for mp in missing_points:
            if mp not in resolved_by_target and (grabbed.get("frames") or []):
                best_g = min(grabbed["frames"], key=lambda gf: abs(float(gf.get("t") or 0.0) - mp))
                resolved_by_target[mp] = {
                    "t": float(best_g.get("t") or 0.0),
                    "target_t": mp,
                    "file": best_g.get("file"),
                    "reused": False,
                }
    else:
        log(f"[--find] 全部 {len(reused_files)} 帧已命中现有截图（0 流量复用）")

    crop_cache = {}
    crops_all = []
    matches = []
    for term in terms:
        if term not in term_hits:
            continue
        for h in term_hits[term]:
            frames_out = []
            for tt in h["target_points"]:
                rec = resolved_by_target.get(tt)
                if not rec or not rec.get("file"):
                    continue
                entry = dict(rec)
                if crop_parsed:
                    fp = entry["file"]
                    if fp not in crop_cache:
                        cp = crop_frame_file(fp, crop_parsed, archive_dir / "crops")
                        crop_cache[fp] = cp
                        crops_all.append(cp)
                    entry["crop_file"] = crop_cache[fp]
                frames_out.append(entry)
            matches.append({
                "term": term,
                "t": h["t"],
                "segment_start": h["start"],
                "segment_end": h["end"],
                "segment_text": h["text"],
                "frames": frames_out,
            })

    return {
        "ok": True,
        "mode": "find",
        "name": archive_dir.name,
        "out_dir": str(archive_dir),
        "terms": terms,
        "crop": crop_spec,
        "pad": pad_val,
        "reused_count": len(reused_files),
        "grabbed_count": len(grabbed_files),
        "matches": matches,
        "unmatched_terms": unmatched,
        "crops": crops_all,
    }


def _parse_single_ts(tok: str) -> float:
    ts = parse_timestamps(str(tok or "").strip())
    if len(ts) != 1:
        raise ValueError(f"无法解析单个时间点: {tok}")
    return float(ts[0])


def parse_time_range(spec: str, duration: float = 0.0):
    """Parse '--range' like '35:00-55:00', '01:10:00-01:25:00', '120~300', '35:00-', or '-10:00'."""
    raw = str(spec or "").strip()
    if not raw:
        raise ValueError("未提供时间区间（示例：--range 35:00-55:00）")
    m = re.match(r"^(.*?)\s*(?:-|~|\.\.|至|到)\s*(.*?)$", raw)
    if not m:
        raise ValueError(f"无法解析时间区间: {spec}（支持 35:00-55:00 / 120~300 / 01:10:00-01:25:00）")
    left, right = m.group(1).strip(), m.group(2).strip()
    if not left and not right:
        raise ValueError(f"时间区间起止不能同时为空: {spec}")
    dur = float(duration or 0.0)
    start_s = 0.0 if not left else _parse_single_ts(left)
    if not right:
        if dur <= 0.0:
            raise ValueError(f"未指定结束时间且无法获取视频时长: {spec}")
        end_s = dur
    else:
        end_s = _parse_single_ts(right)
    if start_s < 0.0 or end_s <= start_s:
        raise ValueError(f"时间区间无效（起始须小于结束）: {spec}")
    if dur > 0.2:
        if start_s >= dur:
            raise ValueError(f"区间起始 {start_s:.1f}s 超出视频时长 ({dur:.1f}s)")
        end_s = min(end_s, dur)
    if end_s - start_s < 1.0:
        raise ValueError(f"时间区间跨度至少需 1 秒: {spec}")
    return round(start_s, 3), round(end_s, 3)


def _fmt_range_tag(sec: float) -> str:
    val = int(round(max(0.0, float(sec))))
    if val >= 3600:
        return "%dh%02dm%02ds" % (val // 3600, (val % 3600) // 60, val % 60)
    return "%02dm%02ds" % (val // 60, val % 60)


def drill_range(
    src,
    outroot,
    range_spec: str,
    max_frames=None,
    min_gap=None,
    pct: float = 85.0,
    sample_fps=None,
    gap: float = 0.5,
    snap_stable: bool = True,
    crop_spec=None,
    reuse_tol: float = 2.0,
):
    """Drill down into a specific [start, end] time window without re-downloading full video or overwriting meta.json."""
    crop_parsed = parse_crop_spec(crop_spec) if crop_spec else None
    bc.require_ffmpeg(need_ffprobe=True)
    outroot = Path(outroot)

    # Resolve source (archived directory or direct URL/BV/local path)
    archive_dir = None
    meta = {}
    info_dict = {}
    segments = []
    existing = []
    origin_src = ""
    raw_src = str(src or "").strip()
    p_cand = Path(raw_src).expanduser() if raw_src else None
    if p_cand and ((p_cand.is_dir() and (p_cand / "meta.json").is_file()) or (
        p_cand.is_file() and p_cand.name in ("meta.json", "index.md") and (p_cand.parent / "meta.json").is_file()
    )):
        archive_dir = _resolve_archive_dir(raw_src, outroot)
    else:
        try:
            archive_dir = _resolve_archive_dir(raw_src, outroot)
        except Exception:
            archive_dir = None

    if archive_dir is not None and (archive_dir / "meta.json").is_file():
        meta = json.loads((archive_dir / "meta.json").read_text(encoding="utf-8"))
        info_dict = meta.get("info") if isinstance(meta.get("info"), dict) else {}
        segments = info_dict.get("segments") or meta.get("segments") or []
        existing = _collect_existing_frames(archive_dir, meta)
        origin_src = str(info_dict.get("url") or meta.get("source") or raw_src).strip()
    else:
        origin_src = bc.extract_source(raw_src)

    tmpdir = None
    bili = None
    dy = None
    local_path = None
    low_headers = ""
    low_urls = []
    high_urls = []
    high_headers = ""

    try:
        if is_bili(origin_src):
            bili = bili_prepare(origin_src)
            name = (archive_dir.name if archive_dir else None) or bc.out_name(
                bili["bvid"], bili["title"], page=bili.get("page", 1)
            )
            real_dur = float(bili.get("duration_stream") or bili.get("duration") or 0.0)
            low_urls = bili.get("low_urls") or [bili["low_url"]]
            low_headers = bc.ff_headers(_cookie())
            high_urls = bili.get("high_urls") or [bili["high_url"]]
            high_headers = low_headers
        elif dc.is_douyin(origin_src):
            dy = douyin_prepare(origin_src)
            if dy.get("media_kind") == "images":
                raise RuntimeError("该抖音链接为图文作品，无需按时间区间下钻")
            name = (archive_dir.name if archive_dir else None) or bc.out_name(f"dy_{dy['aweme_id']}", dy["title"])
            real_dur = float(dy.get("duration_stream") or dy.get("duration") or 0.0)
            low_urls = dy.get("low_urls") or [dy["low_url"]]
            low_headers = dc.ff_headers()
            high_urls = dy.get("high_urls") or [dy["high_url"]]
            high_headers = low_headers
        elif is_url(origin_src):
            tmpdir = Path(tempfile.mkdtemp(prefix="vsf_rng_"))
            url_meta = ytdlp_meta(origin_src)
            name = (archive_dir.name if archive_dir else None) or url_folder_name(origin_src, url_meta)
            url_stream = ytdlp_pick_streams(url_meta)
            if url_stream:
                real_dur = float(url_stream.get("duration") or url_meta.get("duration") or 0.0)
                low_urls = [url_stream["low_url"]]
                low_headers = url_stream.get("low_headers") or ""
                high_urls = [url_stream["high_url"]]
                high_headers = url_stream.get("high_headers") or ""
            else:
                local_path = fetch_url(origin_src, tmpdir, "high")
                pm = probe(local_path) or {}
                real_dur = float(pm.get("duration") or url_meta.get("duration") or 0.0)
        else:
            lp = Path(origin_src)
            if not lp.exists():
                raise RuntimeError(f"视频源不存在或无法回查原链: {origin_src}")
            local_path = lp
            name = (archive_dir.name if archive_dir else None) or bc.out_name("", lp.stem)
            pm = probe(lp) or {}
            real_dur = float(pm.get("duration") or 0.0)

        outdir = archive_dir or (outroot / name)
        if not existing and (outdir / "frames").is_dir():
            existing = _collect_existing_frames(outdir, meta)

        dur_for_range = real_dur or float(info_dict.get("duration") or (meta.get("probe") or {}).get("duration") or 0.0)
        start_s, end_s = parse_time_range(range_spec, duration=dur_for_range)
        span_s = end_s - start_s
        eff_fps = float(sample_fps) if sample_fps is not None else (3.0 if span_s <= 1200.0 else 1.5)
        eff_fps = max(0.2, eff_fps)

        log(f"[--range] 区间 {bc.format_ts_label(start_s)}–{bc.format_ts_label(end_s)}（{span_s:.1f}s，{eff_fps:.1f}fps 局部扫描）...")
        scores = np.array([], dtype=np.float32)
        times = np.array([], dtype=np.float32)
        areas = np.array([], dtype=np.float32)

        if low_urls:
            for cand_u in low_urls:
                scores, times, areas = scan_scores(
                    cand_u,
                    fps=eff_fps,
                    start_sec=start_s,
                    end_sec=end_s,
                    headers=low_headers,
                )
                if len(scores) > 0:
                    break
            if len(scores) == 0:
                if is_url(origin_src) and not local_path:
                    log(f"      [回退] 外链远程区间扫描失败，改用 yt-dlp 下载高清流扫描（{start_s:.1f}s-{end_s:.1f}s）...")
                    local_path = fetch_url(origin_src, tmpdir, "high")
                    low_urls, high_urls = [], []
                    scores, times, areas = scan_scores(local_path, fps=eff_fps, start_sec=start_s, end_sec=end_s)
                if len(scores) == 0:
                    raise RuntimeError(f"远程区间扫描失败（{start_s:.1f}s-{end_s:.1f}s），请稍后重试")
        else:
            scores, times, areas = scan_scores(
                local_path,
                fps=eff_fps,
                start_sec=start_s,
                end_sec=end_s,
            )
            if len(scores) == 0:
                raise RuntimeError(f"本地区间扫描未获取到帧（{start_s:.1f}s-{end_s:.1f}s）")

        avg_area = float(areas.mean()) if len(areas) else 0.0
        kind = "实拍/剪辑" if avg_area >= 0.25 else "讲解/录屏"
        cover_ratio = 0.5 if kind == "实拍/剪辑" else 0.4
        eff_max = effective_max_frames(span_s, max_frames=max_frames, default_max=24) if max_frames is None else max(2, int(max_frames))
        if max_frames is None:
            eff_max = min(24, max(6, eff_max))
        eff_gap = effective_min_gap(span_s, min_gap=min_gap, max_frames=eff_max)

        cue_times = [
            ct for ct in (bc.extract_visual_cue_times(segments) if segments else [])
            if start_s <= ct <= end_s
        ]
        # Shift window into [0, span_s] so pick_points coverage guard covers the interval rather than [0, start_s)
        rel_times = np.maximum(0.0, times - float(start_s))
        rel_cues = [max(0.0, ct - float(start_s)) for ct in cue_times]
        rel_points = pick_points(
            scores,
            rel_times,
            pct=pct,
            max_frames=eff_max,
            min_gap=eff_gap,
            duration=span_s,
            cover_ratio=cover_ratio,
            sample_fps=eff_fps,
            snap_stable=snap_stable,
            cue_times=rel_cues,
        )
        points = [round(start_s + float(t), 3) for t in rel_points]
        limit = (end_s - 0.15) if (dur_for_range <= 0 or end_s >= dur_for_range - 0.2) else end_s
        points = sorted(set(round(min(max(t, start_s), limit), 2) for t in points if start_s - 0.5 <= t <= end_s + 0.5))
        if not points:
            points = [round((start_s + end_s) / 2.0, 2)]

        # Reuse nearby frames from existing archive frames/, grab missing points only
        selected_frames = []
        missing_points = []
        reused_files = set()
        for pt in points:
            best = min(existing, key=lambda item: abs(item[0] - pt)) if existing else None
            if best is not None and abs(best[0] - pt) <= reuse_tol:
                selected_frames.append((best[0], best[1]))
                reused_files.add(best[1])
            else:
                missing_points.append(pt)

        grabbed_files = []
        if missing_points:
            log(f"[--range] 复用 {len(reused_files)} 帧，补抽 {len(missing_points)} 个缺失时刻...")
            if high_urls:
                new_got = grab_frames(
                    missing_points,
                    outdir / "frames",
                    stream_url=high_urls[0],
                    backup_urls=high_urls[1:],
                    headers=high_headers,
                    gap=gap,
                    reuse_existing=True,
                )
                if not new_got and is_url(origin_src):
                    log("      [回退] 外链区间远程取帧失败，改为 yt-dlp 下载高清流本地截帧...")
                    if not local_path:
                        local_path = fetch_url(origin_src, tmpdir, "high")
                    new_got = grab_frames(
                        missing_points,
                        outdir / "frames",
                        src_path=local_path,
                        reuse_existing=True,
                    )
            else:
                new_got = grab_frames(
                    missing_points,
                    outdir / "frames",
                    src_path=local_path,
                    reuse_existing=True,
                )
            grabbed_files = [fp for _, fp in new_got]
            selected_frames.extend(new_got)
        else:
            log(f"[--range] 全部 {len(reused_files)} 帧已命中现有截图（0 流量复用）")

        selected_frames = sorted({fp: (t, fp) for t, fp in selected_frames}.values(), key=lambda x: x[0])
        rep_frames, _ = dedupe_frames(selected_frames, threshold=1.5, max_keep=eff_max)

        range_tag = f"{_fmt_range_tag(start_s)}_{_fmt_range_tag(end_s)}"
        sheets, sheet_meta = build_contact_sheets(rep_frames, outdir / "sheets", prefix=f"range_{range_tag}")

        crops = []
        if crop_parsed:
            for _t, fp in rep_frames:
                crops.append(crop_frame_file(fp, crop_parsed, outdir / "crops"))

        sub_segs_win = []
        for s in (segments or []):
            sf, sto, stxt = _seg_fields(s)
            if stxt and sto >= start_s and sf <= end_s:
                sub_segs_win.append((sf, sto, stxt))
        transcript_excerpt = bc.format_transcript(sub_segs_win) if sub_segs_win else ""

        return {
            "ok": True,
            "mode": "range",
            "name": outdir.name,
            "out_dir": str(outdir),
            "range": [start_s, end_s],
            "range_label": f"{bc.format_ts_label(start_s)}-{bc.format_ts_label(end_s)}",
            "points": [round(float(t), 2) for t, _ in rep_frames],
            "reused_count": len(reused_files),
            "grabbed_count": len(grabbed_files),
            "frame_count": len(rep_frames),
            "frames": [{"t": t, "file": fp} for t, fp in rep_frames],
            "contact_sheets": sheets,
            "sheet_layout": sheet_meta,
            "crops": crops,
            "transcript_excerpt": transcript_excerpt,
        }
    finally:
        if tmpdir and tmpdir.exists():
            shutil.rmtree(tmpdir, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser(description="视频关键帧提取（分块变化检测 + 稳态选点 + 自动横竖屏联系表）")
    ap.add_argument("source", help="视频文件路径、URL 或已归档目录（配合 --find / --range）")
    ap.add_argument("-o", "--out", default=None, help="输出根目录（默认 ./video-digest-out；在技能目录内执行时自动落至 ~/video-digest-out）")
    ap.add_argument("--max-frames", type=int, default=None, help="最大关键帧预算（默认按片长自适应：短片 8~18、1-20m 40~60、长片 54~90）")
    ap.add_argument("--min-gap", type=float, default=None, help="最小帧间隔秒数（默认按片长自适应：长片 8s、短片 1.5~3s）")
    ap.add_argument("--pct", type=float, default=90.0)
    ap.add_argument("--fps", type=float, default=None, help="探路采样帧率（默认自适应：<=20m 3.0fps、20-60m 1.5fps、>60m 1.0fps）")
    ap.add_argument("--gap", type=float, default=0.5, help="B站取帧间隔秒数")
    ap.add_argument("--at", default=None, help="按指定时间点补抽原图（逗号分隔，支持秒数或 mm:ss，如 02:40,165.5），跳过全片探路")
    ap.add_argument("--find", default=None, help="在已归档字幕 segments 中反查可疑词精确时间并优先复用或补抽原帧（逗号分隔）")
    ap.add_argument("--range", dest="time_range", default=None, help="按时间区间局部高密度下钻（如 35:00-55:00），免重下整片并输出独立区间联系表")
    ap.add_argument("--pad", type=float, default=0.0, help="配合 --at 或 --find，在目标时刻前后扩展 ±N 秒包络帧")
    ap.add_argument("--crop", default=None, help="配合 --at / --find / --range 裁切放大局部区域（bottom/top/center/left/right 或 x,y,w,h）")
    ap.add_argument("--subtitle-strip", choices=["auto", "on", "off"], default="off", help="底部硬字幕条带拼图模式（auto/on/off）")
    ap.add_argument("--no-subtitle-strip", action="store_true", help="关闭底部硬字幕条带拼图")
    ap.add_argument("--no-snap", action="store_true", help="关闭稳态帧对齐（直接取变化峰值）")
    ap.add_argument("--dry", action="store_true", help="只检测不取帧")
    ap.add_argument("--force", action="store_true", help="已有帧也重跑")
    ap.add_argument("--json", action="store_true", help="以 JSON 格式输出摘要到 stdout（适合 Agent 调用）")
    a = ap.parse_args()

    global _LOG_TO_STDERR
    prev_log_mode = _LOG_TO_STDERR
    _LOG_TO_STDERR = bool(a.json)
    try:
        modes_active = sum(1 for x in (a.at, a.find, a.time_range) if x is not None)
        if modes_active > 1:
            raise RuntimeError("--at、--find 与 --range 不能同时使用，请择一运行")

        src = bc.extract_source(a.source)
        out_root = Path(a.out) if a.out else bc.default_out_root()
        if a.find is not None:
            res = find_and_grab(src, out_root, a.find, pad=a.pad, crop_spec=a.crop, gap=a.gap)
            if a.json:
                print(json.dumps(res, ensure_ascii=False))
            else:
                log(
                    f"[--find] 命中 {len(res['matches'])} 条 | 复用 {res['reused_count']} 帧 / 补抽 {res['grabbed_count']} 帧"
                    + (f" | 未命中: {','.join(res['unmatched_terms'])}" if res["unmatched_terms"] else "")
                )
            return 0

        if a.time_range is not None:
            res = drill_range(
                src,
                out_root,
                a.time_range,
                max_frames=a.max_frames,
                min_gap=a.min_gap,
                pct=a.pct if a.pct != 90.0 else 85.0,
                sample_fps=a.fps,
                gap=a.gap,
                snap_stable=not a.no_snap,
                crop_spec=a.crop,
            )
            if a.json:
                print(json.dumps(res, ensure_ascii=False))
            else:
                log(
                    f"[--range] {res['range_label']} | {res['frame_count']} 帧"
                    f"（复用 {res['reused_count']} / 补抽 {res['grabbed_count']}）→ {len(res['contact_sheets'])} 张局部联系表"
                )
            return 0

        if a.at is not None:
            try:
                ts = parse_timestamps(a.at)
            except ValueError as e:
                raise RuntimeError(str(e))
            res = grab_at(src, out_root, ts, gap=a.gap, pad=a.pad, crop_spec=a.crop)
            if a.json:
                print(json.dumps({
                    "ok": True,
                    "mode": "at",
                    "name": res["name"],
                    "out_dir": res["out_dir"],
                    "points": res["points"],
                    "frames": res["frames"],
                    "crops": res.get("crops") or [],
                    "frame_count": len(res["frames"]),
                    "duration": res["duration"],
                }, ensure_ascii=False))
            return 0

        strip_mode = "off" if a.no_subtitle_strip else a.subtitle_strip
        info = process(
            src,
            out_root,
            max_frames=a.max_frames,
            min_gap=a.min_gap,
            pct=a.pct,
            sample_fps=a.fps,
            dry=a.dry,
            gap=a.gap,
            force=a.force,
            snap_stable=not a.no_snap,
            subtitle_strip=strip_mode,
        )
        if a.json:
            outdir = out_root / info["name"]
            rep_frames = bc.normalize_frames(info.get("frames"), representative_only=True)
            payload = {
                "ok": True,
                "name": info["name"],
                "out_dir": str(outdir),
                "meta_json": str(outdir / "meta.json") if not a.dry else None,
                "contact_sheets": info.get("contact_sheets") or [],
                "sheet_layout": info.get("sheet_layout") or {},
                "subtitle_strips": info.get("subtitle_strips") or [],
                "hard_sub_detection": info.get("hard_sub_detection"),
                "frame_count": len(rep_frames),
                "points": info.get("points") or [],
                "video_kind": info.get("video_kind"),
                "duration": (info.get("meta") or info.get("probe") or {}).get("duration"),
                "skipped": bool(info.get("skipped")),
            }
            print(json.dumps(payload, ensure_ascii=False))
        return 0
    except (ValueError, RuntimeError, bc.BiliError, subprocess.TimeoutExpired) as e:
        if a.json:
            print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        else:
            bc.safe_print(f"[失败] {e}", stream=sys.stderr)
        return 1
    finally:
        _LOG_TO_STDERR = prev_log_mode


if __name__ == "__main__":
    sys.exit(main())
