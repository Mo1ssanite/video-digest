# -*- coding: utf-8 -*-
"""Unified multi-platform media source resolution and acquisition."""
from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Optional
import urllib.parse

import bili_common as bc
import douyin_common as dc


@dataclass
class ResolvedMedia:
    kind: str  # "bilibili" | "douyin" | "url" | "local"
    source: str
    name: str
    media_kind: str = "video"  # "video" | "images" | "audio"
    duration: float = 0.0
    duration_api: float = 0.0
    width: int = 0
    height: int = 0
    fps: float = 0.0
    low_urls: list = field(default_factory=list)
    high_urls: list = field(default_factory=list)
    low_headers: str = ""
    high_headers: str = ""
    low_q: str = ""
    high_q: str = ""
    codec: str = ""
    probe_ext: str = "mp4"
    same_stream: bool = False
    prefer_single_high: bool = False
    local_path: Optional[Path] = None
    raw: dict = field(default_factory=dict)
    images: list = field(default_factory=list)
    meta_field: str = ""
    meta_summary: Optional[dict] = None
    header_note: str = ""


def _ext_from_url(url: str, default: str = "mkv") -> str:
    path = urllib.parse.urlparse(str(url or "")).path.lower()
    ext = path.rsplit(".", 1)[-1] if "." in path else ""
    return ext if ext in ("mp4", "webm", "mkv", "mov") else default


