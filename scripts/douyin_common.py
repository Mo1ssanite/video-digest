# -*- coding: utf-8 -*-
"""
Cookie-free Douyin (抖音) resolver and stream prober for video-digest.
Uses only Python stdlib + existing Pillow dependency (zero extra dependencies):
- Recognizes share text, v.douyin.com short links, video/note/slides URLs, and modal_id links
- Fetches iesdouyin share page with automatic ttwid cookie handoff and gzip decompression
- Parses video metadata, chapters, interaction stats, and multi-image note URLs
- Probes MP4 tkhd/stsd headers via 64KB HTTP Range requests to pair low-res probe + 1080p capture
"""
from concurrent.futures import ThreadPoolExecutor
import gzip
import json
from pathlib import Path
import re
import struct
import urllib.error
import urllib.parse
import urllib.request

import bili_common as bc

MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1"
)
REFERER = "https://www.douyin.com/"

_DOUYIN_URL_RE = re.compile(
    r"https?://(?:"
    r"v\.douyin\.com/[A-Za-z0-9_-]+/?|"
    r"(?:www\.|m\.)?(?:ies)?douyin\.com/(?:share/)?(?:video|note|slides)/\d+|"
    r"(?:www\.)?douyin\.com/[^?#\s]*\?(?:[^#\s]*&)?modal_id=\d+"
    r")",
    re.I,
)
_AWEME_PATH_RE = re.compile(r"/(?:share/)?(?:video|note|slides)/(\d+)", re.I)
_MODAL_ID_RE = re.compile(r"[?&]modal_id=(\d+)", re.I)
_ROUTER_DATA_RE = re.compile(r"window\._ROUTER_DATA\s*=\s*(\{.*?\})\s*</script>", re.S)

_CODEC_NAMES = {
    b"avc1": "h264",
    b"avc3": "h264",
    b"hvc1": "h265",
    b"hev1": "h265",
    b"av01": "av1",
    b"vp09": "vp9",
}


class DouyinError(bc.BiliError):
    """Error raised when Douyin metadata or media streams cannot be resolved."""

    def __init__(self, message: str, permanent: bool = False):
        super().__init__(message)
        self.permanent = bool(permanent)


def ff_headers() -> str:
    """CRLF-separated HTTP headers string for ffmpeg -headers."""
    return f"Referer: {REFERER}\r\nUser-Agent: {MOBILE_UA}\r\n"


def is_douyin(s) -> bool:
    """Return True if raw share text or URL points to a supported Douyin work."""
    clean = bc.extract_source(str(s or ""))
    return bool(_DOUYIN_URL_RE.search(clean))


def extract_aweme_id_from_url(url: str) -> str:
    """Extract numeric aweme_id from resolved Douyin URL path or modal_id query parameter."""
    s = str(url or "").strip()
    m = _AWEME_PATH_RE.search(s) or _MODAL_ID_RE.search(s)
    return m.group(1) if m else ""


def _read_response_bytes(resp) -> bytes:
    raw = resp.read()
    enc = (resp.headers.get("Content-Encoding") or "").lower()
    if "gzip" in enc or raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return raw


