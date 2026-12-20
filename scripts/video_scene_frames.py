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
import media_source as ms
import sheet_renderer as sr
import ytdlp_source as ys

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

def run(cmd, timeout=None, env=None):
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
    )


def probe(path):
    """Read local video/audio metadata via ffprobe. Returns dict or None."""
    r = run([
        "ffprobe", "-v", "error",
        "-show_entries", "stream=codec_type,width,height,r_frame_rate,avg_frame_rate,duration,codec_name:stream_disposition=attached_pic:format=duration",
        "-of", "json", str(path),
    ], timeout=60)
    try:
        d = json.loads(r.stdout)
    except Exception:
        return None
    streams = d.get("streams") or []
    fmt_dur = (d.get("format") or {}).get("duration")

    video_st = None
    has_audio = False
    for st in streams:
        if not isinstance(st, dict):
            continue
        ctype = str(st.get("codec_type") or "").lower()
        disp = st.get("disposition") if isinstance(st.get("disposition"), dict) else {}
        if ctype == "audio":
            has_audio = True
        elif ctype == "video":
            if int(disp.get("attached_pic") or 0) == 1:
                continue
            if video_st is None:
                video_st = st
        elif not ctype and st.get("width") and st.get("height") and video_st is None:
            # Compatibility with minimal mock ffprobe outputs lacking codec_type
            video_st = st

    if video_st is not None:
        dur = fmt_dur or video_st.get("duration") or 0
        fps_s = video_st.get("avg_frame_rate") or video_st.get("r_frame_rate") or "0/1"
        try:
            num, den = fps_s.split("/")
            fps = float(num) / float(den) if float(den) else 0.0
        except Exception:
            fps = 0.0
        return {
            "width": video_st.get("width"),
            "height": video_st.get("height"),
            "fps": round(fps, 3),
            "duration": round(float(dur), 2),
            "has_video": True,
            "has_audio": has_audio,
            "media_kind": "video",
        }

    ext_low = Path(str(path)).suffix.lower()
    if has_audio or (ext_low in ys.DIRECT_AUDIO_EXTS and fmt_dur):
        try:
            dur = float(fmt_dur or 0.0)
        except (TypeError, ValueError):
            dur = 0.0
        if dur <= 0.0:
            for st in streams:
                if isinstance(st, dict) and str(st.get("codec_type") or "").lower() == "audio":
                    try:
                        dur = float(st.get("duration") or 0.0)
                    except (TypeError, ValueError):
                        dur = 0.0
                    if dur > 0.0:
                        break
        return {
            "width": 0,
            "height": 0,
            "fps": 0.0,
            "duration": round(dur, 2),
            "has_video": False,
            "has_audio": True,
            "media_kind": "audio",
        }
    return None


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
    est_frames = effective_max_frames(dur_for_est, default_max=40)
    prefer_single_high = bc.should_prefer_single_high(est_low, est_high, same_stream=same_stream, est_frames=est_frames)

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


# ---------- Non-Bilibili URL Support (delegated to ytdlp_source.py) ----------

_normalize_ytdlp_chapters = ys._normalize_ytdlp_chapters
ytdlp_format_headers = ys.ytdlp_format_headers
_is_range_direct_format = ys._is_range_direct_format
_ytdlp_est_bytes = ys._ytdlp_est_bytes
_ytdlp_codec_rank = ys._ytdlp_codec_rank
ytdlp_pick_streams = ys.ytdlp_pick_streams
ytdlp_pick_subtitle_track = ys.ytdlp_pick_subtitle_track
url_folder_name = ys.url_folder_name
direct_media_folder_name = ys.direct_media_folder_name
is_direct_media_url = ys.is_direct_media_url
probe_direct_http_media = ys.probe_direct_http_media
is_playlist_url = ys.is_playlist_url


def ytdlp_meta(url, timeout=45) -> dict:
    """Fetch metadata (including chapters & format streams) for a non-Bilibili URL via yt-dlp."""
    return ys.ytdlp_meta(url, timeout=timeout, run_fn=run)


def ytdlp_download_probe(stream_url, dst, headers="", retries=2, timeout=180):
    """Download direct HTTP video stream via ffmpeg stream copy (preserves source container)."""
    return ys.ytdlp_download_probe(
        stream_url, dst, headers=headers, retries=retries, timeout=timeout,
        run_fn=run, unlink_fn=_unlink_quiet,
    )


def fetch_url(url, workdir, quality="low", timeout=600):
    return ys.fetch_url(url, workdir, quality=quality, timeout=timeout, run_fn=run)


def ytdlp_playlist_items(url, timeout=45, max_items=200) -> dict:
    """Fetch flat playlist entries via yt-dlp without downloading any video."""
    return ys.ytdlp_playlist_items(url, timeout=timeout, max_items=max_items, run_fn=run)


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
    use_proxy = bool(is_url(str(path)) and not is_bili(str(path)) and not dc.is_douyin(str(path)))
    ff_env = ys.ffmpeg_proxy_env() if use_proxy else None
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=ff_env)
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