def resolve_media(
    src: str,
    ops,
    *,
    name_override=None,
    bili_view=None,
    douyin_item=None,
    url_meta=None,
    for_spot: bool = False,
    for_range: bool = False,
) -> ResolvedMedia:
    """Resolve Bilibili, Douyin, generic URL (yt-dlp), or local video into ResolvedMedia."""
    if dc.is_douyin(src):
        if for_spot:
            ops.log("[1/2] 抖音：取元数据与流地址（跳过探路流）...")
        elif not for_range:
            ops.log("[1/4] 抖音：获取作品元数据...")
        dy = ops.douyin_prepare(src, pre_item=douyin_item)
        name = name_override or bc.out_name(f"dy_{dy['aweme_id']}", dy["title"])
        if dy.get("media_kind") == "images":
            return ResolvedMedia(
                kind="douyin",
                source=str(src),
                name=name,
                media_kind="images",
                width=int(dy.get("width") or 0),
                height=int(dy.get("height") or 0),
                images=list(dy.get("images") or []),
                raw=dy,
                meta_field="douyin",
                meta_summary={
                    "aweme_id": dy["aweme_id"],
                    "title": dy["title"],
                    "author": dy.get("author") or "",
                    "media_kind": "images",
                },
            )
        bc.require_ffmpeg(need_ffprobe=True)
        real_dur = float(dy.get("duration_stream") or dy.get("duration") or 0.0)
        dy_headers = dc.ff_headers()
        return ResolvedMedia(
            kind="douyin",
            source=str(src),
            name=name,
            media_kind="video",
            duration=real_dur,
            duration_api=float(dy.get("duration_api") or dy.get("duration") or 0.0),
            width=int(dy.get("width") or 0),
            height=int(dy.get("height") or 0),
            low_urls=list(dy.get("low_urls") or ([dy["low_url"]] if dy.get("low_url") else [])),
            high_urls=list(dy.get("high_urls") or ([dy["high_url"]] if dy.get("high_url") else [])),
            low_headers=dy_headers,
            high_headers=dy_headers,
            low_q=str(dy.get("low_q") or ""),
            high_q=str(dy.get("high_q") or ""),
            codec=str(dy.get("codec") or ""),
            probe_ext="mp4",
            same_stream=bool(dy.get("same_stream")),
            prefer_single_high=bool(dy.get("prefer_single_high")),
            raw=dy,
            meta_field="douyin",
            meta_summary={
                k: dy[k]
                for k in ("aweme_id", "title", "author", "media_kind", "low_q", "high_q", "codec", "same_stream")
                if k in dy
            },
        )

    if ops.is_bili(src):
        bc.require_ffmpeg(need_ffprobe=True)
        if for_spot:
            ops.log("[1/2] B站：取元数据与流地址（跳过探路流）...")
        elif not for_range:
            ops.log("[1/4] B站：取元数据与流地址...")
        bili = ops.bili_prepare(src, view=bili_view)
        name = name_override or bc.out_name(bili["bvid"], bili["title"], page=bili.get("page", 1))
        real_dur = float(bili.get("duration_stream") or bili.get("duration") or 0.0)
        bili_headers = bc.ff_headers(ops._cookie())
        page_note = f" [P{bili['page']}/{bili['total_pages']}]" if bili.get("total_pages", 1) > 1 else ""
        return ResolvedMedia(
            kind="bilibili",
            source=str(src),
            name=name,
            media_kind="video",
            duration=real_dur,
            duration_api=float(bili.get("duration_api") or 0.0),
            width=int(bili.get("width") or 0),
            height=int(bili.get("height") or 0),
            low_urls=list(bili.get("low_urls") or ([bili["low_url"]] if bili.get("low_url") else [])),
            high_urls=list(bili.get("high_urls") or ([bili["high_url"]] if bili.get("high_url") else [])),
            low_headers=bili_headers,
            high_headers=bili_headers,
            low_q=str(bili.get("low_q") or ""),
            high_q=str(bili.get("high_q") or ""),
            codec=str(bili.get("codec") or ""),
            probe_ext="m4s",
            same_stream=bool(bili.get("same_stream")),
            prefer_single_high=bool(bili.get("prefer_single_high")),
            raw=bili,
            meta_field="bili",
            meta_summary={
                k: bili[k]
                for k in ("bvid", "page", "part", "total_pages", "cid", "title", "low_q", "high_q", "codec", "prefer_single_high")
                if k in bili
            },
            header_note=page_note,
        )

    if ops.is_url(src):
        # Fast direct HTTP(S) media path (no yt-dlp required)
        if url_meta is None and hasattr(ops, "is_direct_media_url") and ops.is_direct_media_url(src):
            direct = ops.probe_direct_http_media(src)
            if isinstance(direct, dict):
                final_url = direct.get("final_url") or str(src)
                raw_stem = urllib.parse.unquote(Path(urllib.parse.urlparse(str(src)).path).stem) or "media"
                name = name_override or (
                    ops.direct_media_folder_name(src)
                    if hasattr(ops, "direct_media_folder_name")
                    else bc.out_name("", raw_stem)
                )
                if direct.get("media_kind") == "audio":
                    return ResolvedMedia(
                        kind="url",
                        source=str(src),
                        name=name,
                        media_kind="audio",
                        high_urls=[final_url],
                        high_headers=direct.get("headers") or "",
                        probe_ext=direct.get("ext") or "mp3",
                        raw={"direct": direct},
                    )
                bc.require_ffmpeg(need_ffprobe=True)
                d_hdrs = direct.get("headers") or ""
                dur = float(ops.stream_duration(final_url, d_hdrs, 0.0) or 0.0)
                w, h = int(direct.get("width") or 0), int(direct.get("height") or 0)
                q_label = f"{w}x{h}" if (w and h) else (direct.get("ext") or "mp4")
                return ResolvedMedia(
                    kind="url",
                    source=str(src),
                    name=name,
                    media_kind="video",
                    duration=dur,
                    width=w,
                    height=h,
                    low_urls=[final_url],
                    high_urls=[final_url],
                    low_headers=d_hdrs,
                    high_headers=d_hdrs,
                    low_q=q_label,
                    high_q=q_label,
                    codec=str(direct.get("codec") or ""),
                    probe_ext=str(direct.get("ext") or "mp4"),
                    same_stream=True,
                    prefer_single_high=bool(direct.get("prefer_single_high")),
                    raw={"direct": direct},
                    meta_field="url_stream",
                    meta_summary={
                        "direct_http": True,
                        "low_q": q_label,
                        "high_q": q_label,
                        "width": w,
                        "height": h,
                        "accept_ranges": bool(direct.get("accept_ranges")),
                        "prefer_single_high": bool(direct.get("prefer_single_high")),
                        "same_stream": True,
                    },
                )

        bc.require_ffmpeg(need_ffprobe=True)
        if isinstance(url_meta, dict):
            raw_url_meta = url_meta
        elif for_spot or for_range or not name_override:
            raw_url_meta = ops.ytdlp_meta(src)
        else:
            raw_url_meta = {}
        name = name_override or ops.url_folder_name(src, raw_url_meta)
        url_stream = ops.ytdlp_pick_streams(raw_url_meta)
        dur = float((url_stream or {}).get("duration") or raw_url_meta.get("duration") or 0.0)
        return ResolvedMedia(
            kind="url",
            source=str(src),
            name=name,
            media_kind="video",
            duration=dur,
            width=int((url_stream or {}).get("width") or 0),
            height=int((url_stream or {}).get("height") or 0),
            low_urls=[url_stream["low_url"]] if url_stream else [],
            high_urls=[url_stream["high_url"]] if url_stream else [],
            low_headers=(url_stream.get("low_headers") or "") if url_stream else "",
            high_headers=(url_stream.get("high_headers") or "") if url_stream else "",
            low_q=(url_stream.get("low_q") or "") if url_stream else "",
            high_q=(url_stream.get("high_q") or "") if url_stream else "",
            probe_ext=(url_stream.get("low_ext") or "mkv") if url_stream else "mkv",
            same_stream=bool(url_stream.get("same_stream")) if url_stream else False,
            prefer_single_high=bool(url_stream.get("prefer_single_high")) if url_stream else False,
            raw={"url_meta": raw_url_meta, "url_stream": url_stream},
            meta_field="url_stream" if url_stream else "",
            meta_summary={
                k: url_stream[k]
                for k in ("low_q", "high_q", "width", "height", "prefer_single_high", "same_stream")
            } if url_stream else None,
        )

    bc.require_ffmpeg(need_ffprobe=True)
    lp = Path(src)
    if not lp.exists():
        msg = f"视频源不存在或无法回查原链: {src}" if for_range else f"文件不存在: {src}"
        raise RuntimeError(msg)
    name = name_override or bc.out_name("", lp.stem)
    pm = ops.probe(lp) or {}
    dur = float(pm.get("duration") or 0.0)
    is_audio_only = bool(pm.get("media_kind") == "audio" or (pm.get("has_video") is False and dur > 0))
    if not for_spot and not for_range and not dur:
        raise RuntimeError(f"读不出视频元数据: {lp}")
    return ResolvedMedia(
        kind="local",
        source=str(src),
        name=name,
        media_kind="audio" if is_audio_only else "video",
        duration=dur,
        width=int(pm.get("width") or 0),
        height=int(pm.get("height") or 0),
        fps=float(pm.get("fps") or 0.0),
        local_path=lp,
        raw={"probe": pm},
    )


