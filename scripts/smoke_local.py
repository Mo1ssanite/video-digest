# -*- coding: utf-8 -*-
"""
Local live regression & benchmark runner for video-digest.
Intended for on-demand local verification before releases (not run on GitHub CI
to avoid datacenter IP rate-limits on public video platforms).

Usage:
    python scripts/smoke_local.py
    python scripts/smoke_local.py --skip-long
    python scripts/smoke_local.py --cases local_hardsub,bili_short_nosub --json
"""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))
import bili_common as bc  # noqa: E402


DEFAULT_CASES = [
    {
        "id": "local_hardsub",
        "kind": "local_synth",
        "desc": "12s 合成三场景硬字幕本地视频（全链路 + 自动条带）",
        "long": False,
    },
    {
        "id": "local_audio",
        "kind": "local_audio_synth",
        "desc": "6s 合成纯音频文件（验证自动跳过抽帧与 media_kind=audio）",
        "long": False,
    },
    {
        "id": "bili_short_nosub",
        "kind": "digest",
        "url": "https://www.bilibili.com/video/BV187C3zkECh",
        "desc": "11s 公开 B 站短片（单流直拉 + wbi/v2 无字幕早停，期望 0 告警）",
        "long": False,
    },
    {
        "id": "bili_multipage_list",
        "kind": "list_pages",
        "url": "https://www.bilibili.com/video/BV1eh1oz7ETt",
        "desc": "B 站多 P 视频目录快查（--list-pages --json）",
        "long": False,
    },
    {
        "id": "bili_long_video",
        "kind": "digest",
        "url": "https://www.bilibili.com/video/BV1MSkhzbEq8",
        "desc": "24.1m 公开 B 站长片（自适应 54 帧 + 分段导航表）",
        "long": True,
    },
]