def _settle_chapter_anchor(mv, scores, times, fps=3.0, max_shift=2.5, median_score=None, duration=None) -> float:
    """Shift a non-pinned chapter anchor off intro black screens or fade transitions (within +2.5s)."""
    if len(scores) == 0 or len(times) == 0:
        return round(float(mv), 3)
    med = float(np.median(scores)) if median_score is None else float(median_score)
    trans_thr = max(med * 1.5, 4.0)
    end_lim = (float(duration) - 0.15) if (duration and float(duration) > 0.2) else float(times[-1])
    hi = min(float(mv) + float(max_shift), end_lim)
    if hi <= float(mv):
        return round(float(mv), 3)

    if float(mv) <= 0.5:
        intro_hi = min(hi, float(mv) + 1.6)
        idxs = np.where((times > float(mv)) & (times <= intro_hi))[0]
        if len(idxs):
            high_rel = [int(k) for k in idxs if float(scores[int(k)]) >= trans_thr]
            if high_rel:
                first_jump = high_rel[0]
                cand = snap_to_stable(first_jump, scores, times, fps=fps, max_lookahead=max_shift, median_score=med)
                return round(min(max(float(mv), cand), hi), 3)
        return round(float(mv), 3)

    win_lo = max(0.0, float(mv) - 0.35)
    win_hi = min(hi, float(mv) + 0.8)
    idxs = np.where((times >= win_lo) & (times <= win_hi))[0]
    if len(idxs):
        idx_peak = int(idxs[int(np.argmax(scores[idxs]))])
        if float(scores[idx_peak]) >= trans_thr:
            cand = snap_to_stable(idx_peak, scores, times, fps=fps, max_lookahead=max_shift, median_score=med)
            if cand >= float(mv):
                return round(min(cand, hi), 3)
    return round(float(mv), 3)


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
    pinned_times=None,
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

    pinned_set = set()
    for pt in (pinned_times or []):
        try:
            pinned_set.add(round(float(pt), 3))
        except (TypeError, ValueError):
            pass

    must_pts = []
    for mt in (must_include or []):
        try:
            mv = round(float(mt), 3)
            if 0.0 <= mv <= end:
                is_pinned = any(abs(mv - p) <= 0.2 for p in pinned_set)
                if (not is_pinned) and snap_stable:
                    mv = _settle_chapter_anchor(
                        mv, work_scores, times, fps=sample_fps, max_shift=2.5, median_score=med, duration=end
                    )
                    mv = min(max(0.0, round(mv, 3)), end)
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

    hdr_low = str(headers or "").lower()
    is_cn_platform = ("bilibili.com" in hdr_low) or ("douyin.com" in hdr_low)
    ff_env = ys.ffmpeg_proxy_env() if (cand_urls and not is_cn_platform) else None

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
                r = ys._call_run(run, cmd, timeout=timeout, env=ff_env) if ff_env is not None else run(cmd, timeout=timeout)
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


# ---------- Step 4: Sliding-Window Dedupe & Contact Sheets (delegated to sheet_renderer.py) ----------

_frame_signature = sr._frame_signature
_detect_portrait = sr._detect_portrait
build_contact_sheets = sr.build_contact_sheets
detect_bottom_hard_subs_from_arrays = sr.detect_bottom_hard_subs_from_arrays
render_subtitle_strip_sheets = sr.render_subtitle_strip_sheets
parse_crop_spec = sr.parse_crop_spec
crop_frame_file = sr.crop_frame_file


def dedupe_frames(
    frames,
    threshold=1.5,
    keep_at_least=4,
    max_keep=None,
    window=6,
    local_block_threshold=12.0,
    protected_times=None,
    protected_tol=1.0,
):
    return sr.dedupe_frames(
        frames, threshold=threshold, keep_at_least=keep_at_least,
        max_keep=max_keep, window=window, log_fn=log,
        local_block_threshold=local_block_threshold,
        protected_times=protected_times,
        protected_tol=protected_tol,
    )


def detect_bottom_hard_subs(video_path, duration: float = 0.0, num_samples: int = 12) -> dict:
    return sr.detect_bottom_hard_subs(video_path, duration=duration, num_samples=num_samples, probe_fn=probe)


def select_subtitle_strip_times(duration: float, segments=None, max_strips: int = 48):
    return sr.select_subtitle_strip_times(duration, segments=segments, max_strips=max_strips, seg_fields_fn=_seg_fields)