def load_cached_frames_result(archive_dir: Path, media: ResolvedMedia, log_fn=None) -> dict:
    """Load cached frames/sheets metadata when bc.frames_done(archive_dir) already succeeded."""
    label = "图文画面" if media.media_kind == "images" else "画面帧"
    if log_fn:
        log_fn(f"      [跳过] 已有{label}: {archive_dir}（--force 重跑）")
    prev_frames, prev_sheets, prev_layout = [], [], {}
    prev_strips, prev_det = [], None
    prev_scout_mode, prev_warnings = None, []
    fallback_meta = {
        "width": media.width,
        "height": media.height,
        "fps": media.fps,
        "duration": round(float(media.duration or 0.0), 3),
    }
    meta = fallback_meta
    prev_meta = archive_dir / "meta.json"
    if prev_meta.exists():
        try:
            j = json.loads(prev_meta.read_text(encoding="utf-8"))
            prev_frames = bc.normalize_frames(j.get("frames"), representative_only=True)
            prev_sheets = j.get("contact_sheets") or []
            prev_layout = j.get("sheet_layout") or {}
            prev_strips = j.get("subtitle_strips") or []
            prev_det = j.get("hard_sub_detection")
            prev_scout_mode = j.get("scout_mode")
            prev_warnings = bc.normalize_warnings(j.get("warnings"))
            if media.kind == "url" and isinstance(j.get("probe"), dict):
                meta = j["probe"]
        except Exception as e:
            if log_fn:
                log_fn(f"      跳过时读旧 meta 失败: {e}")
    res = {
        "meta": meta,
        "name": media.name,
        "points": [],
        "frames": prev_frames,
        "contact_sheets": prev_sheets,
        "sheet_layout": prev_layout,
        "subtitle_strips": prev_strips,
        "hard_sub_detection": prev_det,
        "scout_mode": prev_scout_mode,
        "warnings": prev_warnings,
        "skipped": True,
    }
    if media.media_kind == "images":
        res["media_kind"] = "images"
        res["video_kind"] = "图文笔记"
    elif media.kind == "douyin":
        res["media_kind"] = "video"
    return res


