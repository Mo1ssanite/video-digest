# -*- coding: utf-8 -*-
r"""
Single-video full digest: metadata + platform subtitles + keyframes -> index.md

Usage:
    python video_digest.py "https://www.bilibili.com/video/BVxxxx"
    python video_digest.py "https://www.bilibili.com/video/BVxxxx?p=2" --json
    python video_digest.py "https://www.youtube.com/watch?v=xxxx" --json
    python video_digest.py "/path/to/video.mp4" --json
    python video_digest.py <src> --no-frames          # Subtitles & metadata only
    python video_digest.py <src> --whisper            # Optional local transcription if no subtitles
"""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import platform
import re
import shutil
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import zlib
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bili_common as bc
import douyin_common as dc
import video_scene_frames as vsf

OUT_ROOT = bc.default_out_root()
_LOG_TO_STDERR = False


def log(msg):
    bc.safe_print(msg, stream=sys.stderr if _LOG_TO_STDERR else sys.stdout)


def gather_bili(
    src,
    cookie,
    enable_whisper=False,
    whisper_model="base",
    whisper_lang=None,
    include_summary=True,
    include_comments=True,
    include_danmaku=True,
):
    """Fetch Bilibili metadata, chapters, subtitles, optional official AI summary, top comments & danmaku peaks."""
    bvid, page, focus_time = bc.parse_bili_ref_full(src)
    if not bvid:
        raise bc.BiliError("从链接里认不出 BV 号: %s" % src)
    view = bc.get_view_or_raise(bvid, cookie)
    page_info = bc.pick_page_info(view, page=page)
    cid = page_info.get("cid")
    aid = view.get("aid")
    duration = float(page_info.get("duration") or view.get("duration") or 0)
    title = (view.get("title") or "").strip()
    part = page_info.get("part") or ""
    actual_page = page_info.get("page") or 1
    total_pages = page_info.get("total_pages") or 1
    pages = bc.extract_pages_list(view)
    collection = bc.extract_bili_season_from_view(view)
    owner = view.get("owner") or {}
    author = owner.get("name") or ""
    up_mid = owner.get("mid")
    desc = (view.get("desc") or "").strip()

    player_cache = {}
    bili_warnings = []
    try:
        text, src_label, lan, segs = bc.get_subtitles_full(
            bvid,
            cid,
            aid,
            cookie,
            warn_fn=log,
            duration=duration,
            player_v2_out=player_cache,
            warnings_out=bili_warnings,
        )
    except TypeError:
        text, src_label, lan, segs = bc.get_subtitles_full(
            bvid, cid, aid, cookie, warn_fn=log, duration=duration
        )
    if not text and cid and enable_whisper:
        log("[字幕] 平台无可用字幕，尝试 faster-whisper 转录...")
        got, w_segs, w_lan, err = bc.whisper_transcribe(
            bvid,
            cid,
            duration=duration,
            cookie=cookie,
            model_size=whisper_model,
            language=whisper_lang,
            log_fn=log,
        )
        if got:
            text, src_label, lan, segs = got, "Whisper", w_lan, w_segs
        else:
            log("[字幕] Whisper 未成功: %s" % err)

    if include_summary:
        if "wbi_data" in player_cache:
            chapters = bc.parse_chapters_from_player_data(player_cache["wbi_data"])
        else:
            chapters = bc.get_chapters(bvid, cid, cookie)
    else:
        chapters = []
    if not chapters and desc:
        chapters = bc.extract_text_timeline(desc, duration=duration, source="description")
    official_summary = bc.get_official_summary(bvid, cid, up_mid, cookie) if include_summary else None
    comment_timeline = []
    comments = []
    if include_comments:
        try:
            comments = bc.get_top_comments(aid, cookie, limit=5, keep_raw=True)
        except TypeError:
            comments = bc.get_top_comments(aid, cookie, limit=5)
        comment_timeline = bc.extract_comment_timeline(comments, duration=duration)
        for cm in comments:
            if isinstance(cm, dict):
                cm.pop("_raw_text", None)

    danmaku_peaks = []
    if include_danmaku and cid and (not text or duration >= 180.0):
        dm_items = bc.fetch_danmaku(cid, cookie=cookie)
        if dm_items:
            dm_cap = 3 if text else 5
            danmaku_peaks = bc.detect_danmaku_peaks(dm_items, duration=duration, max_peaks=dm_cap)

    url = "https://www.bilibili.com/video/%s" % bvid
    if actual_page > 1:
        url = "%s?p=%d" % (url, actual_page)
    valid_focus = (
        round(float(focus_time), 2)
        if (focus_time is not None and 0.0 < float(focus_time) and (duration <= 0.0 or float(focus_time) <= duration))
        else None
    )

    info = {
        "kind": "bilibili",
        "bvid": bvid,
        "page": actual_page,
        "part": part,
        "total_pages": total_pages,
        "pages": pages,
        "collection": collection,
        "cid": cid,
        "title": title,
        "author": author,
        "duration": duration,
        "focus_time": valid_focus,
        "desc": desc,
        "transcript": text,
        "segments": segs,
        "sub_src": src_label,
        "lan": lan,
        "url": url,
        "chapters": chapters,
        "comment_timeline": comment_timeline,
        "danmaku_peaks": danmaku_peaks,
        "official_summary": official_summary,
        "comments": comments,
        "warnings": bc.normalize_warnings(bili_warnings),
    }
    return info, view


def _decode_http_bytes(data: bytes, content_encoding: str = "") -> str:
    ce = str(content_encoding or "").lower()
    if ce == "gzip" or data[:2] == b"\x1f\x8b":
        try:
            data = zlib.decompress(data, 16 + zlib.MAX_WBITS)
        except Exception:
            pass
    elif ce == "deflate":
        for wb in (-zlib.MAX_WBITS, zlib.MAX_WBITS):
            try:
                data = zlib.decompress(data, wb)
                break
            except Exception:
                continue
    return data.decode("utf-8", errors="replace")


def fetch_ytdlp_subtitles(url, workdir, timeout=60, url_meta=None):
    """Fetch platform/auto subtitles via yt-dlp: strictly prefer manual subs over auto-captions and keep orig lang."""
    if isinstance(url_meta, dict) and hasattr(vsf, "ytdlp_pick_subtitle_track"):
        track = vsf.ytdlp_pick_subtitle_track(url_meta)
        if isinstance(track, dict) and track.get("url"):
            try:
                hdrs = dict(track.get("headers") or {})
                hdrs.setdefault("User-Agent", bc.UA)
                req = urllib.request.Request(track["url"], headers=hdrs)
                px = vsf.ys.get_runtime_options().get("proxy", "") if hasattr(vsf, "ys") else ""
                with (vsf.ys.urlopen_with_proxy(req, timeout=15) if px else urllib.request.urlopen(req, timeout=15)) as resp:
                    raw = _decode_http_bytes(resp.read(), resp.headers.get("Content-Encoding") or "")
                segs = bc.parse_subtitle_text(raw, "." + str(track.get("ext") or "vtt"))
                if segs:
                    label = "AI字幕" if track.get("is_auto") else "平台字幕"
                    return bc.join_subtitle_text(segs), label, str(track.get("lan") or ""), segs
            except Exception:
                pass

    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    tmpl = str(workdir / "sub.%(ext)s")

    def _run_yt_sub(is_auto: bool, langs: str):
        for old_f in workdir.glob("sub.*"):
            try:
                old_f.unlink()
            except OSError:
                pass
        extra_yt = vsf.ys.ytdlp_extra_args() if hasattr(vsf, "ys") else []
        cmd = [
            "yt-dlp",
            "--skip-download",
            "--write-auto-subs" if is_auto else "--write-subs",
            "--sub-langs", langs,
            "--sub-format", "vtt/srt/ass/best",
            "--no-playlist",
            "--no-warnings",
            *extra_yt,
            "-o", tmpl,
            str(url),
        ]
        try:
            r = vsf.run(cmd, timeout=timeout)
        except Exception:
            return None
        if r.returncode != 0 and not list(workdir.glob("sub.*")):
            diag = vsf.ys.classify_ytdlp_error(getattr(r, "stderr", "")) if hasattr(vsf, "ys") else ""
            if diag:
                vsf.ys._LAST_YTDLP_ERROR = diag
            return None
        sub_files = [
            p for p in workdir.glob("sub.*")
            if p.suffix.lower() in (".vtt", ".srt", ".ass", ".ssa") and p.stat().st_size > 0
        ]
        if not sub_files:
            return None

        def _sub_rank(p: Path):
            name = p.name.lower()
            is_zh = any(k in name for k in (".zh-hans.", ".zh-cn.", ".zh."))
            is_en = ".en." in name or ".en-" in name
            ext_pri = 0 if p.suffix.lower() == ".vtt" else (1 if p.suffix.lower() == ".srt" else 2)
            return (0 if is_zh else (1 if is_en else 2), ext_pri, p.name)

        chosen = sorted(sub_files, key=_sub_rank)[0]
        try:
            raw = chosen.read_text(encoding="utf-8", errors="replace")
        except Exception:
            return None
        segs = bc.parse_subtitle_text(raw, chosen.suffix.lower())
        if not segs:
            return None
        parts = chosen.stem.split(".")
        lan = parts[-1] if len(parts) >= 2 else ""
        label = "AI字幕" if is_auto else "平台字幕"
        return bc.join_subtitle_text(segs), label, lan, segs

    man_res = _run_yt_sub(False, "zh-Hans,zh-CN,zh,en.*,en,ja,ko,de,fr,es")
    if man_res:
        return man_res
    orig_l = str((url_meta or {}).get("language") or "").strip() if isinstance(url_meta, dict) else ""
    auto_langs = f"{orig_l}-orig,{orig_l},zh-Hans,zh-CN,zh,en-orig,en.*,en,ja,ko" if orig_l else "zh-Hans,zh-CN,zh,en-orig,en.*,en,ja,ko"
    auto_res = _run_yt_sub(True, auto_langs)
    if auto_res:
        return auto_res
    return "", "无字幕", "", []


_TEXT_SUB_CODECS = {"subrip", "srt", "ass", "ssa", "webvtt", "mov_text", "text", "utf8"}


def _lang_priority(lan: str) -> int:
    s = str(lan or "").strip().lower()
    if s.startswith(("zh", "chs", "cht", "chi", "zho", "sc", "tc")):
        return 0
    if s.startswith(("en", "eng")):
        return 1
    if not s:
        return 2
    return 3