def resolve_aweme_id(src: str, timeout: int = 15) -> str:
    """Resolve aweme_id from share text, bare numeric ID, full URL, or v.douyin.com short link."""
    raw = str(src or "").strip()
    if re.fullmatch(r"\d{10,}", raw):
        return raw

    clean = bc.extract_source(raw)
    aid = extract_aweme_id_from_url(clean)
    if aid:
        return aid

    if not bc.is_url(clean):
        raise DouyinError(f"无法从抖音链接中识别作品 ID: {src}")

    req = urllib.request.Request(
        clean,
        headers={
            "User-Agent": MOBILE_UA,
            "Referer": REFERER,
            "Accept-Language": "zh-CN,zh;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            final_url = resp.geturl() or clean
    except Exception as e:
        raise DouyinError(f"展开抖音短链失败: {str(e)[:120]}") from e

    aid = extract_aweme_id_from_url(final_url)
    if not aid:
        raise DouyinError(f"无法从抖音链接中识别作品 ID: {final_url}")
    return aid


def _extract_router_data(html: str) -> dict:
    m = _ROUTER_DATA_RE.search(html or "")
    if m:
        try:
            data = json.loads(m.group(1))
            if isinstance(data, dict):
                return data
        except Exception:
            pass

    marker = re.search(r"window\._ROUTER_DATA\s*=", html or "")
    if not marker:
        return {}
    start = html.find("{", marker.end())
    if start < 0:
        return {}
    try:
        data, _ = json.JSONDecoder().raw_decode(html, start)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _find_video_info_res(data: dict):
    loader = (data or {}).get("loaderData")
    if not isinstance(loader, dict):
        return None
    for val in loader.values():
        if isinstance(val, dict) and isinstance(val.get("videoInfoRes"), dict):
            return val["videoInfoRes"]
    return None


def _merge_set_cookies(cookies: dict, headers) -> None:
    if not headers:
        return
    raw_list = []
    if hasattr(headers, "get_all"):
        raw_list = headers.get_all("Set-Cookie") or []
    elif hasattr(headers, "get"):
        val = headers.get("Set-Cookie")
        if val:
            raw_list = [val]
    for sc in raw_list:
        pair = str(sc).split(";", 1)[0].strip()
        if "=" in pair:
            k, v = pair.split("=", 1)
            k = k.strip()
            if k:
                cookies[k] = v.strip()


def fetch_douyin_item(src_or_id: str, retries: int = 3, timeout: int = 15):
    """
    Fetch item dict from iesdouyin share page without user login cookies.
    Explicitly merges Set-Cookie (notably ttwid) across retries alongside gfkadpd.
    Returns (aweme_id, item_dict).
    """
    aweme_id = resolve_aweme_id(src_or_id, timeout=timeout)
    page_url = f"https://www.iesdouyin.com/share/video/{aweme_id}/"
    cookies = {"gfkadpd": "1243,16720"}
    last_res = None
    last_err = ""

    for attempt in range(max(1, int(retries))):
        cookie_hdr = "; ".join(f"{k}={v}" for k, v in cookies.items() if v)
        req = urllib.request.Request(
            page_url,
            headers={
                "User-Agent": MOBILE_UA,
                "Referer": REFERER,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9",
                "Accept-Encoding": "gzip",
                "Cookie": cookie_hdr,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                _merge_set_cookies(cookies, resp.headers)
                html = _read_response_bytes(resp).decode("utf-8", errors="replace")
        except Exception as e:
            last_err = str(e)[:120]
            continue

        data = _extract_router_data(html)
        res = _find_video_info_res(data)
        if not res:
            continue
        last_res = res
        items = res.get("item_list") or []
        if items and isinstance(items[0], dict):
            return aweme_id, items[0]

        fl = res.get("filter_list") or []
        if fl and isinstance(fl[0], dict):
            reason = str(fl[0].get("detail_msg") or fl[0].get("filter_reason") or "").strip()
            msg = f"抖音未返回作品数据：{reason}" if reason else "抖音未返回作品数据（可能已删除或设为私密）"
            raise DouyinError(msg, permanent=True)

    if last_res is not None:
        raise DouyinError("抖音未返回作品数据（可能已删除或设为私密）", permanent=True)
    detail = f"（{last_err}）" if last_err else "（可能页面结构变化或触发访问限制）"
    raise DouyinError(f"抖音分享页未返回作品数据{detail}", permanent=False)


def _pick_image_urls(img: dict):
    urls = [str(u).strip() for u in (img.get("url_list") or []) if str(u or "").strip()]
    if not urls:
        return "", []
    # Prefer JPEG/PNG/WEBP over HEIC so Pillow & visual models open without extra codecs
    preferred = [
        u for u in urls
        if not re.search(r"\.(?:heic|heif)(?:$|\?)", u, re.I)
    ]
    pool = preferred or urls
    non_webp = [u for u in pool if re.search(r"\.(?:jpe?g|png)(?:$|\?)", u, re.I)]
    main_url = non_webp[-1] if non_webp else pool[-1]
    backups = [u for u in reversed(pool) if u != main_url] + [u for u in urls if u != main_url and u not in pool]
    # Deduplicate keeping order
    seen = set()
    uniq_backups = []
    for u in backups:
        if u not in seen:
            seen.add(u)
            uniq_backups.append(u)
    return main_url, uniq_backups


def parse_douyin_item(aweme_id: str, item: dict) -> dict:
    """Normalize a Douyin item dict into metadata, chapters, image list, or video stream pointers."""
    item = item if isinstance(item, dict) else {}
    real_id = str(item.get("aweme_id") or aweme_id or "").strip()
    desc = str(item.get("desc") or "").strip()
    first_line = next((ln.strip() for ln in desc.splitlines() if ln.strip()), "")
    title = first_line[:80] if first_line else f"抖音_{real_id}"
    author = str(((item.get("author") or {}).get("nickname")) or "").strip()
    stats_raw = item.get("statistics") or {}
    stats = {
        "likes": int(stats_raw.get("digg_count") or 0),
        "comments": int(stats_raw.get("comment_count") or 0),
        "collects": int(stats_raw.get("collect_count") or 0),
        "shares": int(stats_raw.get("share_count") or 0),
    }

    video = item.get("video") if isinstance(item.get("video"), dict) else {}
    dur_ms = float(video.get("duration") or item.get("duration") or 0)
    duration = round(dur_ms / 1000.0, 3) if dur_ms > 0 else 0.0

    chapters = []
    for ch in (item.get("chapter_list") or []):
        if not isinstance(ch, dict):
            continue
        ts_raw = ch.get("timestamp")
        if ts_raw is None:
            ts_raw = ch.get("start_time")
        try:
            ts_val = float(ts_raw or 0.0)
        except Exception:
            ts_val = 0.0
        if duration > 0 and ts_val > max(duration * 2.0, 1000.0):
            ts_val = ts_val / 1000.0
        ch_title = str(ch.get("desc") or ch.get("title") or "").strip() or "章节"
        chapters.append({"from": round(max(0.0, ts_val), 2), "title": ch_title})

    raw_images = item.get("images")
    images = []
    if isinstance(raw_images, list) and len(raw_images) > 0:
        for img in raw_images:
            if not isinstance(img, dict):
                continue
            u, backups = _pick_image_urls(img)
            if u:
                images.append({
                    "url": u,
                    "backup_urls": backups,
                    "width": int(img.get("width") or 0),
                    "height": int(img.get("height") or 0),
                })

    if images:
        return {
            "aweme_id": real_id,
            "media_kind": "images",
            "title": title,
            "desc": desc,
            "author": author,
            "create_time": int(item.get("create_time") or 0),
            "duration": 0.0,
            "width": images[0].get("width") or 0,
            "height": images[0].get("height") or 0,
            "stats": stats,
            "chapters": chapters,
            "images": images,
            "video_uri": "",
            "fallback_play_urls": [],
            "url": f"https://www.douyin.com/note/{real_id}",
        }

    play_addr = video.get("play_addr") if isinstance(video.get("play_addr"), dict) else {}
    video_uri = str(play_addr.get("uri") or "").strip()
    seen_fb = set()
    fallback_play_urls = []
    for raw_u in (play_addr.get("url_list") or []):
        s = str(raw_u or "").strip().replace("/playwm/", "/play/")
        if s and s not in seen_fb:
            seen_fb.add(s)
            fallback_play_urls.append(s)

    return {
        "aweme_id": real_id,
        "media_kind": "video",
        "title": title,
        "desc": desc,
        "author": author,
        "create_time": int(item.get("create_time") or 0),
        "duration": duration,
        "width": int(video.get("width") or 0),
        "height": int(video.get("height") or 0),
        "stats": stats,
        "chapters": chapters,
        "images": [],
        "video_uri": video_uri,
        "fallback_play_urls": fallback_play_urls,
        "url": f"https://www.douyin.com/video/{real_id}",
    }


def probe_mp4_header(data: bytes):
    """Parse width, height (respecting tkhd rotation), and codec from the first ~64KB of an MP4."""
    if not data:
        return None, None, None
    width = height = codec = None
    pos = 0
    while True:
        pos = data.find(b"tkhd", pos)
        if pos < 4 or pos + 92 > len(data):
            break
        base = pos - 4
        version = data[base + 8]
        off = base + 8 + 4 + (32 if version == 1 else 20) + 16
        if off + 44 > len(data):
            break
        matrix_a, matrix_b = struct.unpack(">ii", data[off:off + 8])
        w_raw, h_raw = struct.unpack(">II", data[off + 36:off + 44])
        w, h = w_raw >> 16, h_raw >> 16
        if w and h:
            if matrix_a == 0 and matrix_b != 0:
                w, h = h, w
            width, height = w, h
            break
        pos += 4

    pos = 0
    while True:
        pos = data.find(b"stsd", pos)
        if pos < 4 or pos + 20 > len(data):
            break
        codec = _CODEC_NAMES.get(data[pos + 16:pos + 20])
        if codec:
            break
        pos += 4
    return width, height, codec


def _probe_stream_url(url: str, label: str, timeout: int = 10):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": MOBILE_UA,
            "Referer": REFERER,
            "Range": "bytes=0-65535",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if status not in (200, 206):
                return None
            ct = (resp.headers.get("Content-Type") or "").lower()
            if "text/html" in ct:
                return None
            head = resp.read(65536)
            if not head:
                return None
            if (b"ftyp" not in head[:64]) and ("video/" not in ct) and ("octet-stream" not in ct):
                return None
            cr = resp.headers.get("Content-Range") or ""
            m_sz = re.search(r"/(\d+)$", cr)
            if m_sz:
                filesize = int(m_sz.group(1))
            else:
                cl = resp.headers.get("Content-Length") or ""
                filesize = int(cl) if cl.isdigit() else None
            w, h, codec = probe_mp4_header(head)
            final_url = resp.geturl() or url
            return {
                "ratio": label,
                "play_url": url,
                "final_url": final_url,
                "width": w,
                "height": h,
                "codec": codec,
                "filesize": filesize,
            }
    except Exception:
        return None


SINGLE_HIGH_MAX_BYTES = 12 * 1024 * 1024
CLOSE_SIZE_MAX_BYTES = 20 * 1024 * 1024
CLOSE_SIZE_RATIO = 1.4


def probe_douyin_streams(parsed: dict, timeout: int = 6) -> dict:
    """
    Concurrently probe primary 540p + 1080p Douyin ratios (falling back to 720p / play_addr / default
    only when needed) and decide whether single-stream high capture beats probe+seek.
    """
    uri = (parsed or {}).get("video_uri") or ""
    fb_urls = list((parsed or {}).get("fallback_play_urls") or [])
    src_w = int((parsed or {}).get("width") or 0)
    src_h = int((parsed or {}).get("height") or 0)

    candidates = []
    seen_sizes = set()

    def _add_candidate(info):
        if not info:
            return
        sz = info.get("filesize")
        if sz and sz in seen_sizes:
            return
        if sz:
            seen_sizes.add(sz)
        candidates.append(info)

    if uri:
        primary_ratios = ("540p", "1080p")
        primary_urls = [
            (r, f"https://aweme.snssdk.com/aweme/v1/play/?video_id={uri}&ratio={r}&line=0")
            for r in primary_ratios
        ]
        with ThreadPoolExecutor(max_workers=2) as pool:
            futs = [pool.submit(_probe_stream_url, purl, ratio, timeout) for ratio, purl in primary_urls]
            for fut in futs:
                try:
                    _add_candidate(fut.result())
                except Exception:
                    pass

        # Fallback to 720p only if 540p+1080p didn't yield both tiers
        if len(candidates) < 2 and not any(c.get("ratio") == "1080p" for c in candidates):
            purl_720 = f"https://aweme.snssdk.com/aweme/v1/play/?video_id={uri}&ratio=720p&line=0"
            _add_candidate(_probe_stream_url(purl_720, "720p", timeout=timeout))

    if not candidates and fb_urls:
        for idx, fb_u in enumerate(fb_urls):
            _add_candidate(_probe_stream_url(fb_u, f"fallback_{idx}", timeout=timeout))

    if not candidates and uri:
        purl_def = f"https://aweme.snssdk.com/aweme/v1/play/?video_id={uri}&ratio=default&line=0"
        _add_candidate(_probe_stream_url(purl_def, "default", timeout=timeout))

    if not candidates:
        raise DouyinError("无法探测到可用的抖音视频流地址", permanent=False)

    def _short_edge(c):
        w, h = c.get("width") or 0, c.get("height") or 0
        return min(w, h) if (w and h) else 0

    def _area(c):
        w, h = c.get("width") or 0, c.get("height") or 0
        return w * h

    low = min(candidates, key=lambda c: (c.get("filesize") or float("inf"), _area(c)))

    le_1080 = [c for c in candidates if _short_edge(c) <= 1080]
    high_pool = le_1080 or candidates
    high = max(
        high_pool,
        key=lambda c: (
            _area(c),
            1 if c.get("ratio") == "1080p" else 0,
            c.get("filesize") or 0,
        ),
    )

    def _build_failover_urls(primary, others):
        out = []
        seen = set()
        raw = [primary.get("final_url"), primary.get("play_url")]
        for c in others:
            raw.extend([c.get("final_url"), c.get("play_url")])
        raw.extend(fb_urls)
        for u in raw:
            s = str(u or "").strip()
            if s and s not in seen:
                seen.add(s)
                out.append(s)
        return out

    low_urls = _build_failover_urls(low, candidates)
    high_urls = _build_failover_urls(high, sorted(high_pool, key=lambda c: (_area(c), c.get("filesize") or 0), reverse=True))

    hw = int(high.get("width") or src_w or 0)
    hh = int(high.get("height") or src_h or 0)
    lw = int(low.get("width") or 0)
    lh = int(low.get("height") or 0)
    sz_low = low.get("filesize")
    sz_high = high.get("filesize")
    same_stream = bool(
        (sz_low and sz_high and sz_low == sz_high)
        or (low.get("final_url") and high.get("final_url") and low["final_url"] == high["final_url"])
    )
    prefer_single_high = bool(
        same_stream
        or (sz_high and 0 < sz_high <= SINGLE_HIGH_MAX_BYTES)
        or (
            sz_high and sz_low and 0 < sz_high <= CLOSE_SIZE_MAX_BYTES
            and sz_high <= sz_low * CLOSE_SIZE_RATIO
        )
    )

    return {
        "aweme_id": parsed.get("aweme_id") or "",
        "media_kind": "video",
        "title": parsed.get("title") or "",
        "desc": parsed.get("desc") or "",
        "author": parsed.get("author") or "",
        "duration": float(parsed.get("duration") or 0.0),
        "width": hw,
        "height": hh,
        "low_url": low_urls[0],
        "low_urls": low_urls,
        "low_q": f"{lw}x{lh}" if (lw and lh) else str(low.get("ratio") or "low"),
        "high_url": high_urls[0],
        "high_urls": high_urls,
        "high_q": f"{hw}x{hh}" if (hw and hh) else str(high.get("ratio") or "high"),
        "codec": high.get("codec") or low.get("codec") or "",
        "same_stream": same_stream,
        "prefer_single_high": prefer_single_high,
        "filesize_low": sz_low,
        "filesize_high": sz_high,
    }


def download_douyin_images(images: list, frames_dir: Path, timeout: int = 20):
    """Download image-post photos and convert uniformly to JPEG via Pillow (ffmpeg-free)."""
    import io
    from PIL import Image

    frames_dir = Path(frames_dir)
    frames_dir.mkdir(parents=True, exist_ok=True)
    saved = []

    for idx, item in enumerate(images or [], 1):
        urls = [item.get("url")] + list(item.get("backup_urls") or [])
        urls = [u for u in urls if u]
        if not urls:
            continue
        raw_bytes = None
        for u in urls:
            req = urllib.request.Request(
                u,
                headers={"User-Agent": MOBILE_UA, "Referer": REFERER},
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    data = resp.read()
                if data:
                    raw_bytes = data
                    break
            except Exception:
                continue
        if not raw_bytes:
            continue

        out_p = frames_dir / f"img_{idx:02d}.jpg"
        try:
            with Image.open(io.BytesIO(raw_bytes)) as im:
                im.convert("RGB").save(str(out_p), "JPEG", quality=92)
            if out_p.exists() and out_p.stat().st_size > 0:
                saved.append((float(idx), str(out_p)))
        except Exception:
            continue

    if not saved:
        raise DouyinError("抖音图文作品图片下载全部失败", permanent=False)
    return saved