def _download_probe_by_kind(media: ResolvedMedia, url_or_urls, dst: Path, timeout: int, ops) -> Path:
    if media.kind == "bilibili":
        return ops.bili_download_probe(url_or_urls, dst, timeout=timeout)
    if media.kind == "douyin":
        return ops.douyin_download_probe(url_or_urls, dst, timeout=timeout)
    u = url_or_urls[0] if isinstance(url_or_urls, list) else url_or_urls
    headers = media.high_headers if (media.prefer_single_high and media.high_urls and u == media.high_urls[0]) else media.low_headers
    return ops.ytdlp_download_probe(u, dst, headers=headers, timeout=timeout)


def acquire_probe_file(media: ResolvedMedia, tmpdir: Path, ops, *, dry: bool = False):
    """Obtain local probe video file & metadata for scene change scanning."""
    if media.kind == "local":
        return media.local_path, dict(media.raw.get("probe") or {})

    meta = {
        "width": media.width,
        "height": media.height,
        "fps": media.fps,
        "duration": round(float(media.duration or 0.0), 3),
    }

    if media.kind == "url":
        probe_file = None
        if media.low_urls or media.high_urls:
            use_high = bool(media.prefer_single_high and not dry and media.high_urls)
            target_u = media.high_urls[0] if use_high else media.low_urls[0]
            ext_tag = _ext_from_url(target_u, media.probe_ext or "mkv")
            url_timeout = ops.effective_probe_timeout(media.duration)
            try:
                if use_high:
                    ops.log(f"[1/4] 外链：探路+取帧合并直拉（{media.high_q}，免逐帧 seek）...")
                else:
                    ops.log(f"[1/4] 外链：下探路流（{media.low_q} 整段）...")
                t0 = ops.time.time()
                probe_file = _download_probe_by_kind(media, target_u, tmpdir / f"probe.{ext_tag}", url_timeout, ops)
                size_mb = probe_file.stat().st_size / 1024 / 1024
                tag = "直拉流" if use_high else "探路流"
                ops.log(f"      {tag} {size_mb:.1f}MB，用时 {ops.time.time() - t0:.1f}s")
            except Exception as e:
                ops.log(f"      [回退] 外链直链探路失败（{e}），改用 yt-dlp 下载探路...")
                media.low_urls = []
                media.high_urls = []
                media.meta_field = ""
                media.meta_summary = None
                probe_file = None
        if probe_file is None:
            ops.log("[1/4] 下载探路流（最低清晰度）...")
            probe_file = ops.fetch_url(media.source, tmpdir, "low")
        meta = ops.probe(probe_file)
        if not meta or not meta.get("duration"):
            raise RuntimeError(f"读不出视频元数据: {probe_file}")
        if not media.duration:
            media.duration = float(meta.get("duration") or 0.0)
        return probe_file, meta

    dl_timeout = ops.effective_probe_timeout(media.duration)
    use_high = bool(media.prefer_single_high and not dry and media.high_urls)
    urls = media.high_urls if use_high else media.low_urls
    if use_high:
        ops.log(f"      探路+取帧合并直拉（{media.high_q}，免逐帧 seek）...")
    else:
        ops.log(f"      下探路流（{media.low_q} 整段）...")
    t0 = ops.time.time()
    probe_file = _download_probe_by_kind(media, urls, tmpdir / f"probe.{media.probe_ext}", dl_timeout, ops)
    size_mb = probe_file.stat().st_size / 1024 / 1024
    tag = "直拉流" if use_high else "探路流"
    ops.log(f"      {tag} {size_mb:.1f}MB，用时 {ops.time.time() - t0:.1f}s")
    return probe_file, meta