def load_local_subtitles(media_path, log_fn=None):
    """Discover sidecar (.srt/.vtt/.ass/.ssa) or embedded text subtitle streams locally."""
    lp = Path(str(media_path))
    if not lp.is_file():
        return "", "", "", []

    # 1. Sidecar subtitle files matching <stem>.*.(srt|vtt|ass|ssa)
    parent = lp.parent
    stem_low = lp.stem.lower()
    sidecars = []
    try:
        for cand in parent.iterdir():
            if not cand.is_file() or cand.stat().st_size <= 0:
                continue
            suf = cand.suffix.lower()
            if suf not in (".srt", ".vtt", ".ass", ".ssa"):
                continue
            c_stem = cand.stem.lower()
            if c_stem == stem_low:
                lan = ""
            elif c_stem.startswith(stem_low + "."):
                lan = cand.stem[len(lp.stem) + 1:].strip()
            else:
                continue
            ext_pri = 0 if suf in (".vtt", ".srt") else 1
            sidecars.append((_lang_priority(lan), ext_pri, cand.name, cand, lan, suf))
    except Exception:
        sidecars = []

    for _lp, _ep, _nm, cand, lan, suf in sorted(sidecars):
        try:
            raw = cand.read_text(encoding="utf-8", errors="replace")
            segs = bc.parse_subtitle_text(raw, suf)
            if segs:
                if log_fn:
                    log_fn(f"[字幕] 读取本地外挂字幕: {cand.name}")
                return bc.join_subtitle_text(segs), "本地外挂字幕", lan, segs
        except Exception:
            continue

    # 2. Embedded text soft-subtitle stream via ffprobe + ffmpeg
    if lp.suffix.lower() in vsf.ys.DIRECT_AUDIO_EXTS:
        return "", "", "", []
    try:
        r = vsf.run([
            "ffprobe", "-v", "error", "-select_streams", "s",
            "-show_entries", "stream=index,codec_name:stream_tags=language,title",
            "-of", "json", str(lp),
        ], timeout=20)
        if r.returncode != 0 or not (r.stdout or "").strip():
            return "", "", "", []
        d = json.loads(r.stdout)
        streams = []
        for st in (d.get("streams") or []):
            if not isinstance(st, dict):
                continue
            cname = str(st.get("codec_name") or "").strip().lower()
            if cname not in _TEXT_SUB_CODECS:
                continue
            idx = st.get("index")
            if idx is None:
                continue
            tags = st.get("tags") if isinstance(st.get("tags"), dict) else {}
            lan = str(tags.get("language") or "").strip()
            streams.append((_lang_priority(lan), int(idx), lan))
        for _lp, st_idx, lan in sorted(streams):
            r_ext = vsf.run([
                "ffmpeg", "-v", "error", "-i", str(lp),
                "-map", f"0:{st_idx}", "-f", "webvtt", "pipe:1",
            ], timeout=30)
            if r_ext.returncode == 0 and (r_ext.stdout or "").strip():
                segs = bc.parse_vtt_srt(r_ext.stdout)
                if segs:
                    if log_fn:
                        log_fn(f"[字幕] 提取本地内封软字幕流 #{st_idx}（{lan or 'und'}）")
                    return bc.join_subtitle_text(segs), "本地内封字幕", lan, segs
    except Exception:
        pass
    return "", "", "", []


def gather_local(path, enable_whisper=False, whisper_model="base", whisper_lang=None):
    local_p = Path(str(path)).expanduser()
    if not local_p.exists():
        raise FileNotFoundError(f"本地视频文件不存在: {path}")
    if local_p.is_dir():
        raise IsADirectoryError(
            f"输入是目录而非视频文件: {path}（若需对已归档目录精查，请使用 --find / --range / --at）"
        )
    meta = vsf.probe(path) or {}
    duration = meta.get("duration") or 0
    is_audio = bool(
        meta.get("media_kind") == "audio"
        or (meta.get("has_video") is False and duration > 0)
        or (not meta and Path(str(path)).suffix.lower() in vsf.ys.DIRECT_AUDIO_EXTS)
    )
    default_sub = "无字幕（本地音频）" if is_audio else "无字幕（本地文件）"
    text, src_label, lan, segs = load_local_subtitles(path, log_fn=log)
    if not text:
        text, src_label, lan, segs = "", default_sub, "", []
    if not text and enable_whisper:
        got, w_segs, w_lan, err = bc.whisper_transcribe_file(
            path,
            duration=duration,
            model_size=whisper_model,
            language=whisper_lang,
            log_fn=log,
        )
        if got:
            text, src_label, lan, segs = got, "Whisper", w_lan, w_segs
        else:
            log("[字幕] Whisper 未成功: %s" % err)
    return {
        "kind": "local",
        "media_kind": "audio" if is_audio else "video",
        "bvid": "",
        "page": 1,
        "part": "",
        "total_pages": 1,
        "cid": None,
        "title": Path(path).stem,
        "author": "",
        "duration": duration,
        "desc": "",
        "transcript": text,
        "segments": segs,
        "sub_src": src_label,
        "lan": lan,
        "url": str(path),
    }


def gather_douyin(
    src,
    enable_whisper=False,
    whisper_model="base",
    whisper_lang=None,
):
    """Fetch Douyin metadata (video or image post) without cookies; optionally transcribe probe stream."""
    aweme_id, raw_item = dc.fetch_douyin_item(src)
    parsed = dc.parse_douyin_item(aweme_id, raw_item)
    is_images = parsed.get("media_kind") == "images"

    text, src_label, lan, segs = "", ("图文作品（无音轨）" if is_images else "无字幕"), "", []
    if (not is_images) and enable_whisper:
        log("[字幕] 抖音无平台字幕，尝试拉取低清流供 faster-whisper 转录...")
        tmp_w = None
        try:
            streams = dc.probe_douyin_streams(parsed)
            tmp_w = Path(tempfile.mkdtemp(prefix="vd_dy_w_"))
            probe_mp4 = vsf.douyin_download_probe(streams.get("low_urls") or streams["low_url"], tmp_w / "probe.mp4")
            got, w_segs, w_lan, err = bc.whisper_transcribe_file(
                str(probe_mp4),
                duration=parsed.get("duration") or 0,
                model_size=whisper_model,
                language=whisper_lang,
                log_fn=log,
            )
            if got:
                text, src_label, lan, segs = got, "Whisper", w_lan, w_segs
            else:
                log("[字幕] Whisper 未成功: %s" % err)
        except Exception as e:
            log("[字幕] Whisper 转录准备失败: %s" % str(e)[:120])
        finally:
            if tmp_w and tmp_w.exists():
                shutil.rmtree(tmp_w, ignore_errors=True)

    dy_dur = float(parsed.get("duration") or 0.0)
    dy_desc = parsed.get("desc") or ""
    dy_chapters = list(parsed.get("chapters") or [])
    if not dy_chapters and dy_desc:
        dy_chapters = bc.extract_text_timeline(dy_desc, duration=dy_dur, source="description")

    info = {
        "kind": "douyin_images" if is_images else "douyin",
        "media_kind": parsed.get("media_kind") or "video",
        "aweme_id": parsed["aweme_id"],
        "bvid": "",
        "page": 1,
        "part": "",
        "total_pages": 1,
        "cid": None,
        "title": parsed["title"],
        "author": parsed.get("author") or "",
        "duration": dy_dur,
        "desc": dy_desc,
        "stats": parsed.get("stats") or {},
        "chapters": dy_chapters,
        "transcript": text,
        "segments": segs,
        "sub_src": src_label,
        "lan": lan,
        "url": parsed["url"],
    }
    return info, (aweme_id, raw_item)


def _sheet_header_desc(sheet_meta: dict, label_mode: str = "time") -> str:
    unit = "每格标序号" if label_mode == "index" else "每格标时间"
    if not sheet_meta:
        return "联系表（%s，先看这个定位再挑原图）：" % unit
    cols = sheet_meta.get("cols") or "?"
    rows = sheet_meta.get("rows") or "?"
    orient = "竖屏" if sheet_meta.get("orientation") == "portrait" else "横屏"
    return "联系表（%s×%s %s，%s，先看这个定位再挑原图）：" % (cols, rows, orient, unit)


def _render_nav_table(sections: list, header_lines_above: int, subtitle_preface_lines: int, blocks: list) -> list:
    """Build long-video navigation markdown table and backfill exact 1-based line numbers."""
    n_secs = len(sections)
    # Fixed height of nav section: heading + blank + table header + sep + n_secs rows + blank + tip + blank
    nav_line_count = 7 + n_secs
    subtitle_start_line = header_lines_above + nav_line_count + subtitle_preface_lines + 1

    # Compute exact 1-based line number range for each transcript block (blocks joined by '\n\n')
    block_ranges = []
    cur_line = subtitle_start_line
    for idx, blk in enumerate(blocks):
        txt = str(blk.get("text") or "")
        span_lines = max(1, txt.count("\n") + 1)
        b_start = cur_line
        b_end = cur_line + span_lines - 1
        block_ranges.append((b_start, b_end))
        cur_line = b_end + (2 if idx < len(blocks) - 1 else 1)

    nav_lines = [
        "## 分段导航（长视频导读）",
        "",
        "| 时间段 | 章节 / 首句导引 | 字幕行号 | 字数 | 画面帧 / 联系表 |",
        "| :--- | :--- | :--- | ---: | :--- |",
    ]
    for sec in sections:
        ts_range = f"`{bc.format_ts_label(sec['start'])}–{bc.format_ts_label(sec['end'])}`"
        label_clean = str(sec.get("label") or "").replace("|", "\\|")
        bi0 = sec.get("block_start_idx")
        bi1 = sec.get("block_end_idx")
        if bi0 is not None and bi1 is not None and 0 <= bi0 <= bi1 < len(block_ranges):
            l0 = block_ranges[bi0][0]
            l1 = block_ranges[bi1][1]
            sec["line_start"] = l0
            sec["line_end"] = l1
            line_cell = f"`L{l0}–L{l1}`"
        else:
            line_cell = "—"
        sheets_str = "、".join(f"`{s}`" for s in (sec.get("sheets") or []))
        frame_cell = f"{int(sec.get('frame_count') or 0)} 帧"
        if sheets_str:
            frame_cell += f"（{sheets_str}）"
        if sec.get("sparse"):
            frame_cell += " · 可 `--range` 下钻"
        nav_lines.append(f"| {ts_range} | {label_clean} | {line_cell} | {int(sec.get('chars') or 0)} | {frame_cell} |")

    nav_lines += [
        "",
        '> 提示：长视频建议按上表行号分段读字幕并对照对应联系表；若某段信息密集或标注“可 `--range` 下钻”，可执行 `python scripts/video_scene_frames.py "<档案目录>" --range <起始>-<结束> --json` 零整片重下局部加密抽帧。',
        "",
    ]
    return nav_lines


