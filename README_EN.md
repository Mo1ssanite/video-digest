<div align="center">

# video-digest

[中文](README.md) | English

Lightweight video-reading Agent Skill & CLI for AI Agents — turn Bilibili, Douyin, YouTube, or local videos into structured transcripts, selective keyframes, and adaptive contact sheets without desktop client lock-in.

[![CI](https://github.com/Mo1ssanite/video-digest/actions/workflows/ci.yml/badge.svg)](https://github.com/Mo1ssanite/video-digest/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![Platforms](https://img.shields.io/badge/Platforms-Bilibili%20%7C%20Douyin%20%7C%20YouTube%20%7C%20Local-FB7299?style=flat-square)
![Agent Skill](https://img.shields.io/badge/Agent%20Skill-SKILL.md-black?style=flat-square)
![License](https://img.shields.io/badge/License-MIT-green?style=flat-square)

[Key Highlights](#key-highlights) · [Output Preview](#output-preview) · [Supported Sources](#supported-sources) · [Benchmarks](#benchmarks) · [Quick Start](#quick-start) · [How It Works](#how-it-works) · [CLI Reference](#cli-reference)

</div>

> [!TIP]
> **For AI Agents**: Ask your agent to install using `https://raw.githubusercontent.com/Mo1ssanite/video-digest/main/docs/install.md` (index: [llms.txt](llms.txt)), or follow the 5 steps in [Agent Setup Guide](#for-agents). For day-to-day video reading workflows, follow [SKILL.md](SKILL.md).

---

## Key Highlights

> [!NOTE]
> Pulling full 1080p/4K streams or running local Whisper/OCR on every video quickly saturates laptop bandwidth and GPU memory. `video-digest` separates **low-res change probing** from **on-demand HTTP Range keyframe seeking**, keeps local ASR optional, and packs keyframes into compact contact sheets to minimize multimodal token usage.

| Aspect | Mechanism | Practical Benefit |
| :--- | :--- | :--- |
| **Low-Bandwidth Dual Stream** | Shared across Bilibili, Douyin & YouTube/`yt-dlp` HTTP streams: scans a low-res probe (`360p/540p`), then fetches `1080p` keyframes via HTTP Range; short clips or low-bitrate talks (cost-modeled up to `45 MB`) pull a single stream once | Avoids full 1080p/4K pulls on long talks while eliminating slow Range seeks on mid-length lectures |
| **Minimal Local Footprint** | Prioritizes platform subtitles and burned-in subtitle crops without local Whisper or OCR by default; requires only `ffmpeg` and 3 lightweight Python packages (`numpy`, `Pillow`, `qrcode`), plus `--doctor` diagnostics | No GPU/VRAM overhead, zero heavy ML downloads by default (`--whisper` stays opt-in) |
| **Token-Efficient Keyframes & Drill-Down** | 8×8 grid diff (portrait `144×256` / landscape `256×144`) + visual cue boost + fade-avoiding chapter anchors + protected `?t=`/anchor dedupe + `>= 3 min` round-robin + `4×4` local-block guard; `--json` exposes `sections` (`Lx–Ly` + sheet) and `--range` drill-down | Prevents montage intros from starving lecture slides and protects key transitions from dedupe/budget pruning |
| **Cross-Checking AI Subtitles** | Zero-OCR edge-diff detector renders `<= 3` hard-subtitle strip sheets at zero extra network cost (auto-skipped when absent); `--find --crop bottom` zooms into suspicious terms | Catches homophone errors, commands, and numbers without sending dozens of full-resolution images |
| **Share-Text Parsing & Cross-Agent** | Accepts raw Bilibili/Douyin share text; recognizes `?t=` focus timestamps, Bilibili multi-part/collections, description & comment timelines, danmaku peaks, incremental cache upgrades, direct HTTP media, audio-only fallback, and YouTube playlists | Pure `SKILL.md` + CLI — no screen recording permission or specific IDE required |

---

## Output Preview

A typical archive pairs an adaptive timestamped contact sheet (`sheets/sheet_01.jpg`) with optional hard-subtitle strips (`sheets/sub_strip_01.jpg`) and a structured `index.md`:

![video-digest output preview](docs/assets/preview-output.png)

---

## Supported Sources

| Source | Out-of-the-Box Capabilities | Optional Enhancements |
| :--- | :--- | :--- |
| **Bilibili** (URL / `b23.tv` / share text / `?p=N` / collections) | Login-free probing, `?t=` focus frames, multi-part & collection TOC (`--list-pages`), official/description/comment timelines, danmaku spikes (`--no-danmaku` to skip), official AI summary, pinned/top comments | Scan QR login once (`bili_login.py`) for AI subtitles & `1080p` (rerunning an archive upgrades missing subs without re-extracting frames) |
| **Douyin** (share text / `v.douyin.com` / video / image post) | Login-free stdlib resolver: concurrent probing, single-stream short-clip fast path, description timelines, ffmpeg-free contact sheets for image posts | `--whisper` for local ASR when no captions exist |
| **YouTube, Playlists & Direct HTTP** (`yt-dlp` optional) | Direct `.mp4`/`.mp3` HTTP Range probing without `yt-dlp`; prefers manual captions over auto-translate, preserves original language, extracts chapters/description timelines & playlists, dual-stream Range | Explicit `--cookies-from-browser`/`--cookies`/`--proxy` (never reads browser cookies by default) & `--whisper` fallback |
| **Local Video & Audio** (`.mp4`, `.mkv`, `.mp3`, etc.) | Auto-discovers sidecar (`.srt`/`.vtt`/`.ass`) and embedded text soft subtitles; block-diff keyframe extraction, contact sheets, strips; audio-only inputs skip frames cleanly (`media_kind: "audio"`) | `--whisper` local transcription with timestamps |

---

## Benchmarks

Measured on a standard residential broadband connection (reproducible locally via `python scripts/smoke_local.py`):

| Scenario | Stream Strategy | Output | Elapsed |
| :--- | :--- | :--- | ---: |
| **12s Local Synthetic Hard-Sub Clip** | Local decode + edge-diff strips | `4` frames / `1` contact sheet + `1` strip (`0` warnings) | `1.22s` |
| **6s Local Synthetic Audio Clip** | Local probe (auto-skip frames) | `0` frames / `media_kind: "audio"` (`0` warnings) | `0.29s` |
| **11s Bilibili Short Video** (no captions) | Single-stream `1.5 MB` (`wbi/v2` early stop) | `3` frames / `1` contact sheet (`0` warnings) | `5.33s` |
| **24.1m Bilibili Long Video** (AI captions) | `360p` probe `22.7 MB` + `1080p` Range seeks + nav table | `54` frames / `6` sheets + `3` strips + `7,812` chars (`0` warnings) | `154.91s` |
| **24.1m `--range 10:00-12:00` Drill-Down** | Remote Range rescan; reused `6` frames + grabbed `11` | `2` isolated range sheets + excerpt | `33.89s` |
| **6.6s Douyin 4K Portrait Clip** | Skipped `51.5 MB` source; single `1080p` `2.8 MB` pull | `4` frames / `1` `2×2` contact sheet | `5.3s` |
| **535.7s Douyin Landscape Tutorial** | Single `720p` `31.4 MB` pull + zero-bandwidth strips | `39` frames / `5` sheets + `3` strips (`48` cues) | `41.9s` |

---

## Quick Start

Works with **OpenHanako**, **Claude Code**, **Cursor**, **Codex**, **Antigravity**, **DSH**, or any shell-capable agent supporting `SKILL.md`.

### Option 1: Install via CLI

```bash
# Install via Skills CLI
npx skills add Mo1ssanite/video-digest

# Or clone manually into your skills directory
git clone https://github.com/Mo1ssanite/video-digest.git
cd video-digest
pip install -r requirements.txt

# Optional: register CLI entry points (video-digest / video-scene-frames / bili-login)
pip install -e .
```

Runtime dependency: `ffmpeg` and `ffprobe` on `PATH` (not required for Douyin image-only posts or `--no-frames` / `--list-pages`):

| OS | Install Command |
| :--- | :--- |
| **Windows** | `winget install Gyan.FFmpeg` |
| **macOS** | `brew install ffmpeg` |
| **Ubuntu / Debian** | `sudo apt install ffmpeg` |

<a id="for-agents"></a>
### Option 2: Instructions for AI Agents

When a user asks you to install `https://github.com/Mo1ssanite/video-digest`:

1. Install the skill via `npx skills add Mo1ssanite/video-digest` (or `git clone` into `~/.agents/skills/video-digest`, avoiding Windows junctions if host discovery skips them).
2. Run `pip install -r requirements.txt` (`numpy`, `Pillow`, `qrcode`). Do **not** install `faster-whisper` or `yt-dlp` unless requested for local ASR or YouTube/external sites.
3. Run `python scripts/video_digest.py --doctor --json` to verify Python dependencies and `ffmpeg`/`ffprobe`; if `ffmpeg` is missing, ask before installing via the OS command above.
4. Run `python -m unittest discover -s tests` to verify all offline unit tests pass. **Never print or echo cookies/secrets**.
5. Tell the user public Bilibili, Douyin, and local videos work out of the box; only offer Bilibili QR login (`python scripts/bili_login.py --start --json`) if they want Bilibili AI subtitles and `1080p` streams.

---

## How It Works

```text
video-digest-out/
└── <video_id>_<title>/
    ├── index.md    # Metadata + TOC/chapters/comments + Lx–Ly nav + aligned transcript
    ├── meta.json   # Timestamps, stream details, sheet layout, frame records
    ├── frames/     # Full-res representative frames (f00015.33s.jpg / img_01.jpg)
    ├── sheets/     # Adaptive grid contact sheets & hard-sub strips (sheet_01.jpg, sub_strip_01.jpg)
    └── crops/      # On-demand zoomed crops created only via --find or --at --crop
```

---

## CLI Reference

```bash
# Diagnostics & multi-part episode listing
python scripts/video_digest.py --doctor --json
python scripts/video_digest.py "https://www.bilibili.com/video/BV1xx411c7mD" --list-pages --json

# Full archive (Bilibili / Douyin / YouTube / Local)
python scripts/video_digest.py "https://www.bilibili.com/video/BV1xx411c7mD?p=2" --json
python scripts/video_digest.py "https://v.douyin.com/Example123/" --json
python scripts/video_digest.py "https://www.youtube.com/watch?v=ExampleID" --json
python scripts/video_digest.py "./demo.mp4" --json

# Visual-only extraction, subtitle term lookup, and remote interval drill-down
python scripts/video_scene_frames.py "./video-digest-out/BV1xx_Title" --find "term1,term2" --crop bottom --json
python scripts/video_scene_frames.py "./video-digest-out/BV1xx_Long" --range "35:00-55:00" --json
python scripts/video_scene_frames.py "https://www.youtube.com/watch?v=ExampleID" --at "02:40,165.5" --pad 1.5 --crop bottom --json
```

| Flag | Script | Description |
| :--- | :--- | :--- |
| `--doctor` | `video_digest.py` | Read-only offline environment check (`ffmpeg`, Python deps, optional tools, local credential status without exposing secrets) |
| `--list-pages` | `video_digest.py` | Fetch Bilibili multi-part/collection or external playlist TOC (auto-triggered for pure collection/playlist URLs) |
| `--no-danmaku` | `video_digest.py` | Skip Bilibili public danmaku peak detection |
| `--max-frames` | Both | Keyframe cap (auto-scales: 8–18 for ≤60s, 40/60 for 1–20m, 54/72/90 for 20m+) |
| `--range "35:00-55:00"` | `video_scene_frames.py` | Remote HTTP Range drill-down on an interval without re-downloading full video or overwriting `meta.json` |
| `--find "term1,term2"` | `video_scene_frames.py` | Punctuation-insensitive lookup across archived subtitles (falls back to chapters/description/comment timelines); spreads hits across the video (`--max-hits`), returns `total_hits` & context, and auto-strips wide `--crop bottom` hits at ≥2 frames |
| `--max-hits` | `video_scene_frames.py` | Maximum distributed hits per keyword for `--find` (default `3`) |
| `--at "02:40,165.5"` | `video_scene_frames.py` | Extract exact full-res frames at given timestamps (pairs with `--pad`, `--crop`, and auto contact sheet at ≥4 frames; vertical strips for wide crops like `bottom`) |
| `--sheet auto\|on\|off` / `--no-sheet` | `video_scene_frames.py` | Control isolated contact sheet generation for `--at` and `--find` |
| `--cookies-from-browser` / `--cookies` / `--proxy` | Both | Explicitly pass browser cookies, `cookies.txt`, or proxy for `yt-dlp`/external URLs (or via `VIDEO_DIGEST_YTDLP_*` / `VIDEO_DIGEST_PROXY`; never reads browser cookies implicitly) |
| `--subtitle-strip auto\|on\|off` | Both | Generate `<= 3` hard-subtitle strip sheets (`video_digest.py` defaults to `auto`) |
| `--whisper` | `video_digest.py` | Optional local speech-to-text via `faster-whisper` when no platform subtitles exist |
| `--json` | Both | Send progress logs to `stderr` and emit single-line JSON to `stdout` (includes `schema_version: "1.0"`, normalized `warnings[]`, and `scout_mode`) |

---

## Platform Status & FAQ

| Platform | Status | Login-Free Capabilities | Notes & Fallbacks |
| :--- | :--- | :--- | :--- |
| **Bilibili** | Stable | Metadata, multi-part/collections, timelines, public subs, danmaku spikes, keyframes | AI subtitles and reliable `1080p` usually need QR login; mismatched `ai-zh` tracks or `-352` are dropped and reported in `warnings` |
| **Douyin** | Working | Stdlib resolver for videos and ffmpeg-free image posts | Share-page changes or risk limits may trigger `yt-dlp` fallback |
| **YouTube / External** | Optional (`yt-dlp`) | Direct HTTP media works without `yt-dlp`; chapters, playlists, manual-first captions with `yt-dlp` | Supports explicit `--cookies-from-browser`/`--cookies`/`--proxy` when gated |
| **Local Video / Audio** | Stable | Sidecar `.srt`/`.vtt`/`.ass` & embedded text subs; audio-only inputs skip frame extraction | Opt-in `--whisper` when no captions exist |

- **Does it require an API key or desktop app?** No — your host multimodal agent reads the generated `index.md`, contact sheets, and frames directly.
- **Is `ffmpeg` required?** Yes for video keyframe extraction (only Douyin image-only posts, `--no-frames`, and `--list-pages` skip it).

---

## Boundaries & License

- **Source Attribution**: `index.md` separates primary materials (metadata, captions, frames), deterministic processing (sections, grids), and platform AI summaries so downstream reasoning preserves provenance.
- **Compliance**: Bilibili and Douyin adapters access publicly visible data only and do not bypass login gates, private permissions, or CAPTCHAs.
- **Local Live Regression**: Run `python scripts/smoke_local.py --skip-long` (or full suite) locally before releases; kept out of GitHub CI to avoid datacenter IP rate limits.
- **Changelog**: [CHANGELOG.md](CHANGELOG.md)
- License: [MIT](LICENSE)
