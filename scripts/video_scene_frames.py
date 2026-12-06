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

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bili_common as bc

DEFAULT_OUT = Path(os.environ.get("VIDEO_DIGEST_OUT") or "./video-digest-out")

_COOKIE = None
_LOG_TO_STDERR = False


def log(msg):
    stream = sys.stderr if _LOG_TO_STDERR else sys.stdout
    print(msg, file=stream)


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
    return {
        "bvid": bvid,
        "page": page_info["page"],
        "part": page_info["part"],
        "total_pages": page_info["total_pages"],
        "cid": cid,
        "title": view.get("title"),
        "duration": api_dur,
        "duration_api": api_dur,
        "duration_stream": stream_duration(high_urls[0], bc.ff_headers(_cookie()), api_dur),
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


# ---------- Non-Bilibili URL Support (optional yt-dlp) ----------

def ytdlp_meta(url, timeout=45) -> dict:
    """Fetch metadata for a non-Bilibili URL via yt-dlp without downloading the video."""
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
        }
    except Exception:
        return {}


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

def scan_scores(path, fps=3.0, width=256, height=144, tiles=8):
    """Downscale to width x height grayscale at sample fps and compute 8x8 block-max diffs."""
    cmd = [
        "ffmpeg", "-v", "error", "-i", str(path),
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
                times.append(i / fps)
            prev = cur
            i += 1
    finally:
        p.stdout.close()
        p.wait()
    return (
        np.array(scores, dtype=np.float32),
        np.array(times, dtype=np.float32),
        np.array(areas, dtype=np.float32),
    )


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
):
    """Allocate frame budget: coverage guard (+ optional must_include chapter anchors) and scene-change peaks."""
    if len(scores) == 0:
        return []
    end = float(duration) if duration else (float(times[-1]) if len(times) else 0.0)
    if end <= 0:
        return []

    n_budget = max(2, int(max_frames))
    n_cover = max(2, int(round(n_budget * max(0.2, min(cover_ratio, 1.0)))))
    cover_gap = end / n_cover
    eff_gap = max(0.5, min(min_gap, cover_gap * 0.5))
    med = float(np.median(scores))

    def _pick_at(idx):
        if snap_stable:
            return snap_to_stable(idx, scores, times, fps=sample_fps, median_score=med)
        return float(times[idx])

    guard = []
    cursor = 0.0
    while cursor < end:
        nxt = min(cursor + cover_gap, end)
        mask = (times >= cursor) & (times < nxt)
        if mask.any():
            local = np.where(mask)[0]
            best_idx = int(local[int(np.argmax(scores[local]))])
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
        thr = float(np.percentile(scores, pct))
        cand = np.where(scores >= thr)[0]
        for idx in cand[np.argsort(-scores[cand])]:
            if len(picked) >= n_budget:
                break
            t = _pick_at(int(idx))
            if all(abs(t - p) >= eff_gap for p in picked):
                picked.append(t)

    merged = sorted(set(picked))
    if len(merged) > n_budget:
        span = max(float(times[-1]), 1e-6)

        def score_of(t):
            i = min(int(t * len(scores) / span), len(scores) - 1)
            return float(scores[i])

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
):
    """Extract one full-res JPEG per timestamp; remote streams support backupUrl failover & timeout."""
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
        if dst.exists() and dst.stat().st_size > 0:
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


def build_contact_sheets(frames, outdir):
    """
    Build contact sheets with automatic portrait/landscape cell layout and aspect-preserving padding.
    Returns (sheets, sheet_meta).
    """
    try:
        from PIL import Image, ImageDraw, ImageFont, ImageOps
    except ImportError:
        return [], {}
    if not frames:
        return [], {}

    n = len(frames)
    is_portrait = _detect_portrait(frames)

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
        out = outdir / ("sheet_%02d.jpg" % (len(sheets) + 1))
        sheet.save(out, quality=88)
        sheet.close()
        sheets.append(str(out))

    sheet_meta = {
        "orientation": "portrait" if is_portrait else "landscape",
        "cols": cols,
        "rows": rows,
        "cell": list(cell),
    }
    return sheets, sheet_meta


# ---------- Main Pipeline ----------

