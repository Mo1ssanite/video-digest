# -*- coding: utf-8 -*-
"""Visual post-processing: frame deduplication, contact sheets, hard-subtitle strips, and crops."""
import math
from pathlib import Path
import re
import subprocess

import numpy as np

import bili_common as bc


def _default_seg_fields(seg):
    if isinstance(seg, dict):
        return (
            float(seg.get("from") if seg.get("from") is not None else seg.get("start") or 0.0),
            float(seg.get("to") if seg.get("to") is not None else seg.get("end") or 0.0),
            str(seg.get("content") if seg.get("content") is not None else seg.get("text") or "").strip(),
        )
    if isinstance(seg, (list, tuple)) and len(seg) >= 3:
        return float(seg[0] or 0.0), float(seg[1] or 0.0), str(seg[2] or "").strip()
    return 0.0, 0.0, ""


def _frame_signature(path, size=(16, 16)):
    """16x16 grayscale fingerprint (square grid works cleanly for both portrait and landscape)."""
    try:
        from PIL import Image
        with Image.open(path) as im:
            return im.convert("L").resize(size, Image.Resampling.BILINEAR).tobytes()
    except Exception:
        return None


def _sig_diff_metrics(sig_a: bytes, sig_b: bytes):
    """Compute (global_mean_abs_diff, max_4x4_block_mean_diff) on 16x16 grayscale signatures."""
    n = min(len(sig_a), len(sig_b))
    if n <= 0:
        return 0.0, 0.0
    diffs = [abs(a - b) for a, b in zip(sig_a, sig_b)]
    global_diff = sum(diffs) / float(n)
    if len(sig_a) == 256 and len(sig_b) == 256:
        max_blk = 0.0
        for by in range(4):
            y0 = by * 4
            for bx in range(4):
                x0 = bx * 4
                blk_sum = 0
                for dy in range(4):
                    row_off = (y0 + dy) * 16 + x0
                    blk_sum += sum(diffs[row_off:row_off + 4])
                blk_mean = blk_sum / 16.0
                if blk_mean > max_blk:
                    max_blk = blk_mean
        return global_diff, max_blk
    return global_diff, global_diff


def dedupe_frames(
    frames,
    threshold=1.5,
    keep_at_least=4,
    max_keep=None,
    window=6,
    log_fn=None,
    local_block_threshold=12.0,
    protected_times=None,
    protected_tol=1.0,
):
    """
    Mark representative frames using a sliding window of recent kept signatures
    (suppresses A -> B -> A talking-head repetition while protecting local 4x4 slide/UI edits
    and optional pinned/anchor timestamps; never deletes files on disk).
    Returns (kept_frames, skipped_frames).
    """
    if len(frames) < 2:
        return list(frames), []

    prot = []
    for pt in (protected_times or []):
        try:
            prot.append(float(pt))
        except (TypeError, ValueError):
            continue
    tol = max(0.0, float(protected_tol or 0.0))

    def _is_protected(ts_val) -> bool:
        if not prot:
            return False
        tv = float(ts_val)
        return any(abs(tv - p) <= tol for p in prot)

    kept, skipped = [], []
    recent_sigs = []
    win = max(1, int(window or 1))

    for t, path in frames:
        sig = _frame_signature(path)
        is_prot = _is_protected(t)
        dup = False
        if (not is_prot) and sig is not None and recent_sigs:
            dup = any(
                (g_diff < threshold and b_diff < local_block_threshold)
                for g_diff, b_diff in (
                    _sig_diff_metrics(sig, prev_sig)
                    for prev_sig in recent_sigs
                    if len(prev_sig) == len(sig)
                )
            )
        if dup:
            skipped.append((t, path))
        else:
            kept.append((t, path))
            if sig is not None:
                recent_sigs.append(sig)
                if len(recent_sigs) > win:
                    recent_sigs.pop(0)

    if len(kept) < min(keep_at_least, len(frames)):
        if log_fn:
            log_fn("      去重：差点删光（%d → %d），还原" % (len(frames), len(kept)))
        kept, skipped = list(frames), []

    if max_keep and max_keep > 1 and len(kept) > max_keep:
        n = len(kept)
        prot_idx = [i for i, (t_k, _) in enumerate(kept) if _is_protected(t_k)]
        if prot_idx:
            if len(prot_idx) >= max_keep:
                np_len = len(prot_idx)
                pick_pos = sorted(set(round(i * (np_len - 1) / (max_keep - 1)) for i in range(max_keep)))
                idx_set = {prot_idx[p] for p in pick_pos}
            else:
                idx_set = set(prot_idx)
                rest = [i for i in range(n) if i not in idx_set]
                need = max_keep - len(idx_set)
                nr = len(rest)
                if nr <= need:
                    idx_set.update(rest)
                elif need == 1:
                    idx_set.add(rest[nr // 2])
                else:
                    pick_r = sorted(set(round(i * (nr - 1) / (need - 1)) for i in range(need)))
                    idx_set.update(rest[p] for p in pick_r)
        else:
            idx_set = set(round(i * (n - 1) / (max_keep - 1)) for i in range(max_keep))
        for i, item in enumerate(kept):
            if i not in idx_set:
                skipped.append(item)
        kept = [kept[i] for i in sorted(idx_set)]

    if skipped and log_fn:
        log_fn("      代表帧：%d → %d（其余 %d 张保留在磁盘，未删）"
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


def _fallback_probe_video(video_path):
    try:
        import json
        r = subprocess.run([
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height:format=duration",
            "-of", "json", str(video_path),
        ], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        d = json.loads(r.stdout or "{}")
        st = (d.get("streams") or [{}])[0]
        return {
            "width": st.get("width"),
            "height": st.get("height"),
            "duration": float((d.get("format") or {}).get("duration") or 0),
        }
    except Exception:
        return None


def detect_bottom_hard_subs(video_path, duration: float = 0.0, num_samples: int = 12, probe_fn=None) -> dict:
    """Sample a few low-res frames from local video to detect bottom burned-in subtitles."""
    try:
        pfn = probe_fn or _fallback_probe_video
        meta = pfn(video_path) or {}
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


def select_subtitle_strip_times(duration: float, segments=None, max_strips: int = 48, seg_fields_fn=None):
    """Select representative timestamps for bottom subtitle strips, capped at max_strips."""
    sfn = seg_fields_fn or _default_seg_fields
    max_n = max(1, int(max_strips))
    dur = float(duration or 0.0)
    pts = []
    if segments:
        for seg in segments:
            f, to, txt = sfn(seg)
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
    prefix: str = "sub_strip",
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

        out_p = out_dir / f"{prefix}_{len(sheets) + 1:02d}.jpg"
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
    probe_fn=None,
    seg_fields_fn=None,
):
    """Extract bottom subtitle strips from local low-res video in a single sequential pass."""
    from PIL import Image

    cap = max(1, int(rows_per_sheet)) * max(1, int(max_sheets))
    targets = select_subtitle_strip_times(
        duration, segments=segments, max_strips=cap, seg_fields_fn=seg_fields_fn
    )
    if not targets:
        return [], {"sheets": 0, "strips": 0, "rows_per_sheet": rows_per_sheet, "max_sheets": max_sheets}

    pfn = probe_fn or _fallback_probe_video
    meta = pfn(video_path) or {}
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