def ensure_local_high_if_needed(media: ResolvedMedia, tmpdir: Path, ops) -> None:
    """Download high-res local file when external URL has no direct HTTP streams."""
    if media.kind == "url" and not media.high_urls and not media.local_path:
        ops.log("[1/2] 下载高清流用于定点抽帧...")
        lp = ops.fetch_url(media.source, tmpdir, "high")
        media.local_path = lp
        pm = ops.probe(lp) or {}
        if pm.get("duration"):
            media.duration = float(pm["duration"])


def grab_media_frames(
    media: ResolvedMedia,
    points,
    frames_dir: Path,
    probe_file,
    tmpdir: Path,
    ops,
    *,
    gap: float = 0.5,
    reuse_existing: bool = True,
    verbose: bool = True,
):
    """Unified frame extraction across local, single-stream fast-path, remote Range, and yt-dlp fallback."""
    if media.local_path is not None:
        return ops.grab_frames(points, frames_dir, src_path=media.local_path, reuse_existing=reuse_existing)

    if (media.prefer_single_high or media.same_stream) and probe_file is not None:
        if verbose:
            ops.log(f"[4/4] 直接从本地已拉取的高清流截帧（{media.high_q}，零额外流量）...")
        return ops.grab_frames(points, frames_dir, src_path=probe_file, reuse_existing=reuse_existing)

    if media.high_urls:
        if verbose:
            tail = "外链直链逐个 seek" if media.kind == "url" else "流逐个 seek"
            ops.log(f"[4/4] 按需取帧（对着 {media.high_q} {tail}，不下载整段）...")
        frames = ops.grab_frames(
            points,
            frames_dir,
            stream_url=media.high_urls[0],
            backup_urls=media.high_urls[1:],
            headers=media.high_headers,
            gap=gap,
            reuse_existing=reuse_existing,
        )
        if not frames and points and media.kind == "url" and tmpdir is not None:
            ops.log("      [回退] 外链远程 Range 取帧失败，改为 yt-dlp 下载高清流本地截帧...")
            full_file = ops.fetch_url(media.source, tmpdir, "high")
            media.local_path = full_file
            frames = ops.grab_frames(points, frames_dir, src_path=full_file, reuse_existing=reuse_existing)
        return frames

    if media.kind == "url" and tmpdir is not None:
        if verbose:
            ops.log("[4/4] 下载高清流用于取帧...")
        full_file = ops.fetch_url(media.source, tmpdir, "high")
        media.local_path = full_file
        return ops.grab_frames(points, frames_dir, src_path=full_file, reuse_existing=reuse_existing)

    return ops.grab_frames(points, frames_dir, src_path=probe_file, reuse_existing=reuse_existing)