def build_subtitle_strip_sheets(
    video_path,
    duration: float,
    out_dir: Path,
    segments=None,
    rows_per_sheet: int = 16,
    max_sheets: int = 3,
):
    return sr.build_subtitle_strip_sheets(
        video_path, duration, out_dir, segments=segments,
        rows_per_sheet=rows_per_sheet, max_sheets=max_sheets,
        probe_fn=probe, seg_fields_fn=_seg_fields,
    )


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
    extra_cue_times=None,
    focus_time=None,
    pinned_times=None,
):
    tmpdir = None
    outroot = Path(outroot)
    ops = sys.modules[__name__]

    try:
        media = ms.resolve_media(
            src,
            ops,
            name_override=name_override,
            bili_view=bili_view,
            douyin_item=douyin_item,
            url_meta=url_meta,
        )
        name = media.name

        if media.media_kind == "audio":
            raise RuntimeError("输入为纯音频文件（无视频画面流），请改用 video_digest.py 处理（可选 --whisper 转录）")

        if media.media_kind == "images":
            meta = {"width": media.width, "height": media.height, "fps": 0.0, "duration": 0.0}
            dy = media.raw
            log(f"      {dy['title']}（图文 {len(media.images)} 张）")
            if not force and bc.frames_done(outroot / name):
                return ms.load_cached_frames_result(outroot / name, media, log_fn=log)
            if dry:
                log("[2/4] --dry，不下载图片")
                return {
                    "meta": meta, "points": [], "frames": [], "name": name,
                    "sheet_layout": {}, "media_kind": "images", "video_kind": "图文笔记",
                }
            outdir = outroot / name
            log(f"[2/4] 下载高清原图（共 {len(media.images)} 张，无需 ffmpeg）...")
            t0 = time.time()
            frames = dc.download_douyin_images(media.images, outdir / "frames")
            sheets, sheet_meta = build_contact_sheets(frames, outdir / "sheets", label_mode="index")
            if sheets:
                orient = "竖屏" if sheet_meta.get("orientation") == "portrait" else "横屏"
                log(f"      联系表 {len(sheets)} 张（{sheet_meta.get('cols')}×{sheet_meta.get('rows')} {orient}，按序号）")
            dy_img_meta = dict(media.meta_summary or {})
            dy_img_meta["image_count"] = len(frames)
            info = {
                "source": str(src),
                "name": name,
                "media_kind": "images",
                "probe": meta,
                "douyin": dy_img_meta,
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

        if media.kind in ("bilibili", "douyin"):
            title = media.raw.get("title") or name
            log(f"      {title}{media.header_note}")
            if media.low_q or media.high_q:
                log(f"      探路 {media.low_q} / 取帧 {media.high_q} {media.codec}".rstrip())
            if media.kind == "bilibili" and media.duration:
                log(f"      真实时长 {media.duration:.2f}s（API 报 {media.duration_api:.0f}s）")

        if media.kind != "local":
            if not force and bc.frames_done(outroot / name):
                return ms.load_cached_frames_result(outroot / name, media, log_fn=log)
            tmpdir = Path(tempfile.mkdtemp(prefix="vsf_dy_" if media.kind == "douyin" else "vsf_"))

        scout_mode = "local" if media.kind == "local" else ("single_high" if (media.prefer_single_high and not dry and media.high_urls) else "dual_stream")
        process_warnings = []
        probe_file, meta = ms.acquire_probe_file(media, tmpdir, ops, dry=dry)

        if media.kind == "bilibili":
            log(f"[2/4] 元数据: {meta['duration']}s")
        elif media.kind == "douyin":
            log(f"[2/4] 元数据: {media.width}x{media.height} {meta['duration']}s")
        else:
            log(f"[2/4] 元数据: {meta.get('width')}x{meta.get('height')} {meta.get('fps')}fps {meta['duration']}s")

        eff_fps = effective_sample_fps(meta["duration"], sample_fps=sample_fps)
        sw = int(meta.get("width") or media.width or 0)
        sh = int(meta.get("height") or media.height or 0)
        scan_w, scan_h = (144, 256) if (sh > sw > 0) else (256, 144)
        log(f"[3/4] 分块变化扫描（{eff_fps:.1f}fps 采样，{scan_w}x{scan_h}）...")
        t0 = time.time()
        if (scan_w, scan_h) != (256, 144):
            scores, times, areas = scan_scores(probe_file, fps=eff_fps, width=scan_w, height=scan_h)
        else:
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
        if extra_cue_times:
            merged_cues = sorted(
                float(x) for x in [*cue_times, *extra_cue_times]
                if x is not None and float(x) >= 0.0
            )
            dedup_cues = []
            for ct in merged_cues:
                if not dedup_cues or (ct - dedup_cues[-1]) >= 3.0:
                    dedup_cues.append(round(ct, 2))
            cue_times = dedup_cues

        eff_focus = focus_time
        if eff_focus is None and is_url(src):
            eff_focus = bc.parse_url_start_time(src)
        dur_ref = float(media.duration or meta.get("duration") or 0.0)
        valid_focus = (
            round(float(eff_focus), 2)
            if (eff_focus is not None and 0.0 < float(eff_focus) and (dur_ref <= 0.0 or float(eff_focus) <= dur_ref))
            else None
        )
        eff_must = list(must_include or [])
        eff_pinned = []
        for pt in (pinned_times or []):
            try:
                eff_pinned.append(round(float(pt), 3))
            except (TypeError, ValueError):
                pass
        if valid_focus is not None:
            eff_must.append(valid_focus)
            eff_pinned.append(valid_focus)

        cue_note = f"，视觉指向/高能加权 {len(cue_times)} 处" if cue_times else ""
        log(f"      类型：{kind}（整幅变化占比 {avg_area:.0%}）"
            f" → 预算 {eff_max} 帧，覆盖比 {cover_ratio:.0%}，最小间隔 {eff_gap:.1f}s{cue_note}")

        points = pick_points(
            scores, times, pct=pct, max_frames=eff_max,
            min_gap=eff_gap, duration=meta["duration"],
            cover_ratio=cover_ratio, sample_fps=eff_fps,
            snap_stable=snap_stable, must_include=eff_must,
            cue_times=cue_times, pinned_times=eff_pinned or None,
        )
        points = [round(float(t), 3) for t in points]
        log("      选出 %d 个时刻: %s%s" % (
            len(points),
            ", ".join(f"{t:.1f}s" for t in points[:12]),
            " ..." if len(points) > 12 else "",
        ))

        real_dur = float(media.duration or meta.get("duration") or 0)
        if real_dur > 0.2:
            limit = real_dur - 0.15
            clamped = sorted(set(round(min(t, limit), 2) for t in points if t <= real_dur))
            if len(clamped) != len(points):
                if media.kind == "bilibili":
                    log(f"      按流时长 {real_dur:.2f}s 校正（API 报 {media.duration_api:.0f}s），"
                        f"去掉 {len(points) - len(clamped)} 个超界点")
                else:
                    log(f"      按视频时长 {real_dur:.2f}s 校正，去掉 {len(points) - len(clamped)} 个超界点")
            points = clamped

        if dry:
            log("[4/4] --dry，不取帧")
            return {
                "meta": meta,
                "points": points,
                "frames": [],
                "name": name,
                "sheet_layout": {},
                "scout_mode": scout_mode,
                "warnings": bc.normalize_warnings(process_warnings),
            }

        outdir = outroot / name
        t0 = time.time()
        frames = ms.grab_media_frames(
            media, points, outdir / "frames", probe_file, tmpdir, ops,
            gap=gap, reuse_existing=not force,
        )
        log(f"      用时 {time.time() - t0:.1f}s")

        protected_pts = list(eff_pinned)
        for mt in eff_must:
            try:
                mv = float(mt)
            except (TypeError, ValueError):
                continue
            cands = [p for p in points if mv - 0.25 <= p <= mv + 2.6]
            if cands:
                protected_pts.append(min(cands, key=lambda p: abs(p - mv)))
            else:
                protected_pts.append(mv)

        frames, skipped = dedupe_frames(
            frames,
            threshold=dedupe_thr,
            max_keep=eff_max,
            protected_times=protected_pts or None,
        )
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
            "scout_mode": scout_mode,
            "probe": meta,
            "bili": media.meta_summary if media.meta_field == "bili" else None,
            "douyin": media.meta_summary if media.meta_field == "douyin" else None,
            "url_stream": media.meta_summary if media.meta_field == "url_stream" else None,
            "video_kind": kind,
            "avg_change_area": round(avg_area, 3),
            "params": {
                "max_frames": eff_max, "min_gap": eff_gap,
                "cover_ratio": cover_ratio, "dedupe_threshold": dedupe_thr,
                "pct": pct, "sample_fps": eff_fps, "snap_stable": snap_stable,
                "scout_mode": scout_mode,
            },
            "points": points,
            "focus_time": valid_focus,
            "contact_sheets": sheets,
            "sheet_layout": sheet_meta,
            "subtitle_strips": subtitle_strips,
            "hard_sub_detection": hard_sub_det,
            "warnings": bc.normalize_warnings(process_warnings),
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


# Crop helpers delegated to sheet_renderer.py (re-exported above)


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


def _build_spot_sheets(
    frame_pairs,
    crop_pairs,
    outdir: Path,
    prefix: str,
    make_sheet: str = "auto",
    crop_parsed=None,
    min_auto_frames: int = 4,
    min_auto_crop_strips: int = 4,
):
    """Build grid contact sheets or slim vertical crop strips for --at / --find results."""
    sheet_mode = str(make_sheet or "auto").strip().lower()
    if sheet_mode == "off" or not frame_pairs:
        return [], {}

    use_crop_pairs = bool(crop_parsed and crop_pairs)
    is_slim_crop = False
    if use_crop_pairs:
        from PIL import Image
        first_w = first_h = 0
        try:
            with Image.open(crop_pairs[0][1]) as _im0:
                first_w, first_h = _im0.size
        except Exception:
            first_w = first_h = 0
        is_slim_crop = bool(first_h > 0 and (first_w / float(first_h)) > 2.5)

    if sheet_mode == "on":
        should_sheet = len(frame_pairs) >= 1
    else:
        if is_slim_crop:
            should_sheet = len(crop_pairs) >= max(1, int(min_auto_crop_strips))
        else:
            should_sheet = len(frame_pairs) >= max(1, int(min_auto_frames))

    if not should_sheet:
        return [], {}

    if use_crop_pairs and is_slim_crop:
        from PIL import Image
        strip_items = []
        try:
            for t_c, cp_path in crop_pairs:
                with Image.open(cp_path) as _cim:
                    strip_items.append((t_c, _cim.copy()))
            sheets, sheet_meta = render_subtitle_strip_sheets(
                strip_items,
                outdir,
                rows_per_sheet=16,
                max_sheets=3,
                strip_width=960,
                prefix=f"{prefix}_crop",
            )
            if sheet_meta:
                sheet_meta["mode"] = "crop_strips"
            return sheets, sheet_meta
        finally:
            for _, _sim in strip_items:
                try:
                    _sim.close()
                except Exception:
                    pass

    if use_crop_pairs:
        sheets, sheet_meta = build_contact_sheets(crop_pairs, outdir, prefix=f"{prefix}_crop")
        if sheet_meta:
            sheet_meta["mode"] = "crop_grid"
        return sheets, sheet_meta

    sheets, sheet_meta = build_contact_sheets(frame_pairs, outdir, prefix=prefix)
    if sheet_meta:
        sheet_meta["mode"] = "grid"
    return sheets, sheet_meta


def grab_at(
    src,
    outroot,
    timestamps,
    gap=0.5,
    name_override=None,
    bili_view=None,
    pad=0.0,
    crop_spec=None,
    make_sheet="auto",
):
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
    ops = sys.modules[__name__]
    archive_outdir = None
    archive_name = None
    media_src = src
    src_path = Path(str(src or "").strip()).expanduser()
    if src_path.is_dir():
        meta_file = src_path / "meta.json"
        if not meta_file.is_file():
            raise RuntimeError(f"输入是目录而非视频文件或有效视频档案目录: {src}")
        try:
            mj = json.loads(meta_file.read_text(encoding="utf-8"))
        except Exception as e:
            raise RuntimeError(f"无法解析档案目录的 meta.json: {e}") from e
        origin = str(((mj.get("info") or {}).get("url") or mj.get("source") or "")).strip()
        if not origin:
            raise RuntimeError(f"档案目录缺少原始视频来源，无法定点补抽: {src_path}")
        media_src = bc.extract_source(origin)
        archive_outdir = src_path
        archive_name = src_path.name
    try:
        media = ms.resolve_media(media_src, ops, name_override=name_override, bili_view=bili_view, for_spot=True)
        if media.media_kind == "images":
            raise RuntimeError("该抖音链接为图文作品，无需按时间点补抽视频帧")
        if media.media_kind == "audio":
            raise RuntimeError("输入为纯音频文件（无视频画面流），请改用 video_digest.py 处理（可选 --whisper 转录）")
        name = archive_name or media.name
        if media.kind == "url":
            tmpdir = Path(tempfile.mkdtemp(prefix="vsf_at_"))
            if media.high_urls:
                log(f"[1/2] 外链：解析高画质直链（{media.high_q}，跳过整片下载）...")
            else:
                ms.ensure_local_high_if_needed(media, tmpdir, ops)
        real_dur = float(media.duration or 0.0)

        if real_dur > 0.2:
            valid_raw = [t for t in points if t <= real_dur]
            if not valid_raw:
                raise RuntimeError(f"指定时间点均超出视频时长 ({real_dur:.1f}s)")
            points = valid_raw
        points = expand_with_pad(points, pad_sec=pad_val, duration=real_dur)

        outdir = archive_outdir if archive_outdir is not None else (outroot / name)
        log(f"[2/2] 按需定点抽帧（{len(points)} 个时刻: {', '.join(f'{t:.2f}s' for t in points)}）...")
        frames = ms.grab_media_frames(
            media, points, outdir / "frames", media.local_path, tmpdir, ops,
            gap=gap, reuse_existing=True, verbose=False,
        )
        if not frames:
            raise RuntimeError("未能抽取到任何有效画面帧（请检查视频来源或时间点是否超出时长）")

        frame_items = []
        crops = []
        for t, f in frames:
            item = {"t": t, "file": f}
            if crop_parsed:
                cp = crop_frame_file(f, crop_parsed, outdir / "crops")
                item["crop_file"] = cp
                crops.append(cp)
            frame_items.append(item)

        sheets = []
        sheet_meta = {}
        if frames:
            at_tag = f"{_fmt_range_tag(frames[0][0])}_{_fmt_range_tag(frames[-1][0])}"
            crop_pairs = [(item["t"], item["crop_file"]) for item in frame_items if item.get("crop_file")]
            sheets, sheet_meta = _build_spot_sheets(
                frames,
                crop_pairs,
                outdir / "sheets",
                prefix=f"at_{at_tag}",
                make_sheet=make_sheet,
                crop_parsed=crop_parsed,
                min_auto_frames=4,
                min_auto_crop_strips=4,
            )
            if sheets:
                log(f"      已生成定点联系表 {len(sheets)} 张 → {sheets[0]}")

        log(f"      完成: {len(frames)} 帧 → {outdir / 'frames'}")
        return {
            "name": name,
            "out_dir": str(outdir),
            "points": points,
            "frames": frame_items,
            "crops": crops,
            "contact_sheets": sheets,
            "sheet_layout": sheet_meta,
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
    raw = str(s or "").lower()
    clean = re.sub(r"[\W_]+", "", raw)
    if clean:
        return clean
    return re.sub(r"\s+", "", raw)


def _select_spread_hits(hits: list, max_hits: int) -> list:
    """Keep up to max_hits evenly spread across first/middle/last occurrences."""
    if not hits:
        return []
    cap = max(1, int(max_hits))
    n = len(hits)
    if n <= cap:
        return list(hits)
    if cap == 1:
        return [hits[0]]
    idx = sorted(set(round(i * (n - 1) / (cap - 1)) for i in range(cap)))
    return [hits[i] for i in idx]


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


def _match_segments_for_term_stats(segments, term: str, max_hits: int = 3):
    q = _norm_sub_text(term)
    if not q:
        return [], []
    parsed = [_seg_fields(s) for s in (segments or [])]
    parsed = [(f, to, txt) for (f, to, txt) in parsed if txt]
    n_p = len(parsed)

    def _ctx_at(idx_prev: int, idx_next: int):
        cb = parsed[idx_prev][2][:80] if 0 <= idx_prev < n_p else ""
        ca = parsed[idx_next][2][:80] if 0 <= idx_next < n_p else ""
        return cb, ca

    raw_hits = []
    for i, (f, to, txt) in enumerate(parsed):
        if q in _norm_sub_text(txt):
            mid = round((f + to) / 2.0, 2) if to >= f else round(f, 2)
            cb, ca = _ctx_at(i - 1, i + 1)
            raw_hits.append({
                "start": round(f, 2),
                "end": round(to, 2),
                "t": mid,
                "text": txt,
                "context_before": cb,
                "context_after": ca,
            })

    if not raw_hits:
        for i in range(n_p - 1):
            f1, to1, t1 = parsed[i]
            f2, to2, t2 = parsed[i + 1]
            if q in _norm_sub_text(t1 + t2):
                boundary = round(to1 if to1 > 0 else (f1 + to2) / 2.0, 2)
                cb, ca = _ctx_at(i - 1, i + 2)
                raw_hits.append({
                    "start": round(f1, 2),
                    "end": round(max(to1, to2), 2),
                    "t": boundary,
                    "text": f"{t1}{t2}",
                    "context_before": cb,
                    "context_after": ca,
                })

    deduped_all = []
    for h in raw_hits:
        if deduped_all and abs(h["t"] - deduped_all[-1]["t"]) < 3.0:
            continue
        deduped_all.append(h)

    all_hit_times = [round(float(h["t"]), 2) for h in deduped_all]
    selected = _select_spread_hits(deduped_all, max_hits=max_hits)
    return selected, all_hit_times


def _match_segments_for_term(segments, term: str, max_hits: int = 3):
    selected, _ = _match_segments_for_term_stats(segments, term, max_hits=max_hits)
    return selected


def find_and_grab(
    src,
    outroot,
    query_spec: str,
    pad: float = 0.0,
    crop_spec=None,
    reuse_tol: float = 2.0,
    max_per_term: int = 3,
    gap: float = 0.5,
    make_sheet: str = "auto",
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
    chapters_pool = [
        (ch, "chapter") for ch in (info.get("chapters") or meta.get("chapters") or []) if isinstance(ch, dict)
    ] + [
        (ch, "comment_timeline") for ch in (info.get("comment_timeline") or meta.get("comment_timeline") or []) if isinstance(ch, dict)
    ]
    if not segments and not chapters_pool:
        raise RuntimeError(f"档案中缺少带时间轴的字幕 segments: {archive_dir}")

    existing = _collect_existing_frames(archive_dir, meta)
    duration = float(info.get("duration") or (meta.get("probe") or {}).get("duration") or 0.0)

    term_hits = {}
    term_summary = {}
    unmatched = []
    target_pool = []
    for term in terms:
        hits, all_hit_times = (
            _match_segments_for_term_stats(segments, term, max_hits=max_per_term)
            if segments
            else ([], [])
        )
        if not hits and chapters_pool:
            q_norm = _norm_sub_text(term)
            ch_hits_all = []
            for ch, ch_src in chapters_pool:
                ch_title = str(ch.get("title") or ch.get("content") or "").strip()
                if ch_title and q_norm in _norm_sub_text(ch_title):
                    st_t = round(float(ch.get("from") or 0.0), 2)
                    en_t = round(float(ch.get("to") or st_t), 2)
                    target_t = st_t
                    if pad_val <= 0 and (
                        (en_t - st_t >= 6.0)
                        or (en_t <= st_t and (duration <= 0.0 or st_t + 2.0 < duration))
                    ):
                        shifted = st_t + 1.5
                        if duration > 0.2:
                            shifted = min(shifted, duration - 0.15)
                        target_t = round(max(st_t, shifted), 2)
                    ch_hits_all.append({
                        "start": st_t,
                        "end": en_t,
                        "t": target_t,
                        "text": ch_title,
                        "context_before": "",
                        "context_after": "",
                        "source": ch_src,
                    })
            all_hit_times = [round(float(item["t"]), 2) for item in ch_hits_all]
            hits = _select_spread_hits(ch_hits_all, max_hits=max_per_term)
        if not hits:
            unmatched.append(term)
            term_summary[term] = {
                "total_hits": 0,
                "selected_hits": 0,
                "all_hit_times": [],
                "truncated": False,
            }
            continue
        term_hits[term] = hits
        term_summary[term] = {
            "total_hits": len(all_hit_times),
            "selected_hits": len(hits),
            "all_hit_times": all_hit_times,
            "truncated": len(all_hit_times) > len(hits),
        }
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
    seen_fp = {}
    seen_cp = {}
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
                fp = entry["file"]
                ft = float(entry.get("t") or 0.0)
                if fp and fp not in seen_fp and Path(fp).is_file():
                    seen_fp[fp] = (ft, fp)
                if crop_parsed:
                    if fp not in crop_cache:
                        cp = crop_frame_file(fp, crop_parsed, archive_dir / "crops")
                        crop_cache[fp] = cp
                        crops_all.append(cp)
                    entry["crop_file"] = crop_cache[fp]
                    if crop_cache[fp] not in seen_cp and Path(crop_cache[fp]).is_file():
                        seen_cp[crop_cache[fp]] = (ft, crop_cache[fp])
                frames_out.append(entry)
            matches.append({
                "term": term,
                "t": h["t"],
                "segment_start": h["start"],
                "segment_end": h["end"],
                "segment_text": h["text"],
                "context_before": h.get("context_before") or "",
                "context_after": h.get("context_after") or "",
                "source": h.get("source") or "subtitle",
                "frames": frames_out,
            })

    spot_frame_pairs = sorted(seen_fp.values(), key=lambda x: x[0])
    spot_crop_pairs = sorted(seen_cp.values(), key=lambda x: x[0])
    sheets, sheet_meta = [], {}
    if spot_frame_pairs:
        find_tag = f"{_fmt_range_tag(spot_frame_pairs[0][0])}_{_fmt_range_tag(spot_frame_pairs[-1][0])}"
        sheets, sheet_meta = _build_spot_sheets(
            spot_frame_pairs,
            spot_crop_pairs,
            archive_dir / "sheets",
            prefix=f"find_{find_tag}",
            make_sheet=make_sheet,
            crop_parsed=crop_parsed,
            min_auto_frames=4,
            min_auto_crop_strips=2,
        )
        if sheets:
            log(f"[--find] 已生成结果拼图 {len(sheets)} 张 → {sheets[0]}")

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
        "term_summary": term_summary,
        "matches": matches,
        "unmatched_terms": unmatched,
        "crops": crops_all,
        "contact_sheets": sheets,
        "sheet_layout": sheet_meta,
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
    ops = sys.modules[__name__]
    try:
        media = ms.resolve_media(
            origin_src,
            ops,
            name_override=archive_dir.name if archive_dir else None,
            for_range=True,
        )
        if media.media_kind == "images":
            raise RuntimeError("该抖音链接为图文作品，无需按时间区间下钻")
        if media.media_kind == "audio":
            raise RuntimeError("输入为纯音频文件（无视频画面流），无需按时间区间下钻")
        name = media.name
        if media.kind == "url":
            tmpdir = Path(tempfile.mkdtemp(prefix="vsf_rng_"))
            if not media.low_urls:
                ms.ensure_local_high_if_needed(media, tmpdir, ops)
        real_dur = float(media.duration or 0.0)

        outdir = archive_dir or (outroot / name)
        if not existing and (outdir / "frames").is_dir():
            existing = _collect_existing_frames(outdir, meta)

        dur_for_range = real_dur or float(info_dict.get("duration") or (meta.get("probe") or {}).get("duration") or 0.0)
        start_s, end_s = parse_time_range(range_spec, duration=dur_for_range)
        span_s = end_s - start_s
        eff_fps = float(sample_fps) if sample_fps is not None else (3.0 if span_s <= 1200.0 else 1.5)
        eff_fps = max(0.2, eff_fps)
        rw = int(media.width or (meta.get("probe") or {}).get("width") or 0)
        rh = int(media.height or (meta.get("probe") or {}).get("height") or 0)
        scan_w, scan_h = (144, 256) if (rh > rw > 0) else (256, 144)

        log(f"[--range] 区间 {bc.format_ts_label(start_s)}–{bc.format_ts_label(end_s)}（{span_s:.1f}s，{eff_fps:.1f}fps 局部扫描）...")
        scores = np.array([], dtype=np.float32)
        times = np.array([], dtype=np.float32)
        areas = np.array([], dtype=np.float32)

        scan_kw = {"width": scan_w, "height": scan_h} if (scan_w, scan_h) != (256, 144) else {}
        if media.low_urls:
            for cand_u in media.low_urls:
                scores, times, areas = scan_scores(
                    cand_u,
                    fps=eff_fps,
                    start_sec=start_s,
                    end_sec=end_s,
                    headers=media.low_headers,
                    **scan_kw,
                )
                if len(scores) > 0:
                    break
            if len(scores) == 0:
                if media.kind == "url" and not media.local_path:
                    log(f"      [回退] 外链远程区间扫描失败，改用 yt-dlp 下载高清流扫描（{start_s:.1f}s-{end_s:.1f}s）...")
                    media.low_urls = []
                    media.high_urls = []
                    ms.ensure_local_high_if_needed(media, tmpdir, ops)
                    scores, times, areas = scan_scores(media.local_path, fps=eff_fps, start_sec=start_s, end_sec=end_s, **scan_kw)
                if len(scores) == 0:
                    raise RuntimeError(f"远程区间扫描失败（{start_s:.1f}s-{end_s:.1f}s），请稍后重试")
        else:
            scores, times, areas = scan_scores(
                media.local_path,
                fps=eff_fps,
                start_sec=start_s,
                end_sec=end_s,
                **scan_kw,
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
            new_got = ms.grab_media_frames(
                media,
                missing_points,
                outdir / "frames",
                media.local_path,
                tmpdir,
                ops,
                gap=gap,
                reuse_existing=True,
                verbose=False,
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
    ap.add_argument("--max-hits", type=int, default=3, help="配合 --find 指定每个关键词最多抽取的命中处数（默认 3，全片跨度均匀代表抽样）")
    ap.add_argument("--range", dest="time_range", default=None, help="按时间区间局部高密度下钻（如 35:00-55:00），免重下整片并输出独立区间联系表")
    ap.add_argument("--pad", type=float, default=0.0, help="配合 --at 或 --find，在目标时刻前后扩展 ±N 秒包络帧")
    ap.add_argument("--crop", default=None, help="配合 --at / --find / --range 裁切放大局部区域（bottom/top/center/left/right 或 x,y,w,h）")
    ap.add_argument("--sheet", choices=["auto", "on", "off"], default="auto", help="配合 --at 拼联系表模式（auto: >=4 张自动拼；on/off 显式开关）")
    ap.add_argument("--no-sheet", action="store_true", help="配合 --at 关闭自动联系表拼图")
    ap.add_argument("--subtitle-strip", choices=["auto", "on", "off"], default="off", help="底部硬字幕条带拼图模式（auto/on/off）")
    ap.add_argument("--no-subtitle-strip", action="store_true", help="关闭底部硬字幕条带拼图")
    ap.add_argument("--no-snap", action="store_true", help="关闭稳态帧对齐（直接取变化峰值）")
    ap.add_argument("--dry", action="store_true", help="只检测不取帧")
    ap.add_argument("--force", action="store_true", help="已有帧也重跑")
    ap.add_argument("--cookies-from-browser", default=None, help="显式指定 yt-dlp 读取哪个浏览器的 Cookie（如 chrome/edge/firefox，默认不自动读取）")
    ap.add_argument("--cookies", default=None, help="显式指定 yt-dlp 使用的 Netscape 格式 cookies.txt 文件路径")
    ap.add_argument("--proxy", default=None, help="显式指定外链与 yt-dlp 请求使用的代理地址（如 http://127.0.0.1:7890）")
    ap.add_argument("--json", action="store_true", help="以 JSON 格式输出摘要到 stdout（适合 Agent 调用）")
    a = ap.parse_args()

    global _LOG_TO_STDERR
    prev_log_mode = _LOG_TO_STDERR
    _LOG_TO_STDERR = bool(a.json)
    prev_yt_opts = ys.set_runtime_options(
        cookies_from_browser=a.cookies_from_browser,
        cookies=a.cookies,
        proxy=a.proxy,
    )
    try:
        modes_active = sum(1 for x in (a.at, a.find, a.time_range) if x is not None)
        if modes_active > 1:
            raise RuntimeError("--at、--find 与 --range 不能同时使用，请择一运行")

        src = bc.extract_source(a.source)
        out_root = Path(a.out) if a.out else bc.default_out_root()
        if a.find is not None:
            sheet_mode = "off" if a.no_sheet else a.sheet
            res = find_and_grab(
                src, out_root, a.find,
                pad=a.pad, crop_spec=a.crop,
                max_per_term=max(1, int(a.max_hits or 3)),
                gap=a.gap, make_sheet=sheet_mode,
            )
            if a.json:
                out_res = dict(res)
                out_res.setdefault("schema_version", bc.JSON_SCHEMA_VERSION)
                out_res["warnings"] = bc.normalize_warnings(out_res.get("warnings"))
                print(json.dumps(out_res, ensure_ascii=False))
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
                out_res = dict(res)
                out_res.setdefault("schema_version", bc.JSON_SCHEMA_VERSION)
                out_res["warnings"] = bc.normalize_warnings(out_res.get("warnings"))
                print(json.dumps(out_res, ensure_ascii=False))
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
            sheet_mode = "off" if a.no_sheet else a.sheet
            res = grab_at(src, out_root, ts, gap=a.gap, pad=a.pad, crop_spec=a.crop, make_sheet=sheet_mode)
            if a.json:
                print(json.dumps({
                    "ok": True,
                    "schema_version": bc.JSON_SCHEMA_VERSION,
                    "mode": "at",
                    "name": res["name"],
                    "out_dir": res["out_dir"],
                    "points": res["points"],
                    "frames": res["frames"],
                    "crops": res.get("crops") or [],
                    "contact_sheets": res.get("contact_sheets") or [],
                    "sheet_layout": res.get("sheet_layout") or {},
                    "frame_count": len(res["frames"]),
                    "duration": res["duration"],
                    "warnings": bc.normalize_warnings(res.get("warnings")),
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
                "schema_version": bc.JSON_SCHEMA_VERSION,
                "name": info["name"],
                "out_dir": str(outdir),
                "meta_json": str(outdir / "meta.json") if not a.dry else None,
                "contact_sheets": info.get("contact_sheets") or [],
                "sheet_layout": info.get("sheet_layout") or {},
                "subtitle_strips": info.get("subtitle_strips") or [],
                "hard_sub_detection": info.get("hard_sub_detection"),
                "frame_count": len(rep_frames),
                "points": info.get("points") or [],
                "focus_time": info.get("focus_time"),
                "video_kind": info.get("video_kind"),
                "scout_mode": info.get("scout_mode"),
                "duration": (info.get("meta") or info.get("probe") or {}).get("duration"),
                "skipped": bool(info.get("skipped")),
                "warnings": bc.normalize_warnings(info.get("warnings")),
            }
            print(json.dumps(payload, ensure_ascii=False))
        return 0
    except (ValueError, RuntimeError, bc.BiliError, subprocess.TimeoutExpired) as e:
        if a.json:
            print(json.dumps({"ok": False, "schema_version": bc.JSON_SCHEMA_VERSION, "error": str(e)}, ensure_ascii=False))
        else:
            bc.safe_print(f"[失败] {e}", stream=sys.stderr)
        return 1
    finally:
        ys.restore_runtime_options(prev_yt_opts)
        _LOG_TO_STDERR = prev_log_mode


if __name__ == "__main__":
    sys.exit(main())