def render_md(info, frames, points):
    norm_frames = bc.normalize_frames(frames, representative_only=True)
    dur = int(info.get("duration") or 0)
    is_images = info.get("media_kind") == "images" or info.get("kind") == "douyin_images"
    is_audio = info.get("media_kind") == "audio"
    heading = info.get("title") or "未命名视频"
    if info.get("total_pages", 1) > 1 and info.get("part"):
        heading = "%s (P%d: %s)" % (heading, info.get("page", 1), info["part"])

    lines = ["# %s" % heading, ""]
    lines.append("- 来源：%s" % info["url"])
    if info.get("author"):
        author_label = "UP" if info.get("kind", "bilibili") == "bilibili" else "作者"
        lines.append("- %s：%s" % (author_label, info["author"]))
    if is_images:
        lines.append("- 类型：图文（%d 张）" % len(norm_frames))
    elif is_audio:
        lines.append("- 类型：纯音频")
        lines.append("- 时长：%d分%d秒" % (dur // 60, dur % 60))
    else:
        lines.append("- 时长：%d分%d秒" % (dur // 60, dur % 60))
    focus_t = info.get("focus_time")
    page = info.get("page") or 1
    if focus_t is not None and float(focus_t) > 0:
        f_lbl = bc.format_ts_label(float(focus_t))
        f_jump = bc.bili_jump(info.get("url", ""), float(focus_t), page=page)
        f_ref = "[%s](%s)" % (f_lbl, f_jump) if f_jump else "`%s`" % f_lbl
        lines.append("- 链接焦点时间：%s（%.1fs，已确保该时刻附近入帧）" % (f_ref, float(focus_t)))
    col = info.get("collection")
    if isinstance(col, dict) and col.get("title"):
        lines.append("- 所属合集：《%s》（共 %d 集，可用 `--list-pages` 查看）" % (col["title"], int(col.get("total") or len(col.get("episodes") or []))))
    stats = info.get("stats") or {}
    if any(int(stats.get(k) or 0) > 0 for k in ("likes", "comments", "collects")):
        lines.append(
            "- 互动：👍 %d | 💬 %d | ⭐ %d"
            % (int(stats.get("likes") or 0), int(stats.get("comments") or 0), int(stats.get("collects") or 0))
        )
    lines.append("- 字幕来源：%s%s" % (
        info["sub_src"],
        ("（%s）" % info["lan"]) if info.get("lan") else "",
    ))
    if not is_audio:
        lines.append("- 画面帧：%d 张" % len(norm_frames))
    lines.append("- 处理时间：%s" % datetime.now().strftime("%Y-%m-%d %H:%M"))
    lines.append("")

    official_summary = info.get("official_summary")
    ai_note = info.get("ai_summary") or (
        "包含 B 站平台自动生成的官方 AI 总结（已单独标注）" if official_summary else ""
    )
    lines.append(bc.material_notice(ai_note, source_kind=info.get("kind", "bilibili")))
    if info.get("desc"):
        lines += ["## 简介", "", info["desc"][:1500], ""]

    pages = info.get("pages") or []
    cur_page = int(info.get("page") or 1)
    if len(pages) > 1:
        lines += [f"## 分 P 目录（共 {len(pages)} 集，当前 P{cur_page}）", ""]
        if len(pages) > 30:
            keep_idx = set(range(0, min(20, len(pages))))
            for idx in range(max(0, cur_page - 3), min(len(pages), cur_page + 2)):
                keep_idx.add(idx)
            keep_idx.add(len(pages) - 1)
            ordered_idx = sorted(keep_idx)
        else:
            ordered_idx = list(range(len(pages)))
        prev_idx = -1
        for idx in ordered_idx:
            if prev_idx >= 0 and idx > prev_idx + 1:
                omitted = idx - prev_idx - 1
                lines.append(f"- ...（中间省略 {omitted} 集，完整列表可用 `--list-pages --json` 查看）")
            p_item = pages[idx]
            p_num = int(p_item.get("page") or (idx + 1))
            p_title = str(p_item.get("part") or f"P{p_num}")
            p_dur = bc.format_ts_label(float(p_item.get("duration") or 0))
            if p_num == cur_page:
                lines.append(f"- **P{p_num}（当前）** {p_title}（`{p_dur}`）")
            else:
                lines.append(f"- P{p_num} {p_title}（`{p_dur}`）")
            prev_idx = idx
        lines += [
            "",
            "> 提示：查看其他分集请在链接后加 `?p=<集数>` 重新运行，或用 `--list-pages --json` 获取完整分 P 列表。",
            "",
        ]

    chapters = info.get("chapters") or []
    comment_timeline = info.get("comment_timeline") or []
    page = info.get("page") or 1
    if chapters:
        ch_src = chapters[0].get("source") if isinstance(chapters[0], dict) else ""
        ch_heading = "## 视频章节（提取自简介）" if ch_src == "description" else "## 视频章节"
        lines += [ch_heading, ""]
        for ch in chapters:
            t_ch = float(ch.get("from") or 0)
            ts_str = bc.format_ts_label(t_ch)
            jump = bc.bili_jump(info.get("url", ""), t_ch, page=page)
            link = "[%s](%s)" % (ts_str, jump) if jump else "`%s`" % ts_str
            lines.append("- %s %s" % (link, ch.get("title") or "章节"))
        lines.append("")
    elif comment_timeline:
        ct_author = str(comment_timeline[0].get("author") or "评论区用户").strip()
        ct_likes = int(comment_timeline[0].get("likes") or 0)
        lines += [f"## 评论区时间轴（课代表 **{ct_author}** 👍 {ct_likes}，仅供参考）", ""]
        for ch in comment_timeline:
            t_ch = float(ch.get("from") or 0)
            ts_str = bc.format_ts_label(t_ch)
            jump = bc.bili_jump(info.get("url", ""), t_ch, page=page)
            link = "[%s](%s)" % (ts_str, jump) if jump else "`%s`" % ts_str
            lines.append("- %s %s" % (link, ch.get("title") or "节点"))
        lines.append("")

    danmaku_peaks = info.get("danmaku_peaks") or []
    if danmaku_peaks:
        lines += ["## 弹幕高能时段（辅助参考）", ""]
        for pk in danmaku_peaks:
            s_lbl = bc.format_ts_label(float(pk.get("start") or 0))
            e_lbl = bc.format_ts_label(float(pk.get("end") or 0))
            jump = bc.bili_jump(info.get("url", ""), float(pk.get("t") or 0), page=page)
            rng_txt = "[%s–%s](%s)" % (s_lbl, e_lbl, jump) if jump else "`%s–%s`" % (s_lbl, e_lbl)
            samples = " / ".join(str(x) for x in (pk.get("samples") or []) if x)
            sample_part = f"：「{samples}」" if samples else ""
            lines.append(
                "- %s 弹幕 %d 条（基准 %.1f×）%s"
                % (rng_txt, int(pk.get("count") or 0), float(pk.get("ratio") or 1.0), sample_part)
            )
        lines.append("")

    if official_summary:
        lines += ["## B站官方 AI 总结（平台生成，仅供参考）", ""]
        if official_summary.get("summary"):
            lines.append(official_summary["summary"])
            lines.append("")
        for sec in (official_summary.get("outline") or []):
            t_sec = float(sec.get("timestamp") or 0)
            ts_sec = bc.format_ts_label(t_sec)
            sec_jump = bc.bili_jump(info.get("url", ""), t_sec, page=page)
            sec_ref = "[%s](%s)" % (ts_sec, sec_jump) if sec_jump else "`%s`" % ts_sec
            lines.append("- **%s** (%s)" % (sec.get("title") or "要点", sec_ref))
            for pt in (sec.get("points") or []):
                t_pt = float(pt.get("timestamp") or 0)
                ts_pt = bc.format_ts_label(t_pt)
                pt_jump = bc.bili_jump(info.get("url", ""), t_pt, page=page)
                pt_ref = "[%s](%s)" % (ts_pt, pt_jump) if pt_jump else "`%s`" % ts_pt
                lines.append("  - %s %s" % (pt_ref, pt.get("content") or ""))
        if official_summary.get("outline"):
            lines.append("")

    comments = info.get("comments") or []
    if comments:
        lines += ["## 评论区精选（置顶 / 高赞）", ""]
        for cm in comments:
            tag = "[置顶] " if cm.get("pinned") else ""
            author = cm.get("author") or "用户"
            likes = int(cm.get("likes") or 0)
            lines.append("- %s**%s**（👍 %d）：%s" % (tag, author, likes, cm.get("text") or ""))
        lines.append("")

    segs = info.get("segments") or []
    blocks = bc.format_transcript_blocks(segs)
    transcript_str = info.get("transcript") or ""
    sub_header = [
        "## 字幕全文（%d 字）" % len(transcript_str),
        "",
    ]
    if info.get("sub_src") == "AI字幕" and transcript_str.strip():
        sub_header += [
            '> 提示：本段为平台 AI 自动转写字幕，专有名词、英文、数字与公式易误识；发现可疑词可用 `python scripts/video_scene_frames.py "<档案目录>" --find "<词1,词2>" --crop bottom --json` 定点取高清帧与底部字幕放大图核对。',
            "",
        ]
    elif not transcript_str.strip():
        for w in bc.normalize_warnings(info.get("warnings")):
            if w["code"] in ("bili_subtitle_mismatch", "bili_subtitle_anomaly", "bili_risk_controlled"):
                sub_header += [f"> ⚠ 提示：{w['message']}", ""]

    header_lines_above = sum(s.count("\n") + 1 for s in lines)
    is_long = (not is_images) and (not is_audio) and bc.should_render_long_nav(
        info.get("duration") or 0,
        len(transcript_str),
    )
    sections = []
    if is_long:
        sheet_meta = info.get("sheet_layout") or {}
        sections = bc.build_long_video_sections(
            info.get("duration") or 0,
            blocks,
            chapters=chapters or comment_timeline,
            frames=norm_frames,
            sheet_pages=sheet_meta.get("pages") or [],
        )
        if sections:
            lines += _render_nav_table(sections, header_lines_above, len(sub_header), blocks)
    info["sections"] = sections

    lines += sub_header
    fallback_empty = "（纯音频无内置字幕；如需逐字转写可追加 --whisper）" if is_audio else "（无可用字幕）"
    lines += [
        ("\n\n".join(b["text"] for b in blocks)
         or transcript_str or fallback_empty),
        "",
    ]

    if norm_frames:
        segs = info.get("segments") or []
        sheets = info.get("contact_sheets") or []
        sheet_meta = info.get("sheet_layout") or {}
        lines += ["## 画面帧（%d 张）" % len(norm_frames), ""]
        if sheets:
            lines += [_sheet_header_desc(sheet_meta, label_mode="index" if is_images else "time")]
            for s in sheets:
                lines.append("- `%s`" % s)
            lines.append("")
        sub_strips = info.get("subtitle_strips") or []
        if sub_strips:
            lines += [
                "### 底部硬字幕校对条带（%d 张）" % len(sub_strips),
                "",
                "> 说明：检测到画面底部存在明显变化的文字条带，已直接从本地 360p 探路流零额外流量截取拼接（最多 3 张），用于与上方 AI 字幕交叉校对；若原片底部实为非字幕装饰条可忽略，或下次加 `--no-subtitle-strip` 关闭。",
                "",
            ]
            for st_p in sub_strips:
                lines.append("- `%s`" % st_p)
            lines.append("")
        page = info.get("page") or 1
        for idx_f, item in enumerate(norm_frames, 1):
            t, f = item["t"], item["file"]
            if is_images:
                row = "- `#%02d` %s" % (idx_f, os.path.basename(f))
            else:
                row = "- `%6.1fs` %s" % (t, os.path.basename(f))
            cue = bc.line_at(segs, t)
            if cue:
                row += "  「%s」" % cue
            jump = bc.bili_jump(info.get("url", ""), t, page=page)
            if jump:
                row += "  [%02d:%02d](%s)" % (int(t) // 60, int(t) % 60, jump)
            lines.append(row)
        lines.append("")
    return "\n".join(lines)


def _compact_sections(sections: list) -> list:
    """Return compact navigation section pointers for long-video --json output."""
    out = []
    for sec in (sections or []):
        if not isinstance(sec, dict):
            continue
        l0, l1 = sec.get("line_start"), sec.get("line_end")
        out.append({
            "start": sec.get("start"),
            "end": sec.get("end"),
            "label": sec.get("label") or "",
            "lines": f"L{l0}-L{l1}" if (l0 and l1) else "",
            "frame_count": int(sec.get("frame_count") or 0),
            "sheets": list(sec.get("sheets") or []),
        })
    return out


def _prepare_frame_hints(info: dict, subtitle_strip: str = "auto", no_subtitle_strip: bool = False):
    chapters_raw = info.get("chapters") or []
    comment_tl = info.get("comment_timeline") or []
    dm_peaks = info.get("danmaku_peaks") or []
    must_anchors = [c["from"] for c in chapters_raw if isinstance(c, dict) and c.get("from") is not None]
    extra_cues = [float(p["t"]) for p in dm_peaks if isinstance(p, dict) and p.get("t") is not None]
    if not chapters_raw and comment_tl:
        extra_cues.extend(float(c["from"]) for c in comment_tl if isinstance(c, dict) and c.get("from") is not None)
        if len(comment_tl) <= 10:
            must_anchors.extend(c["from"] for c in comment_tl if isinstance(c, dict) and c.get("from") is not None)
        else:
            step = (len(comment_tl) - 1) / 9.0
            for i_c in range(10):
                c_it = comment_tl[int(round(i_c * step))]
                if isinstance(c_it, dict) and c_it.get("from") is not None:
                    must_anchors.append(c_it["from"])
    if not info.get("transcript") and not chapters_raw and dm_peaks:
        top_dm = sorted(dm_peaks, key=lambda x: x.get("count") or 0, reverse=True)[:3]
        must_anchors.extend(float(p["t"]) for p in top_dm if p.get("t") is not None)

    if info.get("media_kind") == "images":
        eff_strip = "off"
    elif no_subtitle_strip or subtitle_strip == "off":
        eff_strip = "off"
    elif subtitle_strip == "on":
        eff_strip = "on"
    else:
        eff_strip = "auto" if info.get("sub_src") in ("AI字幕", "无字幕") else "off"
    return must_anchors, extra_cues, eff_strip


def _build_digest_json(
    probe_dir: Path,
    folder_name: str,
    info: dict,
    frames: list,
    sheets: list,
    layout: dict,
    sub_strips: list,
    *,
    meta_path: Path = None,
    hard_sub_det=None,
    anonymous_bili: bool = False,
    focus_time=None,
    focus_frame: str = None,
    focus_updated: bool = False,
    cache_upgraded: list = None,
    skipped: bool = False,
) -> dict:
    """Build unified single-line --json payload across fresh, cache-upgraded, focus-updated, and skipped exits."""
    m_path = meta_path if meta_path is not None else (probe_dir / "meta.json")
    payload = {
        "ok": True,
        "schema_version": bc.JSON_SCHEMA_VERSION,
        "name": folder_name,
        "out_dir": str(probe_dir),
        "index_md": str(probe_dir / "index.md"),
        "meta_json": str(m_path) if m_path.exists() else None,
        "contact_sheets": list(sheets or []),
        "sheet_layout": layout or {},
        "subtitle_strips": list(sub_strips or []),
        "hard_sub_detection": hard_sub_det if hard_sub_det is not None else info.get("hard_sub_detection"),
        "frame_count": len(frames or []),
        "subtitle_source": info.get("sub_src") or "",
        "subtitle_chars": len(info.get("transcript") or ""),
        "video_kind": info.get("video_kind"),
        "media_kind": info.get("media_kind") or "video",
        "scout_mode": info.get("scout_mode"),
        "duration": info.get("duration"),
        "total_pages": int(info.get("total_pages") or 1),
        "pages": info.get("pages") or [],
        "is_long_video": bool(info.get("sections")),
        "sections_count": len(info.get("sections") or []),
        "sections": _compact_sections(info.get("sections") or []),
        "chapters_count": len(info.get("chapters") or []),
        "comment_timeline_count": len(info.get("comment_timeline") or []),
        "danmaku_peaks_count": len(info.get("danmaku_peaks") or []),
        "focus_time": focus_time if focus_time is not None else info.get("focus_time"),
        "focus_frame": focus_frame,
        "comments_count": len(info.get("comments") or []),
        "has_official_summary": bool(info.get("official_summary")),
        "anonymous_bili": bool(anonymous_bili),
        "warnings": bc.normalize_warnings(info.get("warnings")),
        "skipped": bool(skipped),
    }
    if focus_updated:
        payload["focus_updated"] = True
    if cache_upgraded:
        payload["cache_upgraded"] = list(cache_upgraded)
    return payload


def _emit_json(payload: dict):
    out = dict(payload) if isinstance(payload, dict) else {"ok": False, "error": str(payload)}
    out.setdefault("schema_version", bc.JSON_SCHEMA_VERSION)
    print(json.dumps(out, ensure_ascii=False))


def run_doctor() -> dict:
    """Offline, secret-safe environment health check."""
    py_ver = platform.python_version()
    req_mods = [
        ("numpy", "numpy"),
        ("Pillow", "PIL"),
        ("qrcode", "qrcode"),
    ]
    req_status = {}
    missing_required = []
    for pkg_name, mod_name in req_mods:
        ok = importlib.util.find_spec(mod_name) is not None
        req_status[pkg_name] = ok
        if not ok:
            missing_required.append(pkg_name)

    ff_path = shutil.which("ffmpeg")
    fp_path = shutil.which("ffprobe")
    ffmpeg_ok = bool(ff_path and fp_path)

    ytdlp_bin = shutil.which("yt-dlp")
    ytdlp_ok = bool(ytdlp_bin or importlib.util.find_spec("yt_dlp") is not None)
    whisper_ok = importlib.util.find_spec("faster_whisper") is not None

    env_cookie = os.environ.get("BILIBILI_COOKIE", "").strip()
    _, raw_cookie = bc.load_cred_optional()
    cred_path = bc.default_cred_path()
    has_cookie = bool(raw_cookie and raw_cookie.strip())
    if env_cookie:
        cred_src = "env"
    elif has_cookie and cred_path.is_file():
        cred_src = "file"
    else:
        cred_src = "none"

    yt_opts = vsf.ys.get_runtime_options() if hasattr(vsf, "ys") else {"cookies_from_browser": "", "cookies": "", "proxy": ""}
    ck_file_cfg = bool(yt_opts.get("cookies"))
    ck_file_exists = bool(ck_file_cfg and Path(yt_opts["cookies"]).expanduser().is_file())
    ytdlp_options = {
        "cookies_from_browser": yt_opts.get("cookies_from_browser") or None,
        "cookies_file_configured": ck_file_cfg,
        "cookies_file_exists": ck_file_exists,
        "proxy_configured": bool(yt_opts.get("proxy")),
        "auto_read_browser_cookies": False,
    }

    hints = []
    if missing_required:
        hints.append("安装轻量必需依赖: pip install -r requirements.txt")
    if not ffmpeg_ok:
        hints.append(f"安装 ffmpeg/ffprobe: {bc.ffmpeg_install_hint()}")
    if not has_cookie:
        hints.append("未检测到 B 站本地凭证：首次使用建议主动告知用户扫码登录可解锁 B 站官方 AI 字幕与稳定 1080p（凭证仅存本机、无需粘贴 Cookie），征得同意后运行 python scripts/bili_login.py --start --json")
    if ck_file_cfg and not ck_file_exists:
        hints.append("已配置 VIDEO_DIGEST_YTDLP_COOKIES 或 --cookies，但目标文件不存在，请检查路径")

    return {
        "ok": True,
        "mode": "doctor",
        "ready": bool((not missing_required) and ffmpeg_ok),
        "python_version": py_ver,
        "required_packages": req_status,
        "missing_required": missing_required,
        "ffmpeg": {
            "ok": ffmpeg_ok,
            "ffmpeg": ff_path or "",
            "ffprobe": fp_path or "",
            "install_hint": "" if ffmpeg_ok else bc.ffmpeg_install_hint(),
        },
        "optional_tools": {
            "yt-dlp": {"installed": ytdlp_ok, "path": ytdlp_bin or ""},
            "faster-whisper": {"installed": whisper_ok},
        },
        "bilibili_credential": {
            "configured": has_cookie,
            "source": cred_src,
            "cred_path": str(cred_path),
            "cred_file_exists": cred_path.is_file(),
            "online_check_cmd": "python scripts/bili_login.py --check --diagnose --json",
        },
        "ytdlp_options": ytdlp_options,
        "hints": hints,
    }


def main():
    ap = argparse.ArgumentParser(description="单条视频完整档案（元数据 + 字幕 + 画面帧）")
    ap.add_argument("source", nargs="?", default=None, help="B站链接、其他站点 URL，或本地路径")
    ap.add_argument("-o", "--out", default=None, help="输出根目录（默认 ./video-digest-out；在技能目录内执行时自动落至 ~/video-digest-out）")
    ap.add_argument("--doctor", action="store_true", help="离线只读检查环境依赖、ffmpeg 与本地凭证配置状态")
    ap.add_argument("--list-pages", action="store_true", help="仅查询并输出 B 站多 P 分集目录（免 ffmpeg / 免抽帧）")
    ap.add_argument("--no-frames", action="store_true", help="只取字幕不出帧")
    ap.add_argument("--whisper", action="store_true", help="无字幕时用本地 faster-whisper 转录（可选）")
    ap.add_argument("--whisper-model", default="base", help="Whisper 模型大小（默认 base）")
    ap.add_argument("--whisper-lang", default=None, help="Whisper 指定语种（默认自动识别）")
    ap.add_argument("--max-frames", type=int, default=None, help="最大关键帧预算（默认按片长自适应：短片 8~18 帧、长片 40 帧）")
    ap.add_argument("--no-snap", action="store_true", help="关闭稳态帧对齐")
    ap.add_argument("--no-comments", action="store_true", help="不抓取置顶与高赞评论")
    ap.add_argument("--no-summary", action="store_true", help="不抓取 B 站官方 AI 总结与章节")
    ap.add_argument("--no-danmaku", action="store_true", help="不抓取 B 站公开弹幕高能锚点")
    ap.add_argument(
        "--subtitle-strip",
        choices=["auto", "on", "off"],
        default="auto",
        help="底部硬字幕条带拼图模式（默认 auto：仅在 AI 字幕或无字幕且检测到硬字幕时自动生成，最多 3 张）",
    )
    ap.add_argument("--no-subtitle-strip", action="store_true", help="关闭底部硬字幕条带拼图")
    ap.add_argument("--force", action="store_true", help="已有档案也重跑")
    ap.add_argument("--cookies-from-browser", default=None, help="显式指定 yt-dlp 读取哪个浏览器的 Cookie（如 chrome/edge/firefox，默认不自动读取）")
    ap.add_argument("--cookies", default=None, help="显式指定 yt-dlp 使用的 Netscape 格式 cookies.txt 文件路径")
    ap.add_argument("--proxy", default=None, help="显式指定外链与 yt-dlp 请求使用的代理地址（如 http://127.0.0.1:7890）")
    ap.add_argument("--json", action="store_true", help="以 JSON 格式输出摘要到 stdout（适合 Agent 调用）")
    a = ap.parse_args()

    global _LOG_TO_STDERR
    prev_vd_log = _LOG_TO_STDERR
    prev_vsf_log = vsf._LOG_TO_STDERR
    prev_vsf_cookie = vsf._COOKIE
    prev_yt_opts = vsf.ys.set_runtime_options(
        cookies_from_browser=a.cookies_from_browser,
        cookies=a.cookies,
        proxy=a.proxy,
    ) if hasattr(vsf, "ys") else None
    _LOG_TO_STDERR = bool(a.json)
    vsf._LOG_TO_STDERR = bool(a.json)

    if a.doctor:
        try:
            doc = run_doctor()
            if a.json:
                _emit_json(doc)
            else:
                log(f"Python: {doc['python_version']}")
                log(f"必需依赖: {doc['required_packages']}")
                log(f"ffmpeg/ffprobe: {'OK' if doc['ffmpeg']['ok'] else '缺失 (' + doc['ffmpeg']['install_hint'] + ')'}")
                log(f"可选扩展: yt-dlp={doc['optional_tools']['yt-dlp']['installed']}, faster-whisper={doc['optional_tools']['faster-whisper']['installed']}")
                log(f"B站本地凭证: source={doc['bilibili_credential']['source']}, configured={doc['bilibili_credential']['configured']}")
                for h in doc["hints"]:
                    log(f"建议: {h}")
            return 0
        finally:
            if prev_yt_opts is not None and hasattr(vsf, "ys"):
                vsf.ys.restore_runtime_options(prev_yt_opts)
            _LOG_TO_STDERR = prev_vd_log
            vsf._LOG_TO_STDERR = prev_vsf_log
            vsf._COOKIE = prev_vsf_cookie

    if not (a.source and str(a.source).strip()):
        msg = "请提供视频链接、BV号或本地文件路径（环境自检请加 --doctor）"
        try:
            if a.json:
                _emit_json({"ok": False, "error": msg})
            else:
                print(f"[失败] {msg}", file=sys.stderr)
            return 1
        finally:
            if prev_yt_opts is not None and hasattr(vsf, "ys"):
                vsf.ys.restore_runtime_options(prev_yt_opts)
            _LOG_TO_STDERR = prev_vd_log
            vsf._LOG_TO_STDERR = prev_vsf_log
            vsf._COOKIE = prev_vsf_cookie

    t0 = time.time()
    out_root = Path(a.out) if a.out else bc.default_out_root()
    src = bc.extract_source(a.source)
    tmp = None

    log("=" * 56)
    log("单条视频档案  %s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    log("=" * 56)

    try:
        auto_is_collection = bool(
            bc.parse_bili_collection_ref(src)[0]
            or vsf.is_playlist_url(src, strict_only_playlist=True)
        )
        if a.list_pages or auto_is_collection:
            mid_col, sid_col = bc.parse_bili_collection_ref(src)
            if mid_col and sid_col:
                _, raw_cookie = bc.load_cred_optional()
                effective_cookie = bc.ensure_anon_cookie(raw_cookie)
                payload = bc.get_bili_season_list(mid_col, sid_col, cookie=effective_cookie)
                if a.json:
                    _emit_json(payload)
                else:
                    log(f"{payload['title']}（合集 {payload['season_id']}，共 {payload['total_pages']} 集）")
                    for p in payload["pages"]:
                        log(f"  [{p['page']}] {p['part']} ({bc.format_ts_label(p['duration'])}) {p.get('url', '')}")
                return 0
            if vsf.is_bili(src):
                bvid, _ = bc.parse_bili_ref(src)
                if not bvid:
                    raise bc.BiliError("从链接里认不出 BV 号: %s" % src)
                _, raw_cookie = bc.load_cred_optional()
                effective_cookie = bc.ensure_anon_cookie(raw_cookie)
                view = bc.get_view_or_raise(bvid, effective_cookie)
                pages = bc.extract_pages_list(view, include_single=True)
                total_dur = sum(float(p.get("duration") or 0) for p in pages)
                title = (view.get("title") or "").strip()
                author = ((view.get("owner") or {}).get("name") or "").strip()
                col = bc.extract_bili_season_from_view(view)
                payload = {
                    "ok": True,
                    "mode": "list_pages",
                    "bvid": bvid,
                    "title": title,
                    "author": author,
                    "total_pages": len(pages),
                    "total_duration": round(total_dur, 1),
                    "pages": pages,
                }
                if col:
                    payload["collection"] = col
                if a.json:
                    _emit_json(payload)
                else:
                    log(f"{title}（{bvid}，共 {len(pages)} 集）")
                    for p in payload["pages"]:
                        log(f"  [P{p['page']}] {p['part']} ({bc.format_ts_label(p['duration'])})")
                    if col:
                        log(f"所属合集：《{col['title']}》（共 {col['total']} 集）")
                return 0
            if vsf.is_playlist_url(src, strict_only_playlist=False):
                payload = vsf.ytdlp_playlist_items(src)
                if a.json:
                    _emit_json(payload)
                else:
                    log(f"{payload['title']}（共 {payload['total_pages']} 项）")
                    for p in payload["pages"]:
                        log(f"  [{p['page']}] {p['part']} ({bc.format_ts_label(p['duration'])}) {p.get('url', '')}")
                return 0
            raise RuntimeError("--list-pages 仅支持 B 站视频/合集链接、BV 号或外部播单链接")

        bili_view = None
        bili_cookie = ""
        douyin_prefetched = None
        url_meta = None
        is_anonymous_bili = False
        url_fallback = False
        if vsf.is_bili(src):
            if (not a.no_frames) or a.whisper:
                bc.require_ffmpeg(need_ffprobe=True)
            if not os.environ.get("BILIBILI_COOKIE", "").strip():
                try:
                    import bili_login as bl
                    bl.maybe_auto_refresh(log_fn=log)
                except Exception:
                    pass
            _, raw_cookie = bc.load_cred_optional()
            is_anonymous_bili = not bool(raw_cookie)
            effective_cookie = bc.ensure_anon_cookie(raw_cookie)
            bili_cookie = effective_cookie
            if effective_cookie:
                vsf._COOKIE = effective_cookie
            info, bili_view = gather_bili(
                src,
                effective_cookie,
                enable_whisper=bool(a.whisper),
                whisper_model=a.whisper_model,
                whisper_lang=a.whisper_lang,
                include_summary=not a.no_summary,
                include_comments=not a.no_comments,
                include_danmaku=not a.no_danmaku,
            )
            folder_name = bc.out_name(info["bvid"], info["title"], page=info.get("page", 1))
            process_src = src
        elif dc.is_douyin(src):
            try:
                info, douyin_prefetched = gather_douyin(
                    src,
                    enable_whisper=bool(a.whisper),
                    whisper_model=a.whisper_model,
                    whisper_lang=a.whisper_lang,
                )
                if info.get("media_kind") != "images" and ((not a.no_frames) or a.whisper):
                    bc.require_ffmpeg(need_ffprobe=True)
                folder_name = bc.out_name(f"dy_{info['aweme_id']}", info["title"])
                process_src = src
            except dc.DouyinError as e:
                if e.permanent:
                    raise
                log("[抖音] 分享页直连未成功（%s），尝试回退通用 yt-dlp 路径..." % e)
                url_fallback = True
        if (not vsf.is_bili(src)) and (url_fallback or (not dc.is_douyin(src))):
            if vsf.is_url(src):
                focus_t_url = bc.parse_url_start_time(src)
                direct_info = vsf.probe_direct_http_media(src) if vsf.is_direct_media_url(src) else None
                if isinstance(direct_info, dict):
                    tmp = Path(tempfile.mkdtemp(prefix="vd_"))
                    raw_stem = urllib.parse.unquote(Path(urllib.parse.urlparse(src).path).stem) or "media"
                    folder_name = vsf.direct_media_folder_name(src)
                    final_url = direct_info.get("final_url") or src
                    is_audio_url = direct_info.get("media_kind") == "audio"
                    if (not is_audio_url and not a.no_frames) or a.whisper:
                        bc.require_ffmpeg(need_ffprobe=True)
                    duration = 0.0
                    try:
                        p_meta = vsf.probe(final_url) or {}
                        duration = float(p_meta.get("duration") or 0.0)
                        if p_meta.get("media_kind") == "audio" or (p_meta.get("has_video") is False and duration > 0):
                            is_audio_url = True
                    except Exception:
                        duration = float(vsf.stream_duration(final_url, direct_info.get("headers") or "", 0.0) or 0.0)
                    valid_focus = (
                        round(float(focus_t_url), 2)
                        if (focus_t_url is not None and 0.0 < float(focus_t_url) and (duration <= 0.0 or float(focus_t_url) <= duration))
                        else None
                    )
                    probe_dir_direct = out_root / folder_name
                    if not a.force and bc.already_processed(probe_dir_direct):
                        _handle_cached_archive(
                            probe_dir_direct,
                            folder_name,
                            src,
                            valid_focus,
                            fallback_info=None,
                            bili_view=None,
                            no_frames=bool(a.no_frames),
                            anonymous_bili=False,
                            as_json=bool(a.json),
                            enable_whisper=bool(a.whisper),
                            whisper_model=a.whisper_model,
                            whisper_lang=a.whisper_lang,
                            max_frames=a.max_frames,
                            no_snap=bool(a.no_snap),
                            subtitle_strip=a.subtitle_strip,
                            no_subtitle_strip=bool(a.no_subtitle_strip),
                        )
                        return 0
                    text, sub_label, lan, segs = "", ("无字幕（直链音频）" if is_audio_url else "无字幕（直链视频）"), "", []
                    if a.whisper:
                        dl_ext = direct_info.get("ext") or ("mp3" if is_audio_url else "mp4")
                        dl_file = vsf.ytdlp_download_probe(
                            final_url, tmp / f"media.{dl_ext}",
                            headers=direct_info.get("headers") or "",
                        )
                        got, w_segs, w_lan, err = bc.whisper_transcribe_file(
                            str(dl_file), duration=duration,
                            model_size=a.whisper_model, language=a.whisper_lang, log_fn=log,
                        )
                        if got:
                            text, sub_label, lan, segs = got, "Whisper", w_lan, w_segs
                        else:
                            log("[字幕] Whisper 未成功: %s" % err)
                    info = {
                        "kind": "url",
                        "media_kind": "audio" if is_audio_url else "video",
                        "bvid": "",
                        "page": 1,
                        "part": "",
                        "total_pages": 1,
                        "pages": [],
                        "cid": None,
                        "title": raw_stem,
                        "author": "",
                        "duration": duration,
                        "focus_time": valid_focus,
                        "desc": "",
                        "chapters": [],
                        "transcript": text,
                        "segments": segs,
                        "sub_src": sub_label,
                        "lan": lan,
                        "url": src,
                    }
                    process_src = src
                else:
                    if (not a.no_frames) or a.whisper:
                        bc.require_ffmpeg(need_ffprobe=True)
                    tmp = Path(tempfile.mkdtemp(prefix="vd_"))
                    log("[1/3] 获取链接元数据...")
                    url_meta = vsf.ytdlp_meta(src)
                    folder_name = vsf.url_folder_name(src, url_meta)

                    probe_dir_pre = out_root / folder_name
                    if not a.force and bc.already_processed(probe_dir_pre):
                        _handle_cached_archive(
                            probe_dir_pre,
                            folder_name,
                            src,
                            focus_t_url,
                            fallback_info=None,
                            bili_view=None,
                            no_frames=bool(a.no_frames),
                            anonymous_bili=False,
                            as_json=bool(a.json),
                            enable_whisper=bool(a.whisper),
                            whisper_model=a.whisper_model,
                            whisper_lang=a.whisper_lang,
                            max_frames=a.max_frames,
                            no_snap=bool(a.no_snap),
                            subtitle_strip=a.subtitle_strip,
                            no_subtitle_strip=bool(a.no_subtitle_strip),
                            url_meta=url_meta,
                        )
                        return 0

                    if not url_meta and hasattr(vsf, "ys"):
                        yt_err = vsf.ys.get_last_ytdlp_error()
                        if yt_err:
                            if a.no_frames:
                                raise bc.BiliError(yt_err)
                            log(f"[外链] {yt_err}")

                    log("[1/3] 获取平台字幕...")
                    try:
                        text, sub_label, lan, segs = fetch_ytdlp_subtitles(src, tmp / "subs", url_meta=url_meta)
                    except TypeError:
                        text, sub_label, lan, segs = fetch_ytdlp_subtitles(src, tmp / "subs")

                    need_whisper_dl = (not text) and bool(a.whisper)
                    local_vid = None
                    local_meta = {}
                    if need_whisper_dl:
                        log("[1/3] 下载（非B站源，用于语音转录）...")
                        local_vid = vsf.fetch_url(src, tmp, "high")
                        local_meta = vsf.probe(str(local_vid)) or {}

                    duration = float(url_meta.get("duration") or local_meta.get("duration") or 0)
                    if not text and a.whisper and local_vid:
                        got, w_segs, w_lan, err = bc.whisper_transcribe_file(
                            str(local_vid),
                            duration=duration,
                            model_size=a.whisper_model,
                            language=a.whisper_lang,
                            log_fn=log,
                        )
                        if got:
                            text, sub_label, lan, segs = got, "Whisper", w_lan, w_segs
                        else:
                            log("[字幕] Whisper 未成功: %s" % err)

                    valid_focus = (
                        round(float(focus_t_url), 2)
                        if (focus_t_url is not None and 0.0 < float(focus_t_url) and (duration <= 0.0 or float(focus_t_url) <= duration))
                        else None
                    )
                    url_desc = url_meta.get("description") or ""
                    url_chapters = list(url_meta.get("chapters") or [])
                    if not url_chapters and url_desc:
                        url_chapters = bc.extract_text_timeline(url_desc, duration=duration, source="description")
                    info = {
                        "kind": "url",
                        "bvid": "",
                        "page": 1,
                        "part": "",
                        "total_pages": 1,
                        "pages": [],
                        "cid": None,
                        "title": url_meta.get("title") or (local_vid.stem if local_vid else folder_name),
                        "author": url_meta.get("uploader") or "",
                        "duration": duration,
                        "focus_time": valid_focus,
                        "desc": url_desc,
                        "chapters": url_chapters,
                        "transcript": text,
                        "segments": segs,
                        "sub_src": sub_label,
                        "lan": lan,
                        "url": url_meta.get("webpage_url") or src,
                    }
                    process_src = str(local_vid) if local_vid else src
            else:
                local_src_p = Path(str(src)).expanduser()
                if not local_src_p.exists():
                    raise FileNotFoundError(f"本地视频文件不存在: {src}")
                if local_src_p.is_dir():
                    raise IsADirectoryError(
                        f"输入是目录而非视频文件: {src}（若需对已归档目录精查，请使用 --find / --range / --at）"
                    )
                if (not a.no_frames) or a.whisper:
                    bc.require_ffmpeg(need_ffprobe=True)
                if not a.force:
                    probe_dir_loc = out_root / bc.out_name("", Path(src).stem)
                    if bc.already_processed(probe_dir_loc):
                        _handle_cached_archive(
                            probe_dir_loc,
                            probe_dir_loc.name,
                            src,
                            None,
                            fallback_info=None,
                            bili_view=None,
                            no_frames=bool(a.no_frames),
                            anonymous_bili=False,
                            as_json=bool(a.json),
                            enable_whisper=bool(a.whisper),
                            whisper_model=a.whisper_model,
                            whisper_lang=a.whisper_lang,
                            max_frames=a.max_frames,
                            no_snap=bool(a.no_snap),
                            subtitle_strip=a.subtitle_strip,
                            no_subtitle_strip=bool(a.no_subtitle_strip),
                        )
                        return 0
                info = gather_local(
                    src,
                    enable_whisper=bool(a.whisper),
                    whisper_model=a.whisper_model,
                    whisper_lang=a.whisper_lang,
                )
                folder_name = bc.out_name("", info["title"])
                process_src = src

        log("[元数据] %s | %d 秒" % (info["title"], int(info.get("duration") or 0)))
        log("[字幕] %s，%d 字" % (info["sub_src"], len(info.get("transcript") or "")))
        if is_anonymous_bili and not info.get("transcript"):
            log("[提示] 当前未登录 B 站，AI 字幕和部分高清流通常需要登录；可运行 python scripts/bili_login.py 扫码一次。")

        probe_dir = out_root / folder_name
        if not a.force and bc.already_processed(probe_dir):
            _handle_cached_archive(
                probe_dir,
                folder_name,
                process_src,
                info.get("focus_time"),
                fallback_info=info,
                bili_view=bili_view,
                no_frames=bool(a.no_frames),
                anonymous_bili=is_anonymous_bili,
                as_json=bool(a.json),
                enable_whisper=bool(a.whisper),
                whisper_model=a.whisper_model,
                whisper_lang=a.whisper_lang,
                max_frames=a.max_frames,
                no_snap=bool(a.no_snap),
                subtitle_strip=a.subtitle_strip,
                no_subtitle_strip=bool(a.no_subtitle_strip),
                douyin_item=douyin_prefetched,
                url_meta=url_meta,
                cookie=bili_cookie,
            )
            return 0

        frames, points = [], []
        out = probe_dir
        all_warnings = list(info.get("warnings") or [])
        if info.get("media_kind") == "audio":
            log("[抽帧] 检测到纯音频输入，自动跳过抽帧")
        elif not a.no_frames:
            log("[抽帧] 开始...")
            try:
                must_anchors, extra_cues, eff_strip = _prepare_frame_hints(
                    info, a.subtitle_strip, bool(a.no_subtitle_strip)
                )

                got = vsf.process(
                    process_src,
                    out_root,
                    max_frames=a.max_frames,
                    default_max_frames=40,
                    min_gap=None,
                    pct=90.0,
                    sample_fps=None,
                    dry=False,
                    gap=0.5,
                    force=a.force,
                    snap_stable=not a.no_snap,
                    name_override=folder_name,
                    bili_view=bili_view,
                    douyin_item=douyin_prefetched,
                    url_meta=url_meta,
                    must_include=must_anchors,
                    subtitle_strip=eff_strip,
                    subtitle_segments=info.get("segments") or [],
                    extra_cue_times=extra_cues or None,
                    focus_time=info.get("focus_time"),
                )
                frames = bc.normalize_frames(got.get("frames"), representative_only=True)
                points = got.get("points") or []
                info["contact_sheets"] = got.get("contact_sheets") or []
                info["sheet_layout"] = got.get("sheet_layout") or {}
                info["subtitle_strips"] = got.get("subtitle_strips") or []
                info["hard_sub_detection"] = got.get("hard_sub_detection")
                info["video_kind"] = got.get("video_kind")
                info["scout_mode"] = got.get("scout_mode")
                all_warnings.extend(got.get("warnings") or [])
                out = out_root / got["name"]
            except Exception as e:
                log("[抽帧] 失败（不影响字幕档案）: %s" % e)
                all_warnings.append({
                    "code": "frames_failed",
                    "message": "抽帧失败（已保留元数据与字幕档案）: %s" % str(e)[:120],
                })
        if is_anonymous_bili and not (info.get("transcript") or "").strip():
            all_warnings.append({
                "code": "anonymous_bili_no_subtitles",
                "message": "当前匿名访问 B 站未获取到字幕；如需 AI 字幕与稳定 1080p，可运行 bili_login.py 扫码登录",
            })
        info["warnings"] = bc.normalize_warnings(all_warnings)

        out.mkdir(parents=True, exist_ok=True)
        md = out / "index.md"
        bc.atomic_write(md, render_md(info, frames, points))
        meta_path = out / "meta.json"
        bc.atomic_write(
            meta_path,
            json.dumps(
                {
                    "info": info,
                    "points": points,
                    "frames": frames,
                    "contact_sheets": info.get("contact_sheets") or [],
                    "sheet_layout": info.get("sheet_layout") or {},
                    "subtitle_strips": info.get("subtitle_strips") or [],
                    "hard_sub_detection": info.get("hard_sub_detection"),
                    "scout_mode": info.get("scout_mode"),
                    "warnings": info.get("warnings") or [],
                },
                ensure_ascii=False,
                indent=2,
            ),
        )

        st_v = {}
        frame_pairs = [(f["t"], f["file"]) for f in frames]
        problems = bc.verify_archive(
            out,
            frames=frame_pairs,
            segs=info.get("segments") or [],
            md_path=str(md),
            stats=st_v,
        )
        for p in problems:
            log("[自检] %s" % p)
        if st_v.get("shell"):
            log("[自检] 空壳（无字幕、无简介），结构完整，不是故障")

        log("-" * 56)
        log("完成：%d 张帧，用时 %.1f 秒" % (len(frames), time.time() - t0))
        log("档案：%s" % md)

        if a.json:
            _emit_json(_build_digest_json(
                out,
                out.name,
                info,
                frames,
                info.get("contact_sheets") or [],
                info.get("sheet_layout") or {},
                info.get("subtitle_strips") or [],
                meta_path=meta_path,
                hard_sub_det=info.get("hard_sub_detection"),
                anonymous_bili=is_anonymous_bili,
                focus_time=info.get("focus_time"),
                skipped=False,
            ))
        return 0
    except bc.BiliError as e:
        if a.json:
            _emit_json({"ok": False, "error": str(e)})
        else:
            print("[失败] %s" % e, file=sys.stderr)
        return 1
    except Exception as e:
        if a.json:
            _emit_json({"ok": False, "error": str(e)[:300]})
        else:
            print("[异常] %s" % str(e)[:200], file=sys.stderr)
        return 1
    finally:
        if prev_yt_opts is not None and hasattr(vsf, "ys"):
            vsf.ys.restore_runtime_options(prev_yt_opts)
        _LOG_TO_STDERR = prev_vd_log
        vsf._LOG_TO_STDERR = prev_vsf_log
        vsf._COOKIE = prev_vsf_cookie
        if tmp and tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)


def _upgrade_cached_subtitles(
    old_info: dict,
    process_src: str,
    *,
    fallback_info: dict = None,
    enable_whisper: bool = False,
    whisper_model: str = "base",
    whisper_lang: str = None,
    douyin_item=None,
    url_meta=None,
    cookie: str = "",
) -> bool:
    """Populate missing subtitles into an existing archive without overwriting existing transcripts."""
    if (old_info.get("transcript") or "").strip():
        return False

    if isinstance(fallback_info, dict):
        fb_txt = (fallback_info.get("transcript") or "").strip()
        for k in ("chapters", "comment_timeline", "danmaku_peaks", "official_summary", "comments", "collection", "desc", "author"):
            if (not old_info.get(k)) and fallback_info.get(k):
                old_info[k] = fallback_info[k]
        if fb_txt:
            old_info["transcript"] = fallback_info.get("transcript") or ""
            old_info["segments"] = list(fallback_info.get("segments") or [])
            old_info["sub_src"] = fallback_info.get("sub_src") or "平台字幕"
            old_info["lan"] = fallback_info.get("lan") or ""
            log("[增量更新] 补全平台/转录字幕：%s（%d 字）" % (old_info["sub_src"], len(old_info["transcript"])))
            return True

    kind = old_info.get("kind") or ""
    media_kind = old_info.get("media_kind") or ("images" if kind == "douyin_images" else "video")
    if media_kind == "images":
        return False
    dur = float(old_info.get("duration") or 0.0)

    if kind == "local" and fallback_info is None:
        loc_src = old_info.get("url") or process_src
        text, sub_label, lan, segs = load_local_subtitles(loc_src, log_fn=log)
        if text:
            old_info["transcript"] = text
            old_info["segments"] = segs
            old_info["sub_src"] = sub_label
            old_info["lan"] = lan
            return True

    if kind == "url" and fallback_info is None:
        has_remote_tracks = bool(isinstance(url_meta, dict) and (url_meta.get("subtitles") or url_meta.get("automatic_captions")))
        if has_remote_tracks or enable_whisper:
            tmp_up = Path(tempfile.mkdtemp(prefix="vd_up_"))
            try:
                if has_remote_tracks:
                    try:
                        text, sub_label, lan, segs = fetch_ytdlp_subtitles(process_src, tmp_up / "subs", url_meta=url_meta)
                    except TypeError:
                        text, sub_label, lan, segs = fetch_ytdlp_subtitles(process_src, tmp_up / "subs")
                    if (text or "").strip():
                        old_info["transcript"] = text
                        old_info["segments"] = segs
                        old_info["sub_src"] = sub_label
                        old_info["lan"] = lan
                        if isinstance(url_meta, dict):
                            if (not old_info.get("chapters")) and url_meta.get("chapters"):
                                old_info["chapters"] = list(url_meta["chapters"])
                            elif (not old_info.get("chapters")) and url_meta.get("description"):
                                old_info["chapters"] = bc.extract_text_timeline(
                                    url_meta["description"], duration=dur, source="description"
                                )
                        log("[增量更新] 补全平台字幕：%s（%d 字）" % (sub_label, len(text)))
                        return True
                if enable_whisper:
                    bc.require_ffmpeg(need_ffprobe=True)
                    src_u = old_info.get("url") or process_src
                    if hasattr(vsf, "is_direct_media_url") and vsf.is_direct_media_url(src_u):
                        dl_ext = Path(urllib.parse.urlparse(src_u).path).suffix.lstrip(".") or ("mp3" if media_kind == "audio" else "mp4")
                        local_vid = vsf.ytdlp_download_probe(src_u, tmp_up / f"media.{dl_ext}")
                    else:
                        local_vid = vsf.fetch_url(src_u, tmp_up, "high")
                    got, w_segs, w_lan, err = bc.whisper_transcribe_file(
                        str(local_vid), duration=dur, model_size=whisper_model, language=whisper_lang, log_fn=log
                    )
                    if got:
                        old_info["transcript"] = got
                        old_info["segments"] = w_segs
                        old_info["sub_src"] = "Whisper"
                        old_info["lan"] = w_lan
                        log("[增量更新] 补全 Whisper 转录：%d 字" % len(got))
                        return True
                    log("[字幕] Whisper 未成功: %s" % err)
            finally:
                shutil.rmtree(tmp_up, ignore_errors=True)
        return False

    if not enable_whisper:
        return False

    bc.require_ffmpeg(need_ffprobe=True)
    if kind == "bilibili":
        bvid = old_info.get("bvid")
        cid = old_info.get("cid")
        if bvid and cid:
            got, w_segs, w_lan, err = bc.whisper_transcribe(
                bvid, cid, duration=dur, cookie=cookie, model_size=whisper_model, language=whisper_lang, log_fn=log
            )
            if got:
                old_info["transcript"] = got
                old_info["segments"] = w_segs
                old_info["sub_src"] = "Whisper"
                old_info["lan"] = w_lan
                return True
            log("[字幕] Whisper 未成功: %s" % err)
    elif kind == "local":
        loc_src = old_info.get("url") or process_src
        got, w_segs, w_lan, err = bc.whisper_transcribe_file(
            loc_src, duration=dur, model_size=whisper_model, language=whisper_lang, log_fn=log
        )
        if got:
            old_info["transcript"] = got
            old_info["segments"] = w_segs
            old_info["sub_src"] = "Whisper"
            old_info["lan"] = w_lan
            return True
        log("[字幕] Whisper 未成功: %s" % err)
    elif kind == "douyin":
        tmp_dy = Path(tempfile.mkdtemp(prefix="vd_dy_up_"))
        try:
            dy_item = douyin_item[1] if (isinstance(douyin_item, tuple) and len(douyin_item) == 2) else None
            if not isinstance(dy_item, dict):
                _, dy_item = dc.fetch_douyin_item(old_info.get("url") or process_src)
            parsed = dc.parse_douyin_item(old_info.get("aweme_id") or dc.resolve_aweme_id(process_src), dy_item)
            streams = dc.probe_douyin_streams(parsed)
            probe_mp4 = vsf.douyin_download_probe(streams.get("low_urls") or streams["low_url"], tmp_dy / "probe.mp4")
            got, w_segs, w_lan, err = bc.whisper_transcribe_file(
                str(probe_mp4), duration=dur, model_size=whisper_model, language=whisper_lang, log_fn=log
            )
            if got:
                old_info["transcript"] = got
                old_info["segments"] = w_segs
                old_info["sub_src"] = "Whisper"
                old_info["lan"] = w_lan
                return True
            log("[字幕] Whisper 未成功: %s" % err)
        except Exception as e:
            log("[字幕] Whisper 转录准备失败: %s" % str(e)[:120])
        finally:
            shutil.rmtree(tmp_dy, ignore_errors=True)
    return False


def _handle_cached_archive(
    probe_dir: Path,
    folder_name: str,
    process_src: str,
    focus_time,
    fallback_info: dict = None,
    bili_view=None,
    no_frames: bool = False,
    anonymous_bili: bool = False,
    as_json: bool = False,
    enable_whisper: bool = False,
    whisper_model: str = "base",
    whisper_lang: str = None,
    max_frames=None,
    no_snap: bool = False,
    subtitle_strip: str = "auto",
    no_subtitle_strip: bool = False,
    douyin_item=None,
    url_meta=None,
    cookie: str = "",
):
    """Handle cached archive: minimal incremental upgrade for missing frames/subtitles or ?t= focus update."""
    meta_path = probe_dir / "meta.json"
    old_meta = {}
    old_info = dict(fallback_info or {})
    if meta_path.exists():
        try:
            old_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(old_meta.get("info"), dict):
                old_info = dict(old_meta["info"])
        except Exception:
            old_meta = {}

    old_dur = float(old_info.get("duration") or (old_meta.get("probe") or {}).get("duration") or 0.0)
    valid_focus = None
    if focus_time is not None:
        try:
            fv = float(focus_time)
            if fv > 0.0 and (old_dur <= 0.0 or fv <= old_dur):
                valid_focus = round(fv, 2)
        except (TypeError, ValueError):
            valid_focus = None

    upgraded = []
    sub_upgraded = _upgrade_cached_subtitles(
        old_info,
        process_src,
        fallback_info=fallback_info,
        enable_whisper=enable_whisper,
        whisper_model=whisper_model,
        whisper_lang=whisper_lang,
        douyin_item=douyin_item,
        url_meta=url_meta,
        cookie=cookie,
    )
    if sub_upgraded:
        upgraded.append("subtitles")

    existing = vsf._collect_existing_frames(probe_dir, old_meta)
    old_media_kind = old_info.get("media_kind") or ("images" if old_info.get("kind") == "douyin_images" else "video")
    need_frames_upgrade = bool(len(existing) == 0 and old_media_kind not in ("images", "audio") and not no_frames)

    raw_frames = list(old_meta.get("frames") or [])
    rep_list = bc.normalize_frames(raw_frames, representative_only=True)
    non_rep = [item for item in raw_frames if isinstance(item, dict) and not item.get("representative", True)]
    old_points = sorted(set(round(float(p), 3) for p in (old_meta.get("points") or [])))
    sheets = list(old_meta.get("contact_sheets") or old_info.get("contact_sheets") or [])
    sheet_meta = dict(old_meta.get("sheet_layout") or old_info.get("sheet_layout") or {})
    sub_strips = list(old_meta.get("subtitle_strips") or old_info.get("subtitle_strips") or [])
    hard_sub_det = old_meta.get("hard_sub_detection")
    if hard_sub_det is None:
        hard_sub_det = old_info.get("hard_sub_detection")

    did_full_frames = False
    focus_frame = None
    focus_updated = False
    if need_frames_upgrade:
        log("[增量更新] 已有档案缺少画面帧，补抽关键帧与联系表...")
        try:
            bc.require_ffmpeg(need_ffprobe=True)
            if valid_focus is not None:
                old_info["focus_time"] = valid_focus
            must_anchors, extra_cues, eff_strip = _prepare_frame_hints(
                old_info, subtitle_strip, no_subtitle_strip
            )
            got = vsf.process(
                process_src,
                probe_dir.parent,
                max_frames=max_frames,
                default_max_frames=40,
                min_gap=None,
                pct=90.0,
                sample_fps=None,
                dry=False,
                gap=0.5,
                force=False,
                snap_stable=not no_snap,
                name_override=folder_name,
                bili_view=bili_view,
                douyin_item=douyin_item,
                url_meta=url_meta,
                must_include=must_anchors,
                subtitle_strip=eff_strip,
                subtitle_segments=old_info.get("segments") or [],
                extra_cue_times=extra_cues or None,
                focus_time=valid_focus if valid_focus is not None else old_info.get("focus_time"),
            )
            got_all = list(got.get("frames") or [])
            rep_list = bc.normalize_frames(got_all, representative_only=True)
            non_rep = [item for item in got_all if isinstance(item, dict) and not item.get("representative", True)]
            old_points = sorted(set(round(float(p), 3) for p in (got.get("points") or [])))
            sheets = list(got.get("contact_sheets") or [])
            sheet_meta = dict(got.get("sheet_layout") or {})
            sub_strips = list(got.get("subtitle_strips") or [])
            hard_sub_det = got.get("hard_sub_detection")
            old_info["contact_sheets"] = sheets
            old_info["sheet_layout"] = sheet_meta
            old_info["subtitle_strips"] = sub_strips
            old_info["hard_sub_detection"] = hard_sub_det
            old_info["video_kind"] = got.get("video_kind") or old_info.get("video_kind")
            old_info["scout_mode"] = got.get("scout_mode") or old_info.get("scout_mode")
            merged_w = list(old_info.get("warnings") or []) + list(got.get("warnings") or [])
            old_info["warnings"] = bc.normalize_warnings(merged_w)
            if valid_focus is not None and rep_list:
                nearest_f = min(rep_list, key=lambda r: abs(float(r["t"]) - valid_focus))
                focus_frame = nearest_f.get("file")
            did_full_frames = True
            upgraded.append("frames")
        except Exception as e:
            log("[增量更新] 补抽画面帧失败，保留原档案: %s" % str(e)[:120])

    can_grab_focus = bool(
        (not did_full_frames)
        and valid_focus is not None
        and (not no_frames)
        and old_media_kind not in ("images", "audio")
    )
    if can_grab_focus:
        nearest = min(existing, key=lambda item: abs(item[0] - valid_focus)) if existing else None
        if nearest is not None and abs(nearest[0] - valid_focus) <= 1.0:
            focus_frame = nearest[1]
            if not upgraded:
                log("[跳过] 已有档案（已含 %.1fs 附近帧）：%s" % (valid_focus, probe_dir))
                if as_json:
                    _emit_skip_json(
                        probe_dir, folder_name, fallback_info=old_info,
                        anonymous_bili=anonymous_bili, focus_time=valid_focus, focus_frame=focus_frame,
                    )
                return
        else:
            log("[焦点更新] 已有档案缺少 %.1fs 附近帧，按需补抽 1 帧并刷新索引..." % valid_focus)
            try:
                grabbed = vsf.grab_at(
                    process_src,
                    probe_dir.parent,
                    [valid_focus],
                    name_override=folder_name,
                    bili_view=bili_view,
                    make_sheet="off",
                )
                g_frames = grabbed.get("frames") or []
                if g_frames:
                    new_t = round(float(g_frames[0]["t"]), 3)
                    new_file = str(g_frames[0]["file"])
                    rep_map = {}
                    non_rep_focus = []
                    for item in (rep_list + non_rep):
                        if isinstance(item, dict):
                            fp = str(item.get("file") or "")
                            if not fp:
                                continue
                            if item.get("representative", True):
                                rep_map[round(float(item.get("t") or 0.0), 2)] = {"t": float(item.get("t") or 0.0), "file": fp, "representative": True}
                            else:
                                non_rep_focus.append(item)
                    rep_map[round(new_t, 2)] = {"t": new_t, "file": new_file, "representative": True}
                    rep_list = [rep_map[k] for k in sorted(rep_map.keys())]
                    non_rep = non_rep_focus
                    rep_pairs = [(r["t"], r["file"]) for r in rep_list if Path(r["file"]).is_file()]
                    sheets, sheet_meta = vsf.build_contact_sheets(rep_pairs, probe_dir / "sheets")
                    old_points = sorted(set(old_points + [new_t]))
                    old_info["focus_time"] = valid_focus
                    old_info["contact_sheets"] = sheets
                    old_info["sheet_layout"] = sheet_meta
                    focus_frame = new_file
                    focus_updated = True
            except Exception as e:
                log("[焦点更新] 补抽失败，保留原档案: %s" % str(e)[:120])

    if upgraded or focus_updated:
        md_path = probe_dir / "index.md"
        bc.atomic_write(md_path, render_md(old_info, rep_list, old_points))
        new_meta = dict(old_meta)
        new_meta["info"] = old_info
        new_meta["points"] = old_points
        new_meta["frames"] = rep_list + non_rep
        new_meta["contact_sheets"] = sheets
        new_meta["sheet_layout"] = sheet_meta
        new_meta["subtitle_strips"] = sub_strips
        new_meta["hard_sub_detection"] = hard_sub_det
        new_meta["scout_mode"] = old_info.get("scout_mode")
        new_meta["warnings"] = bc.normalize_warnings(old_info.get("warnings"))
        bc.atomic_write(meta_path, json.dumps(new_meta, ensure_ascii=False, indent=2))
        if as_json:
            _emit_json(_build_digest_json(
                probe_dir,
                folder_name,
                old_info,
                rep_list,
                sheets,
                sheet_meta,
                sub_strips,
                meta_path=meta_path,
                hard_sub_det=hard_sub_det,
                anonymous_bili=anonymous_bili,
                focus_time=valid_focus,
                focus_frame=focus_frame,
                focus_updated=focus_updated,
                cache_upgraded=upgraded,
                skipped=False,
            ))
        return

    log("[跳过] 已有档案：%s" % probe_dir)
    log("        要重跑加 --force")
    if as_json:
        _emit_skip_json(
            probe_dir, folder_name, fallback_info=old_info,
            anonymous_bili=anonymous_bili, focus_time=valid_focus, focus_frame=focus_frame,
        )


def _emit_skip_json(
    out_dir: Path,
    folder_name: str,
    fallback_info: dict = None,
    anonymous_bili: bool = False,
    focus_time=None,
    focus_frame: str = None,
):
    meta_path = out_dir / "meta.json"
    info = dict(fallback_info or {})
    frames, sheets, layout = [], [], {}
    sub_strips = []
    hard_sub_det = info.get("hard_sub_detection")
    if meta_path.exists():
        try:
            j = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(j.get("info"), dict):
                info = j["info"]
            frames = bc.normalize_frames(j.get("frames"), representative_only=True)
            sheets = j.get("contact_sheets") or info.get("contact_sheets") or []
            layout = j.get("sheet_layout") or info.get("sheet_layout") or {}
            sub_strips = j.get("subtitle_strips") or info.get("subtitle_strips") or []
            if j.get("hard_sub_detection") is not None:
                hard_sub_det = j.get("hard_sub_detection")
            if j.get("scout_mode") and not info.get("scout_mode"):
                info["scout_mode"] = j.get("scout_mode")
            if j.get("warnings") and not info.get("warnings"):
                info["warnings"] = bc.normalize_warnings(j.get("warnings"))
        except Exception:
            pass
    _emit_json(_build_digest_json(
        out_dir,
        folder_name,
        info,
        frames,
        sheets,
        layout,
        sub_strips,
        meta_path=meta_path,
        hard_sub_det=hard_sub_det,
        anonymous_bili=anonymous_bili,
        focus_time=focus_time,
        focus_frame=focus_frame,
        skipped=True,
    ))


if __name__ == "__main__":
    sys.exit(main())