def process(
    src,
    outroot,
    max_frames=60,
    min_gap=8.0,
    pct=90.0,
    sample_fps=3.0,
    dry=False,
    gap=0.5,
    force=False,
    snap_stable=True,
    name_override=None,
    bili_view=None,
    must_include=None,
):
    tmpdir = None
    bili = None
    name = None
    outroot = Path(outroot)

    try:
        bc.require_ffmpeg(need_ffprobe=True)
        if is_bili(src):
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
                    "sheet_layout": prev_layout, "skipped": True,
                }
            tmpdir = Path(tempfile.mkdtemp(prefix="vsf_"))
            log(f"      下探路流（{bili['low_q']} 整段）...")
            t0 = time.time()
            probe_file = bili_download_probe(bili.get("low_urls") or bili["low_url"], tmpdir / "probe.m4s")
            size_mb = probe_file.stat().st_size / 1024 / 1024
            log(f"      探路流 {size_mb:.1f}MB，用时 {time.time() - t0:.1f}s")

        elif is_url(src):
            tmpdir = Path(tempfile.mkdtemp(prefix="vsf_"))
            url_meta = {} if name_override else ytdlp_meta(src)
            name = name_override or url_folder_name(src, url_meta)
            if not force and bc.frames_done(outroot / name):
                log(f"      [跳过] 已有画面帧: {outroot / name}（--force 重跑）")
                prev_frames, prev_sheets, prev_layout = [], [], {}
                prev_meta = outroot / name / "meta.json"
                if prev_meta.exists():
                    try:
                        j = json.loads(prev_meta.read_text(encoding="utf-8"))
                        prev_frames = bc.normalize_frames(j.get("frames"), representative_only=True)
                        prev_sheets = j.get("contact_sheets") or []
                        prev_layout = j.get("sheet_layout") or {}
                        meta = j.get("probe") or {"duration": url_meta.get("duration") or 0}
                    except Exception:
                        meta = {"duration": url_meta.get("duration") or 0}
                else:
                    meta = {"duration": url_meta.get("duration") or 0}
                return {
                    "meta": meta, "name": name, "points": [],
                    "frames": prev_frames, "contact_sheets": prev_sheets,
                    "sheet_layout": prev_layout, "skipped": True,
                }
            log("[1/4] 下载探路流（最低清晰度）...")
            probe_file = fetch_url(src, tmpdir, "low")
            meta = probe(probe_file)
            if not meta or not meta.get("duration"):
                raise RuntimeError(f"读不出视频元数据: {probe_file}")
        else:
            probe_file = Path(src)
            if not probe_file.exists():
                raise RuntimeError(f"文件不存在: {src}")
            name = name_override or bc.out_name("", probe_file.stem)
            meta = probe(probe_file)
            if not meta or not meta.get("duration"):
                raise RuntimeError(f"读不出视频元数据: {probe_file}")

        if not bili:
            log(f"[2/4] 元数据: {meta.get('width')}x{meta.get('height')} {meta.get('fps')}fps {meta['duration']}s")
        else:
            log(f"[2/4] 元数据: {meta['duration']}s")

        log(f"[3/4] 分块变化扫描（{sample_fps}fps 采样）...")
        t0 = time.time()
        scores, times, areas = scan_scores(probe_file, fps=sample_fps)
        if len(scores) == 0:
            raise RuntimeError("扫描没有拿到任何帧，视频可能损坏")
        log(f"      用时 {time.time() - t0:.1f}s，得分 中位 {np.median(scores):.2f} "
            f"P{pct:.0f} {np.percentile(scores, pct):.2f} 最大 {scores.max():.2f}")

        avg_area = float(areas.mean()) if len(areas) else 0.0
        kind = "实拍/剪辑" if avg_area >= 0.25 else "讲解/录屏"
        cover_ratio = 0.5 if kind == "实拍/剪辑" else 0.4
        dedupe_thr = 1.5
        eff_max = max_frames
        eff_gap = max(1.0, min(min_gap, meta["duration"] / max(1.0, max_frames * 1.2)))
        log(f"      类型：{kind}（整幅变化占比 {avg_area:.0%}）"
            f" → 预算 {eff_max} 帧，覆盖比 {cover_ratio:.0%}，最小间隔 {eff_gap:.1f}s")

        points = pick_points(
            scores, times, pct=pct, max_frames=eff_max,
            min_gap=eff_gap, duration=meta["duration"],
            cover_ratio=cover_ratio, sample_fps=sample_fps,
            snap_stable=snap_stable, must_include=must_include,
        )
        points = [round(float(t), 3) for t in points]
        log("      选出 %d 个时刻: %s%s" % (
            len(points),
            ", ".join(f"{t:.1f}s" for t in points[:12]),
            " ..." if len(points) > 12 else "",
        ))

        real_dur = float(
            (bili.get("duration_stream") or bili.get("duration")) if bili else meta.get("duration") or 0
        )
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
            log(f"[4/4] 按需取帧（对着 {bili['high_q']} 流逐个 seek，不下载整段）...")
            t0 = time.time()
            frames = grab_frames(
                points, outdir / "frames",
                stream_url=bili["high_url"],
                backup_urls=bili.get("high_urls"),
                headers=bc.ff_headers(_cookie()),
                gap=gap,
            )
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

        info = {
            "source": str(src),
            "name": name,
            "probe": meta,
            "bili": {
                k: bili[k]
                for k in ("bvid", "page", "part", "total_pages", "cid", "title", "low_q", "high_q", "codec")
            } if bili else None,
            "video_kind": kind,
            "avg_change_area": round(avg_area, 3),
            "params": {
                "max_frames": eff_max, "min_gap": eff_gap,
                "cover_ratio": cover_ratio, "dedupe_threshold": dedupe_thr,
                "pct": pct, "sample_fps": sample_fps, "snap_stable": snap_stable,
            },
            "points": points,
            "contact_sheets": sheets,
            "sheet_layout": sheet_meta,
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


def grab_at(src, outroot, timestamps, gap=0.5, name_override=None, bili_view=None):
    """按指定时间点直接补抽原尺寸帧（跳过 360p 探路流与全片扫描，不覆盖现有 meta.json/sheets）。"""
    bc.require_ffmpeg(need_ffprobe=True)
    points = sorted(set(round(float(t), 3) for t in (timestamps or [])))
    if not points:
        raise ValueError("未提供有效时间点")
    if any(t < 0 for t in points):
        raise ValueError("时间点不能为负数")

    tmpdir = None
    outroot = Path(outroot)
    try:
        bili = None
        src_path = None
        if is_bili(src):
            log("[1/2] B站：取元数据与流地址（跳过探路流）...")
            bili = bili_prepare(src, view=bili_view)
            name = name_override or bc.out_name(bili["bvid"], bili["title"], page=bili.get("page", 1))
            real_dur = float(bili.get("duration_stream") or bili.get("duration") or 0)
        elif is_url(src):
            tmpdir = Path(tempfile.mkdtemp(prefix="vsf_at_"))
            url_meta = {} if name_override else ytdlp_meta(src)
            name = name_override or url_folder_name(src, url_meta)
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
            limit = real_dur - 0.15
            clamped = sorted(set(round(min(t, limit), 2) for t in points if t <= real_dur))
            if not clamped:
                raise RuntimeError(f"指定时间点均超出视频时长 ({real_dur:.1f}s)")
            points = clamped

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
        else:
            frames = grab_frames(points, outdir / "frames", src_path=src_path)

        log(f"      完成: {len(frames)} 帧 → {outdir / 'frames'}")
        return {
            "name": name,
            "out_dir": str(outdir),
            "points": points,
            "frames": [{"t": t, "file": f} for t, f in frames],
            "duration": real_dur,
        }
    finally:
        if tmpdir and tmpdir.exists():
            shutil.rmtree(tmpdir, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser(description="视频关键帧提取（分块变化检测 + 稳态选点 + 自动横竖屏联系表）")
    ap.add_argument("source", help="视频文件路径或 URL")
    ap.add_argument("-o", "--out", default=str(DEFAULT_OUT), help="输出根目录")
    ap.add_argument("--max-frames", type=int, default=60)
    ap.add_argument("--min-gap", type=float, default=8.0)
    ap.add_argument("--pct", type=float, default=90.0)
    ap.add_argument("--fps", type=float, default=3.0, help="探路采样帧率")
    ap.add_argument("--gap", type=float, default=0.5, help="B站取帧间隔秒数")
    ap.add_argument("--at", default=None, help="按指定时间点补抽原图（逗号分隔，支持秒数或 mm:ss，如 02:40,165.5），跳过全片探路")
    ap.add_argument("--no-snap", action="store_true", help="关闭稳态帧对齐（直接取变化峰值）")
    ap.add_argument("--dry", action="store_true", help="只检测不取帧")
    ap.add_argument("--force", action="store_true", help="已有帧也重跑")
    ap.add_argument("--json", action="store_true", help="以 JSON 格式输出摘要到 stdout（适合 Agent 调用）")
    a = ap.parse_args()

    global _LOG_TO_STDERR
    prev_log_mode = _LOG_TO_STDERR
    _LOG_TO_STDERR = bool(a.json)
    try:
        src = bc.extract_source(a.source)
        if a.at is not None:
            try:
                ts = parse_timestamps(a.at)
            except ValueError as e:
                raise RuntimeError(str(e))
            res = grab_at(src, Path(a.out), ts, gap=a.gap)
            if a.json:
                print(json.dumps({
                    "ok": True,
                    "mode": "at",
                    "name": res["name"],
                    "out_dir": res["out_dir"],
                    "points": res["points"],
                    "frames": res["frames"],
                    "frame_count": len(res["frames"]),
                    "duration": res["duration"],
                }, ensure_ascii=False))
            return 0

        info = process(
            src,
            Path(a.out),
            max_frames=a.max_frames,
            min_gap=a.min_gap,
            pct=a.pct,
            sample_fps=a.fps,
            dry=a.dry,
            gap=a.gap,
            force=a.force,
            snap_stable=not a.no_snap,
        )
        if a.json:
            outdir = Path(a.out) / info["name"]
            rep_frames = bc.normalize_frames(info.get("frames"), representative_only=True)
            payload = {
                "ok": True,
                "name": info["name"],
                "out_dir": str(outdir),
                "meta_json": str(outdir / "meta.json") if not a.dry else None,
                "contact_sheets": info.get("contact_sheets") or [],
                "sheet_layout": info.get("sheet_layout") or {},
                "frame_count": len(rep_frames),
                "points": info.get("points") or [],
                "video_kind": info.get("video_kind"),
                "duration": (info.get("meta") or info.get("probe") or {}).get("duration"),
                "skipped": bool(info.get("skipped")),
            }
            print(json.dumps(payload, ensure_ascii=False))
        return 0
    except (RuntimeError, bc.BiliError, subprocess.TimeoutExpired) as e:
        if a.json:
            print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        else:
            print(f"[失败] {e}", file=sys.stderr)
        return 1
    finally:
        _LOG_TO_STDERR = prev_log_mode


if __name__ == "__main__":
    sys.exit(main())