def _make_synth_local_video(work_dir: Path) -> Path:
    """Create a 12s 3-scene MP4 with distinct burned-in bottom captions for offline smoke testing."""
    from PIL import Image, ImageDraw, ImageFont

    src_dir = work_dir / "synth_frames"
    src_dir.mkdir(parents=True, exist_ok=True)
    font = ImageFont.load_default(size=28) if hasattr(ImageFont, "load_default") else ImageFont.load_default()
    scenes = [
        ((24, 34, 54), (56, 189, 248), "Scene 1: Probe 360p stream first"),
        ((26, 46, 38), (52, 211, 153), "Scene 2: Pick settled keyframes"),
        ((44, 28, 46), (244, 114, 182), "Scene 3: Crop bottom hard subtitles"),
    ]
    for sec in range(12):
        bg, accent, cap = scenes[sec // 4]
        im = Image.new("RGB", (640, 360), bg)
        d = ImageDraw.Draw(im)
        d.rectangle([32, 32, 608, 40], fill=accent)
        d.rounded_rectangle([32, 64, 608, 240], radius=10, fill=(36, 45, 62), outline=accent, width=2)
        d.text((52, 110), f"Smoke Demo Card #{sec // 4 + 1}", font=font, fill=(240, 244, 248))
        bar_x = 52 + (sec % 4) * 120
        d.rectangle([bar_x, 190, bar_x + 90, 210], fill=accent)
        cap_text = f"[{sec:02d}s] {cap}"
        d.rectangle([36, 294, 604, 340], fill=(0, 0, 0))
        d.text((48, 304), cap_text, font=font, fill=(255, 255, 255))
        im.save(src_dir / f"f_{sec:03d}.png")

    mp4_path = work_dir / "smoke_demo.mp4"
    r = subprocess.run([
        "ffmpeg", "-v", "error", "-y", "-framerate", "1",
        "-i", str(src_dir / "f_%03d.png"),
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", "15",
        str(mp4_path),
    ], capture_output=True, text=True, timeout=60)
    if r.returncode != 0 or not mp4_path.exists():
        raise RuntimeError(f"合成测试视频失败: {(r.stderr or '')[:200]}")
    return mp4_path


def _make_synth_local_audio(work_dir: Path) -> Path:
    """Create a 6s synthetic sine-wave MP3 for audio-only graceful degradation testing."""
    work_dir.mkdir(parents=True, exist_ok=True)
    audio_path = work_dir / "smoke_audio.mp3"
    r = subprocess.run([
        "ffmpeg", "-v", "error", "-y",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
        "-q:a", "4", str(audio_path),
    ], capture_output=True, text=True, timeout=60)
    if r.returncode != 0 or not audio_path.exists():
        raise RuntimeError(f"合成测试音频失败: {(r.stderr or '')[:200]}")
    return audio_path


def _extract_bw_note(stderr_text: str) -> str:
    m_single = re.search(r"直拉流\s+([\d.]+MB)", stderr_text or "")
    if m_single:
        return f"单流 {m_single.group(1)}"
    m_probe = re.search(r"探路流\s+([\d.]+MB)", stderr_text or "")
    if m_probe:
        return f"探路 {m_probe.group(1)} + Range"
    return "—"


def run_case(case: dict, work_root: Path, timeout: int = 300) -> dict:
    """Execute one smoke case in an isolated subfolder and parse JSON + stderr warnings."""
    cid = case["id"]
    kind = case["kind"]
    out_dir = work_root / cid
    out_dir.mkdir(parents=True, exist_ok=True)
    vd_script = str(SCRIPTS_DIR / "video_digest.py")

    if kind == "local_synth":
        mp4 = _make_synth_local_video(work_root / f"{cid}_src")
        cmd = [sys.executable, vd_script, str(mp4), "-o", str(out_dir), "--subtitle-strip", "on", "--force", "--json"]
    elif kind == "local_audio_synth":
        mp3 = _make_synth_local_audio(work_root / f"{cid}_src")
        cmd = [sys.executable, vd_script, str(mp3), "-o", str(out_dir), "--force", "--json"]
    elif kind == "list_pages":
        cmd = [sys.executable, vd_script, case["url"], "--list-pages", "--json"]
    else:
        cmd = [sys.executable, vd_script, case["url"], "-o", str(out_dir), "--force", "--json"]

    t0 = time.time()
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    elapsed = round(time.time() - t0, 2)
    stderr_txt = proc.stderr or ""
    stdout_txt = (proc.stdout or "").strip()
    warn_lines = [ln.strip() for ln in stderr_txt.splitlines() if "[warn]" in ln.lower()]

    payload = {}
    if stdout_txt:
        last_line = stdout_txt.splitlines()[-1].strip()
        try:
            payload = json.loads(last_line)
        except json.JSONDecodeError:
            payload = {}

    ok = proc.returncode == 0 and bool(payload.get("ok"))
    archive_problems = []
    if ok and kind == "local_audio_synth":
        if payload.get("media_kind") != "audio" or int(payload.get("frame_count") or 0) != 0:
            ok = False
            archive_problems.append("纯音频未正确识别或未跳过抽帧")
    if ok and kind in ("local_synth", "digest") and payload.get("out_dir"):
        archive_problems = bc.verify_archive(payload["out_dir"], md_path=payload.get("index_md"))
        if archive_problems:
            ok = False

    if kind == "list_pages":
        sub_info = f"{payload.get('total_pages', 0)} 集 / {int(payload.get('total_duration') or 0)}s"
    else:
        sub_src = payload.get("subtitle_source") or "—"
        sub_chars = int(payload.get("subtitle_chars") or 0)
        sub_info = f"{sub_src} ({sub_chars}字)"

    return {
        "id": cid,
        "desc": case.get("desc") or "",
        "ok": ok,
        "elapsed_s": elapsed,
        "duration_s": payload.get("duration") or payload.get("total_duration"),
        "frame_count": int(payload.get("frame_count") or 0),
        "sheets_count": len(payload.get("contact_sheets") or []),
        "strips_count": len(payload.get("subtitle_strips") or []),
        "sub_info": sub_info,
        "bw_note": _extract_bw_note(stderr_txt),
        "warnings": len(warn_lines),
        "warn_details": warn_lines[:5],
        "archive_problems": archive_problems,
        "error": "" if ok else (payload.get("error") or "; ".join(archive_problems) or stderr_txt.strip()[:200]),
    }


def format_markdown_report(results: list) -> str:
    """Format smoke results as a concise Markdown summary table."""
    lines = [
        "| 用例 | 结果 | 耗时 | 帧数 / 拼图 | 拉流 | 字幕 / 分集 | 告警 |",
        "| :--- | :---: | ---: | :--- | :--- | :--- | ---: |",
    ]
    for r in results:
        status = "PASS" if r.get("ok") else "FAIL"
        frames_cell = (
            f"{r.get('frame_count', 0)} 帧 / {r.get('sheets_count', 0)}表"
            + (f"+{r.get('strips_count', 0)}条" if r.get("strips_count") else "")
        )
        lines.append(
            f"| `{r['id']}` | {status} | {r.get('elapsed_s', 0):.1f}s | {frames_cell} | "
            f"{r.get('bw_note', '—')} | {r.get('sub_info', '—')} | {int(r.get('warnings') or 0)} |"
        )
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description="video-digest 本地固定样本真机回归脚本")
    ap.add_argument("--cases", default=None, help="只跑指定用例 ID（逗号分隔）")
    ap.add_argument("--skip-long", action="store_true", help="跳过长视频耗时用例")
    ap.add_argument("--keep", action="store_true", help="保留临时输出目录用于人工抽检")
    ap.add_argument("--list", action="store_true", help="列出全部内置用例")
    ap.add_argument("--json", action="store_true", help="以 JSON 格式输出结果摘要")
    a = ap.parse_args()

    if a.list:
        for c in DEFAULT_CASES:
            print(f"- {c['id']}: {c['desc']}")
        return 0

    selected = list(DEFAULT_CASES)
    if a.cases:
        want = {x.strip() for x in a.cases.split(",") if x.strip()}
        selected = [c for c in selected if c["id"] in want]
        missing = sorted(want - {c["id"] for c in selected})
        if missing:
            print(f"[错误] 未知用例 ID: {', '.join(missing)}", file=sys.stderr)
            return 1
    if a.skip_long:
        selected = [c for c in selected if not c.get("long")]

    work_root = Path(tempfile.mkdtemp(prefix="vd_smoke_"))
    results = []
    try:
        for idx, case in enumerate(selected):
            if idx > 0:
                time.sleep(1.5)
            results.append(run_case(case, work_root))
    finally:
        if (not a.keep) and work_root.exists():
            shutil.rmtree(work_root, ignore_errors=True)

    all_ok = all(r["ok"] for r in results)
    summary = {
        "ok": all_ok,
        "total": len(results),
        "passed": sum(1 for r in results if r["ok"]),
        "work_root": str(work_root) if a.keep else None,
        "results": results,
    }
    if a.json:
        print(json.dumps(summary, ensure_ascii=False))
    else:
        bc.safe_print(format_markdown_report(results))
        for r in results:
            if not r["ok"]:
                bc.safe_print(f"[FAIL] {r['id']}: {r['error']}", stream=sys.stderr)
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
