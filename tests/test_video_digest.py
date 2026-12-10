# -*- coding: utf-8 -*-
"""
Offline unit & integration tests for video-digest.
Zero real network requests, zero GPU/Whisper invocation.
"""
import contextlib
import email.message
import gzip
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
from PIL import Image

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import bili_common as bc  # noqa: E402
import bili_login as bl  # noqa: E402
import douyin_common as dc  # noqa: E402
import video_digest as vd  # noqa: E402
import video_scene_frames as vsf  # noqa: E402


class VideoDigestTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="vd_unit_")
        self.out_dir = Path(self.tmp) / "out"
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self._orig_env = dict(os.environ)
        self._orig_vsf_cookie = vsf._COOKIE
        vsf._COOKIE = ""

    def tearDown(self):
        vsf._COOKIE = self._orig_vsf_cookie
        os.environ.clear()
        os.environ.update(self._orig_env)
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestCommonAndSubtitles(VideoDigestTestBase):
    def test_1_bili_ref_multipart_and_jump(self):
        bvid, page = bc.parse_bili_ref("https://www.bilibili.com/video/BV1xx411c7mD?p=3&spm_id_from=333")
        self.assertEqual(bvid, "BV1xx411c7mD")
        self.assertEqual(page, 3)

        bvid1, page1 = bc.parse_bili_ref("BV1xx411c7mD")
        self.assertEqual(bvid1, "BV1xx411c7mD")
        self.assertEqual(page1, 1)

        view = {
            "cid": 100,
            "duration": 600,
            "pages": [
                {"page": 1, "cid": 101, "part": "开篇", "duration": 120},
                {"page": 2, "cid": 102, "part": "核心原理", "duration": 240},
                {"page": 3, "cid": 103, "part": "实战演示", "duration": 240},
            ],
        }
        pinfo = bc.pick_page_info(view, page=3)
        self.assertEqual(pinfo["cid"], 103)
        self.assertEqual(pinfo["part"], "实战演示")
        self.assertEqual(pinfo["duration"], 240.0)
        self.assertEqual(pinfo["total_pages"], 3)

        self.assertEqual(bc.out_name("BV1xx411c7mD", "教程标题", page=1), "BV1xx411c7mD_教程标题")
        self.assertEqual(bc.out_name("BV1xx411c7mD", "教程标题", page=3), "BV1xx411c7mD_P3_教程标题")
        self.assertEqual(
            bc.bili_jump("https://www.bilibili.com/video/BV1xx411c7mD", 75, page=3),
            "https://www.bilibili.com/video/BV1xx411c7mD?p=3&t=75",
        )
        self.assertEqual(
            bc.bili_jump("https://www.bilibili.com/video/BV1xx411c7mD?p=3", 75, page=3),
            "https://www.bilibili.com/video/BV1xx411c7mD?p=3&t=75",
        )

    def test_2_load_cred_optional_priority_and_fallback(self):
        # Missing file -> graceful anonymous empty cookie
        missing = Path(self.tmp) / "nonexistent.json"
        os.environ.pop("BILIBILI_COOKIE", None)
        os.environ["BILIBILI_CRED_PATH"] = str(missing)
        cred, ck = bc.load_cred_optional()
        self.assertEqual(cred, {})
        self.assertEqual(ck, "")

        # Credential file present
        cred_file = Path(self.tmp) / "cred.json"
        cred_file.write_text(json.dumps({"sessdata": "s_file", "bili_jct": "j_file"}), encoding="utf-8")
        os.environ["BILIBILI_CRED_PATH"] = str(cred_file)
        cred2, ck2 = bc.load_cred_optional()
        self.assertEqual(cred2["sessdata"], "s_file")
        self.assertIn("SESSDATA=s_file", ck2)

        # Env var BILIBILI_COOKIE takes precedence
        os.environ["BILIBILI_COOKIE"] = "SESSDATA=s_env; bili_jct=j_env"
        _, ck3 = bc.load_cred_optional()
        self.assertEqual(ck3, "SESSDATA=s_env; bili_jct=j_env")

    def test_3_parse_vtt_srt_and_rolling_dedupe(self):
        vtt = """WEBVTT
Kind: captions
Language: en

NOTE ignore this block

00:00:01.000 --> 00:00:03.000 align:start position:0%
Hello <c>world</c>

00:00:03.000 --> 00:00:05.500
Hello world this is a test

00:00:05.500 --> 00:00:07.000
Hello world this is a test
"""
        segs = bc.parse_vtt_srt(vtt)
        self.assertEqual(len(segs), 2)
        self.assertEqual(segs[0][2], "Hello world")
        self.assertEqual(segs[1][2], "this is a test")
        self.assertAlmostEqual(segs[1][1], 7.0)

        srt = """1
00:00:01,500 --> 00:00:04,200
第一句台词

2
00:00:05,000 --> 00:00:08,000
<i>第二句台词</i>
"""
        segs2 = bc.parse_vtt_srt(srt)
        self.assertEqual(len(segs2), 2)
        self.assertEqual(segs2[0][2], "第一句台词")
        self.assertEqual(segs2[1][2], "第二句台词")


class TestAlgorithmsAndSheets(VideoDigestTestBase):
    def test_4_snap_to_stable_shifts_blur_peak_not_continuous_motion(self):
        # Sharp transition peak at idx=2 (t=1.0), blur at idx=3 (t=1.33), calm at idx=4 (t=1.67)
        times = np.array([0.33, 0.67, 1.0, 1.33, 1.67, 2.0], dtype=np.float32)
        scores = np.array([0.2, 0.2, 25.0, 18.0, 0.5, 0.3], dtype=np.float32)
        snapped = vsf.snap_to_stable(2, scores, times, fps=3.0, max_lookahead=1.2)
        self.assertAlmostEqual(snapped, 1.67, places=2)

        # Continuous sustained motion without settling -> keep peak timestamp
        cont_scores = np.array([20.0, 22.0, 25.0, 23.0, 21.0, 24.0], dtype=np.float32)
        kept = vsf.snap_to_stable(2, cont_scores, times, fps=3.0, max_lookahead=1.2)
        self.assertAlmostEqual(kept, 1.0, places=2)

    def test_5_dedupe_sliding_window_and_safety_restore(self):
        fdir = Path(self.tmp) / "frames"
        fdir.mkdir(parents=True, exist_ok=True)
        # Create A (dark), B (bright), A2 (dark again -> repeated), C (gray), D (checkered), E (gradient)
        p_a1 = fdir / "f1.jpg"
        p_b = fdir / "f2.jpg"
        p_a2 = fdir / "f3.jpg"
        p_c = fdir / "f4.jpg"
        p_d = fdir / "f5.jpg"
        Image.new("RGB", (64, 64), (10, 10, 10)).save(p_a1)
        Image.new("RGB", (64, 64), (245, 245, 245)).save(p_b)
        Image.new("RGB", (64, 64), (11, 11, 11)).save(p_a2)
        Image.new("RGB", (64, 64), (120, 120, 120)).save(p_c)
        arr = np.zeros((64, 64, 3), dtype=np.uint8)
        arr[:32, :] = 220
        Image.fromarray(arr).save(p_d)

        frames = [(1.0, str(p_a1)), (2.0, str(p_b)), (3.0, str(p_a2)), (4.0, str(p_c)), (5.0, str(p_d))]
        kept, skipped = vsf.dedupe_frames(frames, threshold=2.0, keep_at_least=4, window=6)
        self.assertEqual([f[0] for f in kept], [1.0, 2.0, 4.0, 5.0])
        self.assertEqual([f[0] for f in skipped], [3.0])
        # Never deletes files from disk
        self.assertTrue(p_a2.exists())

        # Safety restore when keep_at_least would be violated
        only_dups = [(1.0, str(p_a1)), (2.0, str(p_a2)), (3.0, str(p_a1)), (4.0, str(p_a2))]
        kept2, skipped2 = vsf.dedupe_frames(only_dups, threshold=2.0, keep_at_least=4, window=6)
        self.assertEqual(len(kept2), 4)
        self.assertEqual(skipped2, [])

    def test_6_build_contact_sheets_portrait_vs_landscape(self):
        # Portrait frames (360x640): 4 frames -> 2x2 (900x1600)
        pdir = Path(self.tmp) / "pframes"
        pdir.mkdir(parents=True, exist_ok=True)
        p_frames = []
        for i in range(8):
            fp = pdir / f"p{i}.jpg"
            Image.new("RGB", (360, 640), (30 * i + 20, 80, 150)).save(fp)
            p_frames.append((float(i + 1), str(fp)))

        p_sheets4, p_meta4 = vsf.build_contact_sheets(p_frames[:4], Path(self.tmp) / "psheets4")
        self.assertEqual(len(p_sheets4), 1)
        self.assertEqual(p_meta4["orientation"], "portrait")
        self.assertEqual((p_meta4["cols"], p_meta4["rows"]), (2, 2))
        self.assertLess(p_meta4["cell"][0], p_meta4["cell"][1])
        with Image.open(p_sheets4[0]) as sim:
            self.assertEqual(sim.size, (900, 1600))

        # Portrait 8 frames -> sheet 1 is 3x2 (1350x1600), trailing sheet 2 auto-shrinks to 2x1 (900x800)
        p_sheets8, p_meta8 = vsf.build_contact_sheets(p_frames, Path(self.tmp) / "psheets8")
        self.assertEqual(len(p_sheets8), 2)
        self.assertEqual((p_meta8["cols"], p_meta8["rows"]), (3, 2))
        with Image.open(p_sheets8[0]) as sim0, Image.open(p_sheets8[1]) as sim1:
            self.assertEqual(sim0.size, (1350, 1600))
            self.assertEqual(sim1.size, (900, 800))

        # Landscape frames (640x360): 4 frames -> 2x2 (1920x1080)
        ldir = Path(self.tmp) / "lframes"
        ldir.mkdir(parents=True, exist_ok=True)
        l_frames = []
        for i in range(11):
            fp = ldir / f"l{i}.jpg"
            Image.new("RGB", (640, 360), (20 * i + 20, 120, 60)).save(fp)
            l_frames.append((float(i + 1), str(fp)))

        l_sheets4, l_meta4 = vsf.build_contact_sheets(l_frames[:4], Path(self.tmp) / "lsheets4")
        self.assertEqual(len(l_sheets4), 1)
        self.assertEqual(l_meta4["orientation"], "landscape")
        self.assertEqual((l_meta4["cols"], l_meta4["rows"]), (2, 2))
        self.assertGreater(l_meta4["cell"][0], l_meta4["cell"][1])
        with Image.open(l_sheets4[0]) as sim:
            self.assertEqual(sim.size, (1920, 1080))

        # Landscape 11 frames -> sheet 1 is 3x3 (1920x1080), trailing sheet 2 auto-shrinks to 2x1 (1280x360)
        l_sheets11, l_meta11 = vsf.build_contact_sheets(l_frames, Path(self.tmp) / "lsheets11")
        self.assertEqual(len(l_sheets11), 2)
        self.assertEqual((l_meta11["cols"], l_meta11["rows"]), (3, 3))
        with Image.open(l_sheets11[0]) as sim0, Image.open(l_sheets11[1]) as sim1:
            self.assertEqual(sim0.size, (1920, 1080))
            self.assertEqual(sim1.size, (1280, 360))


class TestEndToEndOfflinePipelines(VideoDigestTestBase):
    def test_7_vsf_skip_failover_runtime_error_and_json_stdout(self):
        vdir = self.out_dir / "BV1test123456_测试片"
        (vdir / "frames").mkdir(parents=True, exist_ok=True)
        f1 = vdir / "frames" / "f00001.00s.jpg"
        f2 = vdir / "frames" / "f00002.00s.jpg"
        Image.new("RGB", (320, 180), (10, 20, 30)).save(f1)
        Image.new("RGB", (320, 180), (40, 50, 60)).save(f2)
        bc.atomic_write(
            vdir / "meta.json",
            json.dumps({
                "contact_sheets": [str(vdir / "sheets" / "sheet_01.jpg")],
                "sheet_layout": {"orientation": "landscape", "cols": 1, "rows": 1, "cell": [960, 540]},
                "frames": [
                    {"t": 1.0, "file": str(f1), "representative": True},
                    {"t": 2.0, "file": str(f2), "representative": False},
                ],
            }),
        )
        fake_prep = {
            "bvid": "BV1test123456", "page": 1, "part": "", "total_pages": 1,
            "cid": 111, "title": "测试片", "duration": 10.0, "duration_api": 10.0,
            "duration_stream": 10.0, "width": 1920, "height": 1080, "fps": 0.0,
            "low_url": "https://low1", "low_urls": ["https://low1", "https://low2"], "low_q": "640x360",
            "high_url": "https://hi1", "high_urls": ["https://hi1", "https://hi2"], "high_q": "1920x1080",
            "codec": "avc1",
        }
        buf_out = io.StringIO()
        buf_err = io.StringIO()
        with mock.patch("bili_common.require_ffmpeg"), \
             mock.patch("video_scene_frames.bili_prepare", return_value=fake_prep), \
             mock.patch.object(sys, "argv", [
                 "video_scene_frames.py", "https://www.bilibili.com/video/BV1test123456",
                 "-o", str(self.out_dir), "--json",
             ]), \
             contextlib.redirect_stdout(buf_out), \
             contextlib.redirect_stderr(buf_err):
            rc = vsf.main()
        self.assertEqual(rc, 0)
        parsed = json.loads(buf_out.getvalue().strip())
        self.assertTrue(parsed["ok"])
        self.assertTrue(parsed["skipped"])
        self.assertEqual(parsed["frame_count"], 1)
        self.assertEqual(parsed["sheet_layout"]["orientation"], "landscape")

        # Missing file raises RuntimeError in process(), not SystemExit
        with mock.patch("bili_common.require_ffmpeg"):
            with self.assertRaises(RuntimeError):
                vsf.process(str(Path(self.tmp) / "missing.mp4"), self.out_dir)

        # grab_frames CDN failover
        grab_urls = []

        def fake_run_grab(cmd, timeout=None):
            url = cmd[cmd.index("-i") + 1]
            grab_urls.append(url)
            out_jpg = Path(cmd[-1])
            if len(grab_urls) == 1:
                out_jpg.write_bytes(b"")
                raise subprocess.TimeoutExpired(cmd, timeout or 1)
            out_jpg.write_bytes(b"JPEGOK")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch("video_scene_frames.run", side_effect=fake_run_grab), \
             mock.patch("video_scene_frames.time.sleep"):
            g = vsf.grab_frames(
                [5.0], Path(self.tmp) / "gframes",
                stream_url="https://hi1", backup_urls=["https://hi2"], retries=2, timeout=5, gap=0,
            )
        self.assertEqual(grab_urls, ["https://hi1", "https://hi2"])
        self.assertEqual(len(g), 1)

    def test_8_video_digest_anonymous_bili_nonbili_url_and_whisper(self):
        # 8a. Anonymous Bilibili (?p=2) with single get_view call
        os.environ.pop("BILIBILI_COOKIE", None)
        os.environ["BILIBILI_CRED_PATH"] = str(Path(self.tmp) / "missing_cred.json")
        fake_view = {
            "title": "合集教程", "cid": 100, "aid": 200, "duration": 100,
            "desc": "分集简介", "owner": {"name": "UP主"},
            "pages": [
                {"page": 1, "cid": 101, "part": "第一集", "duration": 50},
                {"page": 2, "cid": 102, "part": "第二集", "duration": 50},
            ],
        }
        f_ok = self.out_dir / "BV1aa1234567_P2_合集教程" / "frames" / "f00001.00s.jpg"
        f_ok.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (360, 640), (100, 120, 140)).save(f_ok)

        def fake_vsf_proc(src, outroot, **kw):
            self.assertEqual(kw.get("bili_view"), fake_view)
            self.assertEqual(kw.get("name_override"), "BV1aa1234567_P2_合集教程")
            return {
                "name": kw["name_override"],
                "points": [1.0],
                "contact_sheets": [str(f_ok.parent.parent / "sheets" / "sheet_01.jpg")],
                "sheet_layout": {"orientation": "portrait", "cols": 1, "rows": 1, "cell": [540, 960]},
                "video_kind": "讲解/录屏",
                "frames": [{"t": 1.0, "file": str(f_ok), "representative": True}],
            }

        buf = io.StringIO()
        with mock.patch("bili_common.require_ffmpeg"), \
             mock.patch("bili_common.ensure_anon_cookie", return_value="buvid3=anon3"), \
             mock.patch("bili_common.get_view_or_raise", return_value=fake_view) as m_view, \
             mock.patch("bili_common.get_subtitles_full", return_value=("第二集内容。", "CC字幕", "zh", [(0.0, 2.0, "第二集内容。")])), \
             mock.patch("bili_common.get_chapters", return_value=[]), \
             mock.patch("bili_common.get_official_summary", return_value=None), \
             mock.patch("bili_common.get_top_comments", return_value=[]), \
             mock.patch("video_scene_frames.process", side_effect=fake_vsf_proc), \
             mock.patch.object(sys, "argv", [
                 "video_digest.py", "https://www.bilibili.com/video/BV1aa1234567?p=2",
                 "-o", str(self.out_dir), "--json",
             ]), \
             contextlib.redirect_stdout(buf), \
             contextlib.redirect_stderr(io.StringIO()):
            rc = vd.main()
        self.assertEqual(rc, 0)
        self.assertEqual(m_view.call_count, 1)
        res = json.loads(buf.getvalue().strip())
        self.assertTrue(res["ok"])
        self.assertTrue(res["anonymous_bili"])
        self.assertEqual(res["name"], "BV1aa1234567_P2_合集教程")
        md_txt = Path(res["index_md"]).read_text(encoding="utf-8")
        self.assertIn("P2: 第二集", md_txt)
        self.assertIn("1×1 竖屏", md_txt)

        # 8b. Non-Bilibili URL uses real yt-dlp title + platform subtitles (never names dir "full")
        yt_vtt = "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nReal YouTube Talk\n"
        dl_mp4 = Path(self.tmp) / "fake_full.mp4"
        dl_mp4.write_bytes(b"MP4DATA")

        def fake_yt_sub(url, workdir, timeout=60):
            return "Real YouTube Talk", "平台字幕", "en", [(1.0, 3.0, "Real YouTube Talk")]

        def fake_vsf_yt(src, outroot, **kw):
            name = kw["name_override"]
            self.assertNotEqual(name, "full")
            self.assertIn("yt123", name)
            jf = outroot / name / "frames" / "f00001.50s.jpg"
            jf.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (640, 360), (20, 40, 60)).save(jf)
            return {
                "name": name,
                "points": [1.5],
                "contact_sheets": [],
                "sheet_layout": {"orientation": "landscape", "cols": 1, "rows": 1, "cell": [960, 540]},
                "video_kind": "讲解/录屏",
                "frames": [{"t": 1.5, "file": str(jf), "representative": True}],
            }

        buf_yt = io.StringIO()
        with mock.patch("bili_common.require_ffmpeg"), \
             mock.patch("video_scene_frames.ytdlp_meta", return_value={
                 "id": "yt123", "title": "My Great Talk", "uploader": "Channel", "duration": 30.0, "description": "Desc",
             }), \
             mock.patch("video_digest.fetch_ytdlp_subtitles", side_effect=fake_yt_sub), \
             mock.patch("video_scene_frames.fetch_url", return_value=dl_mp4), \
             mock.patch("video_scene_frames.probe", return_value={"duration": 30.0}), \
             mock.patch("video_scene_frames.process", side_effect=fake_vsf_yt), \
             mock.patch.object(sys, "argv", [
                 "video_digest.py", "https://www.youtube.com/watch?v=yt123",
                 "-o", str(self.out_dir), "--json",
             ]), \
             contextlib.redirect_stdout(buf_yt), \
             contextlib.redirect_stderr(io.StringIO()):
            rc_yt = vd.main()
        self.assertEqual(rc_yt, 0)
        res_yt = json.loads(buf_yt.getvalue().strip())
        self.assertEqual(res_yt["name"], "yt123_My Great Talk")
        self.assertEqual(res_yt["subtitle_source"], "平台字幕")

        # 8c. Local video with --whisper preserves timestamps & aligns frame cues
        local_vid = Path(self.tmp) / "local_demo.mp4"
        local_vid.write_bytes(b"LOCALMP4")
        buf_loc = io.StringIO()

        def fake_vsf_loc(src, outroot, **kw):
            name = kw["name_override"]
            jf = outroot / name / "frames" / "f00002.00s.jpg"
            jf.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (640, 360), (90, 90, 90)).save(jf)
            return {
                "name": name,
                "points": [2.0],
                "contact_sheets": [],
                "sheet_layout": {"orientation": "landscape", "cols": 1, "rows": 1, "cell": [960, 540]},
                "video_kind": "讲解/录屏",
                "frames": [{"t": 2.0, "file": str(jf), "representative": True}],
            }

        with mock.patch("bili_common.require_ffmpeg"), \
             mock.patch("video_scene_frames.probe", return_value={"duration": 12.0}), \
             mock.patch("bili_common.whisper_transcribe_file", return_value=(
                 "本地视频语音测试", [(1.0, 3.0, "本地视频语音测试")], "zh", None
             )), \
             mock.patch("video_scene_frames.process", side_effect=fake_vsf_loc), \
             mock.patch.object(sys, "argv", [
                 "video_digest.py", str(local_vid), "-o", str(self.out_dir), "--whisper", "--json",
             ]), \
             contextlib.redirect_stdout(buf_loc), \
             contextlib.redirect_stderr(io.StringIO()):
            rc_loc = vd.main()
        self.assertEqual(rc_loc, 0)
        res_loc = json.loads(buf_loc.getvalue().strip())
        loc_md = Path(res_loc["index_md"]).read_text(encoding="utf-8")
        self.assertIn("[00:01] 本地视频语音测试。", loc_md)
        self.assertIn("「本地视频语音测试」", loc_md)


class TestBiliLogin(VideoDigestTestBase):
    def test_9_bili_login_check_start_poll_and_secret_safety(self):
        cred_path = Path(self.tmp) / "cred" / "credential.json"
        os.environ.pop("BILIBILI_COOKIE", None)
        os.environ["BILIBILI_CRED_PATH"] = str(cred_path)

        # 9a. --check --json when missing -> logged_in=False
        buf_chk = io.StringIO()
        with mock.patch.object(sys, "argv", ["bili_login.py", "--check", "--json"]), \
             contextlib.redirect_stdout(buf_chk), \
             contextlib.redirect_stderr(io.StringIO()):
            rc_chk = bl.main()
        self.assertEqual(rc_chk, 0)
        chk = json.loads(buf_chk.getvalue().strip())
        self.assertTrue(chk["ok"])
        self.assertEqual(chk["status"], "not_logged_in")
        self.assertFalse(chk["logged_in"])

        # 9b. --start --json -> generates real PNG QR & keeps stderr clean; --ascii emits ASCII QR to stderr
        qr_file = Path(self.tmp) / "qr_test.png"

        class FakeGenOpener:
            def open(self, req, timeout=20):
                payload = {
                    "code": 0,
                    "data": {
                        "url": "https://passport.bilibili.com/h5-app/passport/login/scan?navhide=1&qrcode_key=key123456",
                        "qrcode_key": "key123456",
                    },
                }

                class Resp:
                    def read(self_r):
                        return json.dumps(payload).encode("utf-8")

                    def __enter__(self_r):
                        return self_r

                    def __exit__(self_r, *args):
                        return False

                return Resp()

        buf_start = io.StringIO()
        buf_start_err = io.StringIO()
        with mock.patch("bili_login._make_opener", return_value=(None, FakeGenOpener())), \
             mock.patch.object(sys, "argv", [
                 "bili_login.py", "--start", "--qr-out", str(qr_file), "--json",
             ]), \
             contextlib.redirect_stdout(buf_start), \
             contextlib.redirect_stderr(buf_start_err):
            rc_start = bl.main()
        self.assertEqual(rc_start, 0)
        start_res = json.loads(buf_start.getvalue().strip())
        self.assertTrue(start_res["ok"])
        self.assertEqual(start_res["qrcode_key"], "key123456")
        self.assertEqual(start_res["qr_path"], str(qr_file))
        self.assertEqual(buf_start_err.getvalue(), "")
        self.assertTrue(qr_file.exists() and qr_file.stat().st_size > 100)

        buf_start_asc = io.StringIO()
        buf_start_asc_err = io.StringIO()
        with mock.patch("bili_login._make_opener", return_value=(None, FakeGenOpener())), \
             mock.patch.object(sys, "argv", [
                 "bili_login.py", "--start", "--qr-out", str(qr_file), "--json", "--ascii",
             ]), \
             contextlib.redirect_stdout(buf_start_asc), \
             contextlib.redirect_stderr(buf_start_asc_err):
            rc_start_asc = bl.main()
        self.assertEqual(rc_start_asc, 0)
        self.assertTrue(json.loads(buf_start_asc.getvalue().strip())["ok"])
        self.assertTrue(len(buf_start_asc_err.getvalue().strip()) > 100)

        # Pre-seed old credential file to verify .bak backup on overwrite
        cred_path.parent.mkdir(parents=True, exist_ok=True)
        cred_path.write_text(json.dumps({"sessdata": "OLD_SECRET_VAL"}), encoding="utf-8")

        # 9c. --poll -> simulates 86101 waiting then 0 success with Set-Cookie + /nav verify
        secret_sess = "FAKE_SESS_998877"
        secret_jct = "FAKE_JCT_554433"
        secret_rt = "FAKE_REFRESH_112233"

        import http.cookiejar

        real_jar = http.cookiejar.CookieJar()
        poll_calls = {"n": 0}

        class FakePollResp:
            def __init__(self, body_dict, set_cookies=()):
                self._raw = json.dumps(body_dict).encode("utf-8")
                self._headers = email.message.Message()
                for sc in set_cookies:
                    self._headers.add_header("Set-Cookie", sc)

            def info(self):
                return self._headers

            def read(self):
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class FakePollAndNavOpener:
            def open(self, req, timeout=20):
                url = req.full_url
                if "qrcode/poll" in url:
                    poll_calls["n"] += 1
                    if poll_calls["n"] == 1:
                        return FakePollResp({"code": 0, "data": {"code": 86101, "message": "未扫码"}})
                    resp = FakePollResp(
                        {"code": 0, "data": {"code": 0, "refresh_token": secret_rt}},
                        set_cookies=[
                            f"SESSDATA={secret_sess}; Path=/; Domain=.bilibili.com",
                            f"bili_jct={secret_jct}; Path=/; Domain=.bilibili.com",
                            "DedeUserID=42; Path=/; Domain=.bilibili.com",
                        ],
                    )
                    real_jar.extract_cookies(resp, req)
                    return resp
                if "finger/spi" in url:
                    return FakePollResp({"code": 0, "data": {"b_3": "TESTB3UUID", "b_4": "TESTB4VAL"}})
                if "web-interface/nav" in url:
                    return FakePollResp({"code": 0, "data": {"isLogin": True, "uname": "TestUser", "mid": 42}})
                raise AssertionError(f"unexpected url: {url}")

        buf_poll_out = io.StringIO()
        buf_poll_err = io.StringIO()
        with mock.patch("bili_login._make_opener", return_value=(real_jar, FakePollAndNavOpener())), \
             mock.patch("bili_login.time.sleep"), \
             mock.patch.object(sys, "argv", [
                 "bili_login.py", "--poll", "key123456", "--qr-path", str(qr_file), "--wait", "30", "--json",
             ]), \
             contextlib.redirect_stdout(buf_poll_out), \
             contextlib.redirect_stderr(buf_poll_err):
            rc_poll = bl.main()
        self.assertEqual(rc_poll, 0)
        poll_res = json.loads(buf_poll_out.getvalue().strip())
        self.assertTrue(poll_res["ok"])
        self.assertTrue(poll_res["logged_in"])
        self.assertEqual(poll_res["uname"], "TestUser")
        self.assertEqual(poll_res["mid"], 42)
        # Credential saved (with buvid3/buvid4/b_nut) & old backed up
        saved = json.loads(cred_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["sessdata"], secret_sess)
        self.assertEqual(saved["bili_jct"], secret_jct)
        self.assertEqual(saved["ac_time_value"], secret_rt)
        self.assertEqual(saved["buvid3"], "TESTB3UUIDinfoc")
        self.assertEqual(saved["buvid4"], "TESTB4VAL")
        self.assertTrue(str(saved["b_nut"]).isdigit())
        bak_path = Path(str(cred_path) + ".bak")
        self.assertTrue(bak_path.exists())
        self.assertEqual(json.loads(bak_path.read_text(encoding="utf-8"))["sessdata"], "OLD_SECRET_VAL")
        # QR PNG deleted after login
        self.assertFalse(qr_file.exists())
        # Security: NO secret values leaked to stdout or stderr
        combined_logs = buf_poll_out.getvalue() + buf_poll_err.getvalue()
        self.assertNotIn(secret_sess, combined_logs)
        self.assertNotIn(secret_jct, combined_logs)
        self.assertNotIn(secret_rt, combined_logs)

        # 9c-2. /spi failure does not block poll_login save; --check reports expired when nav isLogin=False
        jar_spi_fail = http.cookiejar.CookieJar()
        cred_path2 = Path(self.tmp) / "cred" / "credential2.json"

        class FakeSpiFailOpener:
            def open(self, req, timeout=20):
                url = req.full_url
                if "qrcode/poll" in url:
                    resp = FakePollResp(
                        {"code": 0, "data": {"code": 0, "refresh_token": "RT2"}},
                        set_cookies=[f"SESSDATA=SESS2; Path=/; Domain=.bilibili.com"],
                    )
                    jar_spi_fail.extract_cookies(resp, req)
                    return resp
                if "finger/spi" in url:
                    raise OSError("spi timeout")
                if "web-interface/nav" in url:
                    return FakePollResp({"code": 0, "data": {"isLogin": False}})
                raise AssertionError(f"unexpected url: {url}")

        with mock.patch("bili_login._make_opener", return_value=(jar_spi_fail, FakeSpiFailOpener())):
            rc_fail_spi, res_fail_spi = bl.poll_login("key_spi_fail", wait_sec=5, cred_path=cred_path2)
        self.assertEqual(rc_fail_spi, 0)
        self.assertTrue(res_fail_spi["ok"])
        self.assertTrue(cred_path2.exists())

        buf_chk_exp = io.StringIO()
        with mock.patch("bili_login._make_opener", return_value=(jar_spi_fail, FakeSpiFailOpener())), \
             mock.patch.object(sys, "argv", ["bili_login.py", "--check", "--cred-out", str(cred_path2), "--json"]), \
             contextlib.redirect_stdout(buf_chk_exp), \
             contextlib.redirect_stderr(io.StringIO()):
            rc_chk_exp = bl.main()
        self.assertEqual(rc_chk_exp, 0)
        chk_exp = json.loads(buf_chk_exp.getvalue().strip())
        self.assertTrue(chk_exp["ok"])
        self.assertFalse(chk_exp["logged_in"])
        self.assertEqual(chk_exp["status"], "expired")

        # 9d. --poll expired (86038) -> exits 2 and deletes QR PNG
        exp_qr = Path(self.tmp) / "exp.png"
        exp_qr.write_bytes(b"PNG")

        class FakeExpOpener:
            def open(self, req, timeout=20):
                return FakePollResp({"code": 0, "data": {"code": 86038, "message": "二维码已失效"}})

        buf_exp = io.StringIO()
        with mock.patch("bili_login._make_opener", return_value=(http.cookiejar.CookieJar(), FakeExpOpener())), \
             mock.patch.object(sys, "argv", [
                 "bili_login.py", "--poll", "expired_key", "--qr-path", str(exp_qr), "--json",
             ]), \
             contextlib.redirect_stdout(buf_exp), \
             contextlib.redirect_stderr(io.StringIO()):
            rc_exp = bl.main()
        self.assertEqual(rc_exp, 2)
        exp_res = json.loads(buf_exp.getvalue().strip())
        self.assertEqual(exp_res["status"], "expired")
        self.assertFalse(exp_qr.exists())


class TestPreflightChecks(VideoDigestTestBase):
    def test_10_ffmpeg_preflight_check_and_json_error(self):
        # Missing ffmpeg -> actionable RuntimeError with OS install hint
        with mock.patch("bili_common.shutil.which", return_value=None):
            with self.assertRaises(RuntimeError) as ctx:
                bc.require_ffmpeg(need_ffprobe=True)
        msg = str(ctx.exception)
        self.assertIn("ffmpeg", msg)
        self.assertIn(bc.ffmpeg_install_hint(), msg)

        # Present -> passes cleanly
        with mock.patch("bili_common.shutil.which", side_effect=lambda b: f"/usr/bin/{b}"):
            bc.require_ffmpeg(need_ffprobe=True)

        # video_scene_frames.main() returns exit code 1 + clean JSON error when ffmpeg is missing
        buf = io.StringIO()
        with mock.patch("bili_common.shutil.which", return_value=None), \
             mock.patch.object(sys, "argv", [
                 "video_scene_frames.py", "dummy.mp4", "-o", str(self.out_dir), "--json",
             ]), \
             contextlib.redirect_stdout(buf), \
             contextlib.redirect_stderr(io.StringIO()):
            rc = vsf.main()
        self.assertEqual(rc, 1)
        err_obj = json.loads(buf.getvalue().strip())
        self.assertFalse(err_obj["ok"])
        self.assertIn("ffmpeg", err_obj["error"])

        # video_digest.py <bili_url> --no-frames --json still works without ffmpeg
        os.environ.pop("BILIBILI_COOKIE", None)
        os.environ["BILIBILI_CRED_PATH"] = str(Path(self.tmp) / "no_cred.json")
        fake_view = {"title": "纯字幕测试", "cid": 101, "aid": 201, "duration": 30, "desc": "", "owner": {"name": "UP"}}
        buf_sub = io.StringIO()
        with mock.patch("bili_common.shutil.which", return_value=None), \
             mock.patch("bili_common.ensure_anon_cookie", return_value=""), \
             mock.patch("bili_common.get_view_or_raise", return_value=fake_view), \
             mock.patch("bili_common.get_subtitles_full", return_value=("只取字幕。", "CC字幕", "zh", [(0.0, 1.0, "只取字幕。")])), \
             mock.patch("bili_common.get_chapters", return_value=[]), \
             mock.patch("bili_common.get_official_summary", return_value=None), \
             mock.patch("bili_common.get_top_comments", return_value=[]), \
             mock.patch.object(sys, "argv", [
                 "video_digest.py", "https://www.bilibili.com/video/BV1xx411c7mD",
                 "-o", str(self.out_dir), "--no-frames", "--json",
             ]), \
             contextlib.redirect_stdout(buf_sub), \
             contextlib.redirect_stderr(io.StringIO()):
            rc_sub = vd.main()
        self.assertEqual(rc_sub, 0)
        sub_obj = json.loads(buf_sub.getvalue().strip())
        self.assertTrue(sub_obj["ok"])
        self.assertEqual(sub_obj["frame_count"], 0)

    def test_11_spot_check_at_timestamps_and_preserve_meta(self):
        # 11a. parse_timestamps formats, dedupe/sort, and invalid rejection
        self.assertEqual(vsf.parse_timestamps("165.5, 02:40, 02:40, 01:00:05"), [160.0, 165.5, 3605.0])
        for bad in ("", "-5", "02:70", "01:60:00", "abc", "1:2:3:4"):
            with self.assertRaises(ValueError):
                vsf.parse_timestamps(bad)

        # 11b. --at skips probe scan, grabs exact frames, preserves existing meta.json
        vdir = self.out_dir / "BV1at1234567_点查测试"
        vdir.mkdir(parents=True, exist_ok=True)
        meta_file = vdir / "meta.json"
        orig_meta = '{"keep": "original_meta"}'
        meta_file.write_text(orig_meta, encoding="utf-8")

        fake_prep = {
            "bvid": "BV1at1234567", "page": 1, "part": "", "total_pages": 1,
            "cid": 222, "title": "点查测试", "duration": 20.0, "duration_api": 20.0,
            "duration_stream": 20.0, "width": 1920, "height": 1080, "fps": 0.0,
            "low_url": "https://low1", "low_urls": ["https://low1"], "low_q": "640x360",
            "high_url": "https://hi1", "high_urls": ["https://hi1"], "high_q": "1920x1080",
            "codec": "avc1",
        }

        def fake_grab(points, outdir, **kw):
            outdir.mkdir(parents=True, exist_ok=True)
            out = []
            for t in points:
                fp = outdir / f"f{t:08.2f}s.jpg"
                fp.write_bytes(b"JPGAT")
                out.append((t, str(fp)))
            return out

        buf = io.StringIO()
        with mock.patch("bili_common.require_ffmpeg"), \
             mock.patch("video_scene_frames.bili_prepare", return_value=fake_prep), \
             mock.patch("video_scene_frames.bili_download_probe", side_effect=AssertionError("should not download probe")), \
             mock.patch("video_scene_frames.scan_scores", side_effect=AssertionError("should not scan scores")), \
             mock.patch("video_scene_frames.grab_frames", side_effect=fake_grab), \
             mock.patch.object(sys, "argv", [
                 "video_scene_frames.py", "https://www.bilibili.com/video/BV1at1234567",
                 "-o", str(self.out_dir), "--at", "00:01,00:02.5", "--json",
             ]), \
             contextlib.redirect_stdout(buf), \
             contextlib.redirect_stderr(io.StringIO()):
            rc = vsf.main()
        self.assertEqual(rc, 0)
        res = json.loads(buf.getvalue().strip())
        self.assertTrue(res["ok"])
        self.assertEqual(res["mode"], "at")
        self.assertEqual(res["points"], [1.0, 2.5])
        self.assertEqual(res["frame_count"], 2)
        self.assertEqual(meta_file.read_text(encoding="utf-8"), orig_meta)


class TestBiliEnhancements(VideoDigestTestBase):
    def test_12_wbi_anon_buvid_chapters_summary_and_comments(self):
        # 12a. extract_wbi_key & wbi_sign_params (deterministic w_rid & special char stripping)
        img_u = "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png"
        sub_u = "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png"
        mkey = bc.extract_wbi_key(img_u, sub_u)
        self.assertEqual(len(mkey), 32)
        qs = bc.wbi_sign_params({"bvid": "BV1xx", "foo": "a!b'c(d)*"}, mkey, wts=1700000000)
        self.assertIn("wts=1700000000", qs)
        self.assertIn("foo=abcd", qs)
        self.assertIn("w_rid=", qs)
        # Same inputs -> identical deterministic query string
        self.assertEqual(
            qs,
            bc.wbi_sign_params({"bvid": "BV1xx", "foo": "a!b'c(d)*"}, mkey, wts=1700000000),
        )

        # 12b. ensure_anon_cookie fetches spi once & caches; fills missing buvid3 for SESSDATA without leaking SESSDATA to cache
        self.assertEqual(
            bc.ensure_anon_cookie("SESSDATA=real; buvid3=EXISTinfoc"),
            "SESSDATA=real; buvid3=EXISTinfoc",
        )
        orig_cache = bc._ANON_BUVID_CACHE
        bc._ANON_BUVID_CACHE = None
        try:
            with mock.patch("bili_common.api", return_value={"code": 0, "data": {"b_3": "B3X", "b_4": "B4Y"}}) as m_spi:
                ck1 = bc.ensure_anon_cookie("SESSDATA=real")
                ck2 = bc.ensure_anon_cookie("")
            self.assertIn("SESSDATA=real", ck1)
            self.assertIn("buvid3=B3Xinfoc", ck1)
            self.assertIn("buvid4=B4Y", ck1)
            self.assertIn("b_nut=", ck1)
            self.assertNotIn("SESSDATA", bc._ANON_BUVID_CACHE)
            self.assertNotIn("SESSDATA", ck2)
            self.assertIn("buvid3=B3Xinfoc", ck2)
            self.assertEqual(m_spi.call_count, 1)

            # Graceful fallback when /spi fails
            bc._ANON_BUVID_CACHE = None
            with mock.patch("bili_common.api", side_effect=OSError("network down")):
                self.assertEqual(bc.ensure_anon_cookie("SESSDATA=real"), "SESSDATA=real")
                self.assertEqual(bc.ensure_anon_cookie(""), "")
        finally:
            bc._ANON_BUVID_CACHE = orig_cache

        # 12b-2. -352 risk control detection & early stop in get_subtitles_full()
        class FakeRiskResp:
            def read(self):
                return json.dumps({"code": -352, "message": "风控校验失败"}).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with mock.patch("urllib.request.urlopen", return_value=FakeRiskResp()) as m_open:
            risk_res = bc.api("https://api.bilibili.com/x/player/v2?bvid=BV1xx&cid=1", retries=2)
        self.assertTrue(risk_res.get("_risk_controlled"))
        self.assertEqual(risk_res.get("code"), -352)
        self.assertEqual(m_open.call_count, 1)

        sub_warns = []
        with mock.patch("bili_common.api", return_value={"code": -352, "_risk_controlled": True}) as m_sub_api:
            stext, slabel, slan, ssegs = bc.get_subtitles_full(
                "BV1xx", 123, cookie="SESSDATA=real", warn_fn=sub_warns.append
            )
        self.assertEqual((stext, slabel, slan, ssegs), ("", "无字幕", "", []))
        self.assertEqual(m_sub_api.call_count, 1)
        self.assertTrue(any("-352" in w for w in sub_warns))

        # 12c. get_chapters, get_official_summary (valid & -504), and get_top_comments (pinned + hot dedupe)
        with mock.patch("bili_common.wbi_api", return_value={
            "code": 0,
            "data": {"view_points": [
                {"from": 45, "to": 90, "content": "实验验证"},
                {"from": 10, "to": 45, "content": "问题引入"},
            ]},
        }):
            chs = bc.get_chapters("BV1xx", 123)
        self.assertEqual([c["title"] for c in chs], ["问题引入", "实验验证"])

        with mock.patch("bili_common.wbi_api", return_value={
            "code": 0,
            "data": {"model_result": {
                "summary": "官方总结一句话。",
                "outline": [{"title": "第一章", "timestamp": 10, "part_outline": [{"timestamp": 12, "content": "要点A"}]}],
            }},
        }):
            summ = bc.get_official_summary("BV1xx", 123, 999)
        self.assertIsNotNone(summ)
        self.assertEqual(summ["summary"], "官方总结一句话。")
        self.assertEqual(summ["outline"][0]["points"][0]["content"], "要点A")

        with mock.patch("bili_common.wbi_api", return_value={"code": -504}):
            self.assertIsNone(bc.get_official_summary("BV1xx", 123, 999))

        with mock.patch("bili_common.api", return_value={
            "code": 0,
            "data": {
                "upper": {"top": {"rpid": 1, "like": 88, "member": {"uname": "UP"}, "content": {"message": "勘误：第2分钟写错了"}}},
                "replies": [
                    {"rpid": 1, "like": 88, "member": {"uname": "UP"}, "content": {"message": "勘误：第2分钟写错了"}},
                    {"rpid": 2, "like": 250, "member": {"uname": "课代表"}, "content": {"message": "省流：核心结论三点"}},
                ],
            },
        }):
            cms = bc.get_top_comments(555, limit=5)
        self.assertEqual(len(cms), 2)
        self.assertTrue(cms[0]["pinned"])
        self.assertFalse(cms[1]["pinned"])
        self.assertEqual(cms[1]["author"], "课代表")

        # 12d. pick_points must_include guarantees chapter anchors
        times = np.linspace(0.5, 60.0, 120, dtype=np.float32)
        scores = np.ones_like(times)
        pts = vsf.pick_points(scores, times, max_frames=6, min_gap=8.0, duration=60.0, snap_stable=False, must_include=[12.5, 44.0])
        self.assertIn(12.5, pts)
        self.assertIn(44.0, pts)

        # 12e. render_md renders chapters, official summary (with provenance warning), and comments
        md = vd.render_md({
            "kind": "bilibili",
            "bvid": "BV1xx411c7mD",
            "page": 1,
            "title": "测试增强档案",
            "author": "UP",
            "duration": 100,
            "sub_src": "CC字幕",
            "lan": "zh",
            "url": "https://www.bilibili.com/video/BV1xx411c7mD",
            "desc": "简介",
            "transcript": "正文",
            "segments": [(0.0, 2.0, "正文")],
            "chapters": chs,
            "official_summary": summ,
            "comments": cms,
        }, [], [])
        self.assertIn("## 视频章节", md)
        self.assertIn("[00:10](https://www.bilibili.com/video/BV1xx411c7mD?t=10) 问题引入", md)
        self.assertIn("## B站官方 AI 总结（平台生成，仅供参考）", md)
        self.assertIn("官方总结一句话。", md)
        self.assertIn("## 评论区精选（置顶 / 高赞）", md)
        self.assertIn("[置顶] **UP**（👍 88）：勘误：第2分钟写错了", md)
        self.assertIn("包含 B 站平台自动生成的官方 AI 总结", md)


class TestV102Enhancements(VideoDigestTestBase):
    def test_13_extract_source_and_pcdn_deprioritization(self):
        # 13a. App share text extraction (Bilibili / Douyin / balanced parens / bare BV / local file)
        bili_share = "【测试标题】 https://b23.tv/AbCdEf1，"
        self.assertEqual(bc.extract_source(bili_share), "https://b23.tv/AbCdEf1")

        dy_share = "5.12 复制打开抖音，看看【某作品】 https://v.douyin.com/iXyZ123/ 哈哈哈！"
        self.assertEqual(bc.extract_source(dy_share), "https://v.douyin.com/iXyZ123/")

        paren_wrapped = "(见 https://example.com/movie_(cut))。"
        self.assertEqual(bc.extract_source(paren_wrapped), "https://example.com/movie_(cut)")

        self.assertEqual(bc.extract_source("BV1xx411c7mD"), "BV1xx411c7mD")

        local_file = Path(self.tmp) / "my video (final).mp4"
        local_file.write_bytes(b"MP4")
        self.assertEqual(bc.extract_source(str(local_file)), str(local_file))

        # 13b. stream_urls moves slow PCDN nodes behind official upos/normal nodes while keeping them as fallback
        stream = {
            "baseUrl": "https://xy123.mcdn.bilivideo.cn:8080/live/stream.m4s",
            "backupUrl": [
                "https://114.114.114.114/edge.m4s",
                "https://edge.szbdyd.com/p2p.m4s",
                "https://cn-gd-fx-01-02.bilivideo.com/normal.m4s",
                "https://upos-sz-mirrorcos.bilivideo.com/upos.m4s",
            ],
        }
        ranked = bc.stream_urls(stream)
        self.assertEqual(len(ranked), 5)
        self.assertTrue(ranked[0].startswith("https://upos-sz-mirrorcos.bilivideo.com/"))
        self.assertTrue(ranked[1].startswith("https://cn-gd-fx-01-02.bilivideo.com/"))
        self.assertEqual(
            set(ranked[2:]),
            {
                "https://xy123.mcdn.bilivideo.cn:8080/live/stream.m4s",
                "https://114.114.114.114/edge.m4s",
                "https://edge.szbdyd.com/p2p.m4s",
            },
        )

    def test_14_stdlib_oaep_refresh_and_auto_throttle(self):
        # 14a. Stdlib RSA-OAEP correspondPath produces valid 256-char lowercase hex
        h1 = bl._correspond_path(1700000000000)
        h2 = bl._correspond_path(1700000000000)
        self.assertEqual(len(h1), 256)
        self.assertTrue(all(ch in "0123456789abcdef" for ch in h1))
        self.assertNotEqual(h1, h2)
        det_seed = b"\x01" * 32
        self.assertEqual(
            bl._correspond_path(1700000000000, _seed=det_seed),
            bl._correspond_path(1700000000000, _seed=det_seed),
        )

        # 14b. Missing ac_time_value -> clean missing_token error
        cred_path = Path(self.tmp) / "cred" / "credential.json"
        cred_path.parent.mkdir(parents=True, exist_ok=True)
        cred_path.write_text(json.dumps({"sessdata": "S_OLD", "bili_jct": "J_OLD"}), encoding="utf-8")
        rc_miss, res_miss = bl.refresh_login(cred_path=cred_path)
        self.assertEqual(rc_miss, 1)
        self.assertEqual(res_miss["status"], "missing_token")

        # 14c. not_needed when cookie/info says refresh=False
        seed_cred = {
            "sessdata": "OLD_SESS_SECRET",
            "bili_jct": "OLD_JCT_SECRET",
            "ac_time_value": "OLD_RT_SECRET",
            "buvid3": "ORIG_B3infoc",
            "buvid4": "ORIG_B4",
            "b_nut": "1700000000",
            "dedeuserid": "42",
        }
        cred_path.write_text(json.dumps(seed_cred), encoding="utf-8")

        import http.cookiejar

        class FakeResp:
            def __init__(self, body_data, set_cookies=(), content_encoding=""):
                self._raw = body_data.encode("utf-8") if isinstance(body_data, str) else body_data
                self._headers = email.message.Message()
                if content_encoding:
                    self._headers.add_header("Content-Encoding", content_encoding)
                for sc in set_cookies:
                    self._headers.add_header("Set-Cookie", sc)

            @property
            def headers(self):
                return self._headers

            def info(self):
                return self._headers

            def read(self):
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class FakeNotNeededOpener:
            def open(self, req, timeout=20):
                if "cookie/info" in req.full_url:
                    return FakeResp(json.dumps({"code": 0, "data": {"refresh": False, "timestamp": 1700000000000}}))
                raise AssertionError(f"unexpected url: {req.full_url}")

        with mock.patch("bili_login._make_opener", return_value=(http.cookiejar.CookieJar(), FakeNotNeededOpener())):
            rc_nn, res_nn = bl.refresh_login(cred_path=cred_path, force=False)
        self.assertEqual(rc_nn, 0)
        self.assertEqual(res_nn["status"], "not_needed")
        self.assertFalse(res_nn["refreshed"])

        # 14d. Full refresh success preserves buvid3/buvid4/b_nut, updates tokens, writes .bak, confirms, leaks zero secrets
        jar_ref = http.cookiejar.CookieJar()
        confirm_called = {"ok": False}

        class FakeRefreshOpener:
            def open(self, req, timeout=20):
                u = req.full_url
                if "cookie/info" in u:
                    return FakeResp(json.dumps({"code": 0, "data": {"refresh": True, "timestamp": 1700000000123}}))
                if "correspond/1/" in u:
                    gz = gzip.compress(b'<html><body><div id="1-name">CSRF_ONE_TIME</div></body></html>')
                    return FakeResp(gz, content_encoding="gzip")
                if "cookie/refresh" in u:
                    resp = FakeResp(
                        json.dumps({"code": 0, "data": {"refresh_token": "NEW_RT_SECRET"}}),
                        set_cookies=[
                            "SESSDATA=NEW_SESS_SECRET; Path=/; Domain=.bilibili.com",
                            "bili_jct=NEW_JCT_SECRET; Path=/; Domain=.bilibili.com",
                        ],
                    )
                    jar_ref.extract_cookies(resp, req)
                    return resp
                if "confirm/refresh" in u:
                    confirm_called["ok"] = True
                    return FakeResp(json.dumps({"code": 0}))
                if "web-interface/nav" in u:
                    return FakeResp(json.dumps({"code": 0, "data": {"isLogin": True, "uname": "RefreshedUser", "mid": 42}}))
                raise AssertionError(f"unexpected url: {u}")

        buf_ref_out = io.StringIO()
        buf_ref_err = io.StringIO()
        with mock.patch("bili_login._make_opener", return_value=(jar_ref, FakeRefreshOpener())), \
             mock.patch.object(sys, "argv", ["bili_login.py", "--refresh", "--cred-out", str(cred_path), "--json"]), \
             contextlib.redirect_stdout(buf_ref_out), \
             contextlib.redirect_stderr(buf_ref_err):
            rc_ref = bl.main()
        self.assertEqual(rc_ref, 0)
        self.assertTrue(confirm_called["ok"])
        ref_res = json.loads(buf_ref_out.getvalue().strip())
        self.assertTrue(ref_res["ok"])
        self.assertTrue(ref_res["refreshed"])
        self.assertEqual(ref_res["uname"], "RefreshedUser")

        new_saved = json.loads(cred_path.read_text(encoding="utf-8"))
        self.assertEqual(new_saved["sessdata"], "NEW_SESS_SECRET")
        self.assertEqual(new_saved["bili_jct"], "NEW_JCT_SECRET")
        self.assertEqual(new_saved["ac_time_value"], "NEW_RT_SECRET")
        self.assertEqual(new_saved["buvid3"], "ORIG_B3infoc")
        self.assertEqual(new_saved["buvid4"], "ORIG_B4")
        self.assertEqual(new_saved["b_nut"], "1700000000")
        bak_saved = json.loads(Path(str(cred_path) + ".bak").read_text(encoding="utf-8"))
        self.assertEqual(bak_saved["sessdata"], "OLD_SESS_SECRET")

        logs_all = buf_ref_out.getvalue() + buf_ref_err.getvalue()
        for sec in ("OLD_SESS_SECRET", "NEW_SESS_SECRET", "OLD_JCT_SECRET", "NEW_JCT_SECRET", "OLD_RT_SECRET", "NEW_RT_SECRET"):
            self.assertNotIn(sec, logs_all)

        # 14e. maybe_auto_refresh throttles within 24h & respects VIDEO_DIGEST_NO_AUTO_REFRESH
        os.environ.pop("BILIBILI_COOKIE", None)
        os.environ["VIDEO_DIGEST_NO_AUTO_REFRESH"] = "1"
        with mock.patch("bili_login.refresh_login") as m_ref_skip:
            self.assertFalse(bl.maybe_auto_refresh(cred_path=cred_path))
            self.assertEqual(m_ref_skip.call_count, 0)

        os.environ.pop("VIDEO_DIGEST_NO_AUTO_REFRESH", None)
        with mock.patch("bili_login.refresh_login", return_value=(0, {"ok": True, "refreshed": True})) as m_ref_auto:
            self.assertTrue(bl.maybe_auto_refresh(cred_path=cred_path, min_interval_sec=86400, log_fn=lambda _: None))
            # Second call within 24h must hit marker throttle (0 network calls)
            self.assertFalse(bl.maybe_auto_refresh(cred_path=cred_path, min_interval_sec=86400, log_fn=lambda _: None))
            self.assertEqual(m_ref_auto.call_count, 1)

    def test_15_check_diagnose_normal_and_risk_controlled(self):
        cred_path = Path(self.tmp) / "diag_cred.json"
        secret_s = "DIAG_SESS_999"
        cred_path.write_text(
            json.dumps({
                "sessdata": secret_s,
                "bili_jct": "DIAG_JCT_888",
                "ac_time_value": "DIAG_RT_777",
                "buvid3": "DIAG_B3infoc",
                "buvid4": "DIAG_B4",
                "b_nut": "1700000000",
            }),
            encoding="utf-8",
        )
        os.environ.pop("BILIBILI_COOKIE", None)

        class FakeDiagResp:
            def __init__(self, payload):
                self._raw = json.dumps(payload).encode("utf-8")

            def read(self):
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class FakeDiagOpener:
            def open(self, req, timeout=20):
                if "web-interface/nav" in req.full_url:
                    return FakeDiagResp({"code": 0, "data": {"isLogin": True, "uname": "DiagUser", "mid": 7}})
                if "cookie/info" in req.full_url:
                    return FakeDiagResp({"code": 0, "data": {"refresh": False}})
                raise AssertionError(f"unexpected opener url: {req.full_url}")

        # Normal state
        buf_ok = io.StringIO()
        with mock.patch("bili_login._make_opener", return_value=(None, FakeDiagOpener())), \
             mock.patch("bili_common.api", return_value={"code": 0, "data": {"list": [{"bvid": "BV1ok", "cid": 11}]}}), \
             mock.patch("bili_common.wbi_api", return_value={"code": 0, "data": {"subtitle": {"subtitles": [{"lan": "ai-zh"}]}}}), \
             mock.patch.object(sys, "argv", ["bili_login.py", "--check", "--diagnose", "--cred-out", str(cred_path), "--json"]), \
             contextlib.redirect_stdout(buf_ok), \
             contextlib.redirect_stderr(io.StringIO()):
            rc1 = bl.main()
        self.assertEqual(rc1, 0)
        d_ok = json.loads(buf_ok.getvalue().strip())
        self.assertTrue(d_ok["logged_in"])
        diag = d_ok["diagnosis"]
        self.assertTrue(diag["fingerprint"]["has_buvid3"])
        self.assertTrue(diag["fingerprint"]["buvid3_infoc"])
        self.assertTrue(diag["fingerprint"]["has_refresh_token"])
        self.assertFalse(diag["refresh_needed"])
        self.assertEqual(diag["subtitle_probe"]["status"], "ok")
        self.assertTrue(diag["subtitle_probe"]["has_subtitles"])
        self.assertNotIn(secret_s, buf_ok.getvalue())

        # -352 risk_controlled probe state
        buf_risk = io.StringIO()
        with mock.patch("bili_login._make_opener", return_value=(None, FakeDiagOpener())), \
             mock.patch("bili_common.api", return_value={"code": 0, "data": {"list": [{"bvid": "BV1risk", "cid": 22}]}}), \
             mock.patch("bili_common.wbi_api", return_value={"code": -352, "_risk_controlled": True}), \
             mock.patch.object(sys, "argv", ["bili_login.py", "--check", "--diagnose", "--cred-out", str(cred_path), "--json"]), \
             contextlib.redirect_stdout(buf_risk), \
             contextlib.redirect_stderr(io.StringIO()):
            rc2 = bl.main()
        self.assertEqual(rc2, 0)
        d_risk = json.loads(buf_risk.getvalue().strip())
        self.assertEqual(d_risk["diagnosis"]["subtitle_probe"]["status"], "risk_controlled")
        self.assertEqual(d_risk["diagnosis"]["subtitle_probe"]["code"], -352)


class TestFindCropVerification(VideoDigestTestBase):
    def test_16_crop_spec_and_pillow_crop_and_pad(self):
        # 16a. parse_crop_spec presets, normalized, pixel, and invalid inputs
        self.assertEqual(vsf.parse_crop_spec("BOTTOM"), ("ratio", 0.0, 0.72, 1.0, 0.28, "bottom"))
        self.assertEqual(vsf.parse_crop_spec("top"), ("ratio", 0.0, 0.0, 1.0, 0.28, "top"))
        self.assertEqual(vsf.parse_crop_spec("center"), ("ratio", 0.15, 0.15, 0.70, 0.70, "center"))
        self.assertEqual(vsf.parse_crop_spec("0.1,0.5,0.8,0.4"), ("ratio", 0.1, 0.5, 0.8, 0.4, "crop"))
        self.assertEqual(vsf.parse_crop_spec("100,200,400,150"), ("px", 100.0, 200.0, 400.0, 150.0, "crop"))
        for bad in ("", "unknown", "0.1,0.2", "0,0,0,0.5", "-0.1,0,0.5,0.5", "0.1,0.2,abc,0.3"):
            with self.assertRaises(ValueError):
                vsf.parse_crop_spec(bad)

        # 16b. crop_frame_file crops and upscales small bottom strips
        src_img = Path(self.tmp) / "f00010.00s.jpg"
        Image.new("RGB", (640, 360), (20, 40, 80)).save(src_img)
        crops_dir = Path(self.tmp) / "crops"
        bottom_crop = vsf.crop_frame_file(src_img, vsf.parse_crop_spec("bottom"), crops_dir)
        self.assertTrue(Path(bottom_crop).is_file())
        with Image.open(bottom_crop) as cim:
            # 640x101 (bottom 28% of 360) upscaled 2x -> 1280x202
            self.assertEqual(cim.size, (1280, 202))

        # 16c. expand_with_pad boundary clamping and deduplication
        self.assertEqual(vsf.expand_with_pad([0.5, 19.5], pad_sec=1.5, duration=20.0), [0.0, 0.5, 2.0, 18.0, 19.5, 19.85])

        # 16d. --at with --pad and --crop end-to-end JSON output
        fake_prep = {
            "bvid": "BV1cp1234567", "page": 1, "part": "", "total_pages": 1,
            "cid": 333, "title": "裁切测试", "duration": 30.0, "duration_api": 30.0,
            "duration_stream": 30.0, "width": 1280, "height": 720, "fps": 0.0,
            "low_url": "https://low1", "low_urls": ["https://low1"], "low_q": "640x360",
            "high_url": "https://hi1", "high_urls": ["https://hi1"], "high_q": "1280x720",
            "codec": "avc1",
        }
        seen_pts = []

        def fake_grab_pad(points, outdir, **kw):
            seen_pts.extend(points)
            outdir.mkdir(parents=True, exist_ok=True)
            out = []
            for t in points:
                fp = outdir / f"f{t:08.2f}s.jpg"
                Image.new("RGB", (640, 360), (15, 60, 90)).save(fp)
                out.append((t, str(fp)))
            return out

        buf = io.StringIO()
        with mock.patch("bili_common.require_ffmpeg"), \
             mock.patch("video_scene_frames.bili_prepare", return_value=fake_prep), \
             mock.patch("video_scene_frames.grab_frames", side_effect=fake_grab_pad), \
             mock.patch.object(sys, "argv", [
                 "video_scene_frames.py", "https://www.bilibili.com/video/BV1cp1234567",
                 "-o", str(self.out_dir), "--at", "10.0", "--pad", "1.5", "--crop", "bottom", "--json",
             ]), \
             contextlib.redirect_stdout(buf), \
             contextlib.redirect_stderr(io.StringIO()):
            rc = vsf.main()
        self.assertEqual(rc, 0)
        self.assertEqual(seen_pts, [8.5, 10.0, 11.5])
        res = json.loads(buf.getvalue().strip())
        self.assertTrue(res["ok"])
        self.assertEqual(res["mode"], "at")
        self.assertEqual(len(res["crops"]), 3)
        self.assertTrue(all("crop_file" in f and Path(f["crop_file"]).is_file() for f in res["frames"]))

    def test_17_find_and_grab_reuse_cross_segment_and_ai_notice(self):
        # Create archived folder with single-segment match, cross-segment match, and one nearby frame
        adir = self.out_dir / "BV1fd1234567_校对测试"
        (adir / "frames").mkdir(parents=True, exist_ok=True)
        existing_f = adir / "frames" / "f00113.00s.jpg"
        Image.new("RGB", (640, 360), (30, 80, 120)).save(existing_f)

        meta = {
            "source": "https://www.bilibili.com/video/BV1fd1234567",
            "name": adir.name,
            "info": {
                "kind": "bilibili",
                "bvid": "BV1fd1234567",
                "title": "校对测试",
                "url": "https://www.bilibili.com/video/BV1fd1234567",
                "duration": 200.0,
                "sub_src": "AI字幕",
                "segments": [
                    [10.0, 12.0, "就像这"],
                    [12.0, 15.0, "ROPIC的公司"],
                    [112.0, 114.0, "我们看下面的蓝牙版式示例"],
                ],
            },
            "frames": [
                {"t": 113.0, "file": str(existing_f), "representative": False},
            ],
        }
        (adir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

        # 17a. Full reuse hit -> zero grab_at / zero ffmpeg + bottom crop generation via CLI
        buf_reuse = io.StringIO()
        with mock.patch("bili_common.require_ffmpeg", side_effect=AssertionError("should not require ffmpeg")), \
             mock.patch("video_scene_frames.grab_at", side_effect=AssertionError("should not grab")), \
             mock.patch.object(sys, "argv", [
                 "video_scene_frames.py", str(adir),
                 "--find", "蓝牙版式", "--crop", "bottom", "--json",
             ]), \
             contextlib.redirect_stdout(buf_reuse), \
             contextlib.redirect_stderr(io.StringIO()):
            rc1 = vsf.main()
        self.assertEqual(rc1, 0)
        res1 = json.loads(buf_reuse.getvalue().strip())
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["mode"], "find")
        self.assertEqual(res1["reused_count"], 1)
        self.assertEqual(res1["grabbed_count"], 0)
        self.assertEqual(res1["unmatched_terms"], [])
        self.assertEqual(len(res1["matches"]), 1)
        self.assertTrue(res1["matches"][0]["frames"][0]["reused"])
        self.assertTrue(Path(res1["matches"][0]["frames"][0]["crop_file"]).is_file())

        # 17b. Mixed query: reused ("蓝牙版式") + cross-segment missing ("这ROPIC") + unmatched ("不存在词")
        grab_calls = []

        def fake_grab_at(src, outroot, timestamps, **kw):
            grab_calls.append(list(timestamps))
            out_frames = []
            for t in timestamps:
                fp = adir / "frames" / f"f{t:08.2f}s.jpg"
                Image.new("RGB", (640, 360), (90, 50, 20)).save(fp)
                out_frames.append({"t": t, "file": str(fp)})
            return {"name": adir.name, "out_dir": str(adir), "points": list(timestamps), "frames": out_frames, "crops": [], "duration": 200.0}

        with mock.patch("video_scene_frames.grab_at", side_effect=fake_grab_at):
            res2 = vsf.find_and_grab(
                "https://www.bilibili.com/video/BV1fd1234567",
                self.out_dir,
                "蓝牙版式,这ROPIC,不存在词",
                crop_spec="bottom",
            )
        self.assertEqual(len(grab_calls), 1)
        self.assertEqual(grab_calls[0], [12.0])
        self.assertEqual(res2["reused_count"], 1)
        self.assertEqual(res2["grabbed_count"], 1)
        self.assertEqual(res2["unmatched_terms"], ["不存在词"])
        self.assertEqual([m["term"] for m in res2["matches"]], ["蓝牙版式", "这ROPIC"])
        self.assertFalse(res2["matches"][1]["frames"][0]["reused"])
        self.assertTrue(Path(res2["matches"][1]["frames"][0]["crop_file"]).is_file())

        # 17c. render_md shows --find reminder only for AI字幕, not CC字幕
        base_info = {
            "kind": "bilibili", "bvid": "BV1fd1234567", "page": 1, "title": "校对测试",
            "author": "UP", "duration": 100, "lan": "ai-zh",
            "url": "https://www.bilibili.com/video/BV1fd1234567",
            "desc": "简介", "transcript": "测试AI字幕正文", "segments": [(0.0, 2.0, "测试AI字幕正文")],
        }
        md_ai = vd.render_md({**base_info, "sub_src": "AI字幕"}, [], [])
        md_cc = vd.render_md({**base_info, "sub_src": "CC字幕"}, [], [])
        self.assertIn("--find", md_ai)
        self.assertIn("--crop bottom", md_ai)
        self.assertNotIn("--find", md_cc)

    def test_18_hard_sub_detection_and_subtitle_strip_sheets(self):
        # 18a. Synthetic hard-sub frames vs smooth gradient vs static watermark
        hard_frames = []
        static_frames = []
        smooth_frames = []
        for idx in range(5):
            # Smooth frame (no subtitles)
            sm = np.full((360, 640, 3), 40 + idx * 5, dtype=np.uint8)
            smooth_frames.append(sm)

            # Frame with changing high-contrast bottom text-like strokes (grid strokes)
            hf = np.full((360, 640, 3), 30, dtype=np.uint8)
            y_start = 290 + (idx % 2) * 4
            for row_i, y in enumerate(range(y_start, y_start + 24, 4)):
                for col_j, x in enumerate(range(100 + idx * 12, 540, 6)):
                    if (row_i + col_j + idx) % 2 == 0:
                        hf[y:y + 3, x:x + 4] = 245
            hard_frames.append(hf)

            # Static bottom watermark (identical across frames -> med_diff == 0)
            st = np.full((360, 640, 3), 30, dtype=np.uint8)
            for x in range(120, 520, 8):
                st[296:318, x:x + 4] = 245
            static_frames.append(st)

        res_hard = vsf.detect_bottom_hard_subs_from_arrays(hard_frames, is_portrait=False)
        res_smooth = vsf.detect_bottom_hard_subs_from_arrays(smooth_frames, is_portrait=False)
        res_static = vsf.detect_bottom_hard_subs_from_arrays(static_frames, is_portrait=False)
        self.assertTrue(res_hard["detected"], f"expected detected=True, got {res_hard}")
        self.assertFalse(res_smooth["detected"], f"expected detected=False, got {res_smooth}")
        self.assertFalse(res_static["detected"], f"expected detected=False for static overlay, got {res_static}")

        # 18b. select_subtitle_strip_times caps long segment list to max_strips=48
        long_segs = [(i * 4.0, i * 4.0 + 3.5, f"第{i}句字幕") for i in range(120)]
        picked_pts = vsf.select_subtitle_strip_times(480.0, segments=long_segs, max_strips=48)
        self.assertEqual(len(picked_pts), 48)
        self.assertEqual(picked_pts, sorted(picked_pts))

        # 18c. render_subtitle_strip_sheets paginates (16+16+3), shrinks trailing page, caps at max_sheets=3
        strip_items = [(float(i * 3 + 1), Image.new("RGB", (640, 72), (20 + i, 50, 90))) for i in range(35)]
        sheets35, meta35 = vsf.render_subtitle_strip_sheets(
            strip_items, Path(self.tmp) / "strips35", rows_per_sheet=16, max_sheets=3
        )
        self.assertEqual(len(sheets35), 3)
        self.assertEqual(meta35["strips"], 35)
        with Image.open(sheets35[0]) as s0, Image.open(sheets35[2]) as s2:
            self.assertEqual(s0.size[0], s2.size[0])
            self.assertLess(s2.size[1], s0.size[1])

        strip_items60 = [(float(i * 2), Image.new("RGB", (640, 72), (80, 60, 40))) for i in range(60)]
        sheets60, meta60 = vsf.render_subtitle_strip_sheets(
            strip_items60, Path(self.tmp) / "strips60", rows_per_sheet=16, max_sheets=3
        )
        self.assertEqual(len(sheets60), 3)
        self.assertEqual(meta60["strips"], 48)

        # 18d. video_digest auto/off gating by sub_src & --no-subtitle-strip + render_md notice
        os.environ.pop("BILIBILI_COOKIE", None)
        os.environ["BILIBILI_CRED_PATH"] = str(Path(self.tmp) / "no_cred.json")
        fake_view = {"title": "硬字幕自检片", "cid": 111, "aid": 222, "duration": 60, "desc": "", "owner": {"name": "UP"}}
        seen_modes = []

        def fake_proc_strip(src, outroot, **kw):
            seen_modes.append(kw.get("subtitle_strip"))
            name = kw["name_override"]
            jf = outroot / name / "frames" / "f00001.00s.jpg"
            jf.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (640, 360), (40, 40, 40)).save(jf)
            strip_p = outroot / name / "sheets" / "sub_strip_01.jpg"
            strip_p.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (1052, 110), (30, 30, 30)).save(strip_p)
            return {
                "name": name, "points": [1.0],
                "contact_sheets": [], "sheet_layout": {"orientation": "landscape", "cols": 1, "rows": 1, "cell": [960, 540]},
                "subtitle_strips": [str(strip_p)] if kw.get("subtitle_strip") != "off" else [],
                "hard_sub_detection": {"detected": True} if kw.get("subtitle_strip") == "auto" else None,
                "video_kind": "讲解/录屏",
                "frames": [{"t": 1.0, "file": str(jf), "representative": True}],
            }

        for sub_label, extra_args, exp_mode in (
            ("AI字幕", [], "auto"),
            ("CC字幕", [], "off"),
            ("AI字幕", ["--no-subtitle-strip"], "off"),
        ):
            buf_vd = io.StringIO()
            with mock.patch("bili_common.require_ffmpeg"), \
                 mock.patch("bili_common.ensure_anon_cookie", return_value="buvid3=anon3"), \
                 mock.patch("bili_common.get_view_or_raise", return_value=fake_view), \
                 mock.patch("bili_common.get_subtitles_full", return_value=("字幕内容", sub_label, "zh", [(0.0, 2.0, "字幕内容")])), \
                 mock.patch("bili_common.get_chapters", return_value=[]), \
                 mock.patch("bili_common.get_official_summary", return_value=None), \
                 mock.patch("bili_common.get_top_comments", return_value=[]), \
                 mock.patch("video_scene_frames.process", side_effect=fake_proc_strip), \
                 mock.patch.object(sys, "argv", [
                     "video_digest.py", "https://www.bilibili.com/video/BV1st1234567",
                     "-o", str(self.out_dir), "--force", "--json", *extra_args,
                 ]), \
                 contextlib.redirect_stdout(buf_vd), \
                 contextlib.redirect_stderr(io.StringIO()):
                rc_vd = vd.main()
            self.assertEqual(rc_vd, 0)
            res_vd = json.loads(buf_vd.getvalue().strip())
            self.assertEqual(seen_modes[-1], exp_mode)
            if exp_mode == "auto":
                self.assertEqual(len(res_vd["subtitle_strips"]), 1)
                md_text = Path(res_vd["index_md"]).read_text(encoding="utf-8")
                self.assertIn("### 底部硬字幕校对条带（1 张）", md_text)
                self.assertIn("--no-subtitle-strip", md_text)
            else:
                self.assertEqual(res_vd["subtitle_strips"], [])


def _make_mock_mp4_header(width: int, height: int, rotate_90: bool = False, codec: bytes = b"avc1") -> bytes:
    """Build a minimal binary blob containing valid tkhd + stsd MP4 boxes for unit testing."""
    import struct

    tkhd = bytearray(92)
    tkhd[0:4] = struct.pack(">I", 92)
    tkhd[4:8] = b"tkhd"
    tkhd[8] = 0  # version 0
    off = 8 + 4 + 20 + 16
    if rotate_90:
        # 90-degree rotation matrix -> matrix_a == 0, matrix_b != 0; swap width & height when encoded
        struct.pack_into(">ii", tkhd, off, 0, 1 << 16)
        enc_w, enc_h = height, width
    else:
        struct.pack_into(">ii", tkhd, off, 1 << 16, 0)
        enc_w, enc_h = width, height
    struct.pack_into(">II", tkhd, off + 36, enc_w << 16, enc_h << 16)

    stsd = bytearray(24)
    stsd[0:4] = struct.pack(">I", 24)
    stsd[4:8] = b"stsd"
    stsd[20:24] = codec
    return b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + bytes(tkhd) + bytes(stsd)


class TestDouyinSupport(VideoDigestTestBase):
    def test_19_douyin_url_ttwid_router_and_mp4_header(self):
        # 19a. URL & share-text recognition
        for valid in (
            "5.12 复制打开抖音，看看【测试作者】 #测试  https://v.douyin.com/MockCode123/ 04/21",
            "https://v.douyin.com/MockCode123/",
            "https://www.douyin.com/video/7000000000000000001?previous_page=main",
            "https://www.iesdouyin.com/share/note/7000000000000000002/",
            "https://www.douyin.com/discover?modal_id=7000000000000000003",
        ):
            self.assertTrue(dc.is_douyin(valid), msg=f"should match Douyin: {valid}")
        for invalid in (
            "https://www.bilibili.com/video/BV1xx411c7mD",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "./local_clip.mp4",
        ):
            self.assertFalse(dc.is_douyin(invalid), msg=f"should not match Douyin: {invalid}")

        # 19b. Short URL redirect + ttwid retry + gzip _ROUTER_DATA parsing
        class FakeDyResp:
            def __init__(self, final_url, body_bytes=b"", headers_dict=None, set_cookies=()):
                self._url = final_url
                self._raw = body_bytes
                self._headers = email.message.Message()
                for k, v in (headers_dict or {}).items():
                    self._headers.add_header(k, v)
                for sc in set_cookies:
                    self._headers.add_header("Set-Cookie", sc)

            def geturl(self):
                return self._url

            @property
            def headers(self):
                return self._headers

            def read(self, n=-1):
                return self._raw if n < 0 else self._raw[:n]

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        seen_cookies = []
        sample_router = {
            "loaderData": {
                "video_(id)/page": {
                    "videoInfoRes": {
                        "item_list": [{
                            "aweme_id": "7000000000000000001",
                            "desc": "测试抖音标题\n第二行简介",
                            "create_time": 1700000000,
                            "author": {"nickname": "测试号主"},
                            "statistics": {"digg_count": 120, "comment_count": 15, "collect_count": 30, "share_count": 9},
                            "chapter_list": [{"timestamp": 5, "desc": "开场"}],
                            "video": {
                                "duration": 18500,
                                "width": 1080,
                                "height": 1920,
                                "play_addr": {
                                    "uri": "v_mock_uri_1",
                                    "url_list": ["https://aweme.snssdk.com/aweme/v1/playwm/?video_id=v_mock_uri_1"],
                                },
                            },
                        }]
                    }
                }
            }
        }

        def fake_urlopen(req, timeout=15):
            u = req.full_url
            if "v.douyin.com/" in u:
                return FakeDyResp("https://www.iesdouyin.com/share/video/7000000000000000001/?from=share")
            if "iesdouyin.com/share/video/" in u:
                ck = req.headers.get("Cookie", "")
                seen_cookies.append(ck)
                if "ttwid=" not in ck:
                    html1 = '<html><script>window._ROUTER_DATA = {"loaderData":{"video_(id)/page":{"isSSR":1}}}</script></html>'
                    return FakeDyResp(
                        u,
                        gzip.compress(html1.encode("utf-8")),
                        headers_dict={"Content-Encoding": "gzip"},
                        set_cookies=["ttwid=MOCK_TTWID_VAL; Path=/"],
                    )
                html2 = f"<html><script>window._ROUTER_DATA = {json.dumps(sample_router, ensure_ascii=False)}</script></html>"
                return FakeDyResp(
                    u,
                    gzip.compress(html2.encode("utf-8")),
                    headers_dict={"Content-Encoding": "gzip"},
                )
            raise AssertionError(f"unexpected url: {u}")

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            aid, item = dc.fetch_douyin_item("看这个 https://v.douyin.com/MockCode123/")
        self.assertEqual(aid, "7000000000000000001")
        self.assertEqual(len(seen_cookies), 2)
        self.assertIn("ttwid=MOCK_TTWID_VAL", seen_cookies[1])
        parsed = dc.parse_douyin_item(aid, item)
        self.assertEqual(parsed["title"], "测试抖音标题")
        self.assertEqual(parsed["author"], "测试号主")
        self.assertEqual(parsed["duration"], 18.5)
        self.assertEqual(parsed["stats"]["likes"], 120)
        self.assertEqual(parsed["chapters"], [{"from": 5.0, "title": "开场"}])
        self.assertEqual(parsed["fallback_play_urls"], ["https://aweme.snssdk.com/aweme/v1/play/?video_id=v_mock_uri_1"])

        # 19c. Private / deleted filter_list raises permanent DouyinError
        priv_router = {
            "loaderData": {
                "video_(id)/page": {
                    "videoInfoRes": {
                        "item_list": [],
                        "filter_list": [{"detail_msg": "该作品已设为私密"}],
                    }
                }
            }
        }
        priv_html = f"<html><script>window._ROUTER_DATA = {json.dumps(priv_router, ensure_ascii=False)}</script></html>".encode("utf-8")
        with mock.patch("urllib.request.urlopen", return_value=FakeDyResp("https://www.iesdouyin.com/share/video/7000000000000000001/", priv_html)):
            with self.assertRaises(dc.DouyinError) as ctx:
                dc.fetch_douyin_item("https://www.douyin.com/video/7000000000000000001")
        self.assertTrue(ctx.exception.permanent)
        self.assertIn("私密", str(ctx.exception))

        # 19d. probe_mp4_header parses landscape h264 and rotated portrait h265
        self.assertEqual(dc.probe_mp4_header(_make_mock_mp4_header(1920, 1080, False, b"avc1")), (1920, 1080, "h264"))
        self.assertEqual(dc.probe_mp4_header(_make_mock_mp4_header(1080, 1920, True, b"hvc1")), (1080, 1920, "h265"))

    def test_20_douyin_stream_probe_dedupe_timeout_and_short_gap(self):
        class FakeRangeResp:
            def __init__(self, final_url, body, total_size):
                self._url = final_url
                self._raw = body
                self.status = 206
                self._headers = email.message.Message()
                self._headers.add_header("Content-Type", "video/mp4")
                self._headers.add_header("Content-Range", f"bytes 0-{len(body) - 1}/{total_size}")

            def geturl(self):
                return self._url

            @property
            def headers(self):
                return self._headers

            def read(self, n=-1):
                return self._raw if n < 0 else self._raw[:n]

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        parsed = {
            "aweme_id": "7000000000000000001",
            "title": "竖屏测试",
            "author": "作者",
            "duration": 10.0,
            "width": 2160,
            "height": 3840,
            "video_uri": "v_uri_test",
            "fallback_play_urls": ["https://fallback.example/play.mp4"],
        }

        requested_ratios = []

        def fake_range_probe(req, timeout=6):
            u = req.full_url
            requested_ratios.append(u)
            if "ratio=720p" in u:
                raise TimeoutError("timed out")
            if "ratio=540p" in u:
                return FakeRangeResp("https://cdn.example/540.mp4", _make_mock_mp4_header(540, 960), 15_000_000)
            if "ratio=1080p" in u:
                return FakeRangeResp("https://cdn.example/1080.mp4", _make_mock_mp4_header(1080, 1920), 60_000_000)
            raise AssertionError(f"unexpected probe url (default should not be called): {u}")

        with mock.patch("urllib.request.urlopen", side_effect=fake_range_probe):
            res = dc.probe_douyin_streams(parsed)

        self.assertEqual(res["low_q"], "540x960")
        self.assertEqual(res["high_q"], "1080x1920")
        self.assertFalse(res["same_stream"])
        self.assertFalse(res["prefer_single_high"])
        self.assertTrue(res["low_url"].startswith("https://cdn.example/540.mp4"))
        self.assertTrue(res["high_url"].startswith("https://cdn.example/1080.mp4"))
        self.assertFalse(any("ratio=default" in u for u in requested_ratios))

        # Small high stream (<=12MB) or close size ratio triggers prefer_single_high=True
        def fake_small_probe(req, timeout=6):
            u = req.full_url
            if "ratio=540p" in u:
                return FakeRangeResp("https://cdn.example/540s.mp4", _make_mock_mp4_header(540, 960), 2_400_000)
            if "ratio=1080p" in u:
                return FakeRangeResp("https://cdn.example/1080s.mp4", _make_mock_mp4_header(1080, 1920), 3_000_000)
            raise AssertionError(f"720p should not be probed when 540p+1080p succeeded: {u}")

        with mock.patch("urllib.request.urlopen", side_effect=fake_small_probe):
            res_small = dc.probe_douyin_streams(parsed)
        self.assertTrue(res_small["prefer_single_high"])

        def fake_close_probe(req, timeout=6):
            u = req.full_url
            if "ratio=540p" in u:
                return FakeRangeResp("https://cdn.example/540c.mp4", _make_mock_mp4_header(576, 1024), 11_960_000)
            if "ratio=1080p" in u:
                return FakeRangeResp("https://cdn.example/1080c.mp4", _make_mock_mp4_header(1080, 1920), 14_700_000)
            raise TimeoutError("unexpected")

        with mock.patch("urllib.request.urlopen", side_effect=fake_close_probe):
            res_close = dc.probe_douyin_streams(parsed)
        self.assertTrue(res_close["prefer_single_high"])

        # Fallback to 720p when 1080p times out concurrently
        seen_fb720 = []

        def fake_1080_timeout(req, timeout=6):
            u = req.full_url
            seen_fb720.append(u)
            if "ratio=1080p" in u:
                raise TimeoutError("1080p timed out")
            if "ratio=540p" in u:
                return FakeRangeResp("https://cdn.example/540f.mp4", _make_mock_mp4_header(540, 960), 13_000_000)
            if "ratio=720p" in u:
                return FakeRangeResp("https://cdn.example/720f.mp4", _make_mock_mp4_header(720, 1280), 30_000_000)
            raise AssertionError(f"unexpected: {u}")

        with mock.patch("urllib.request.urlopen", side_effect=fake_1080_timeout):
            res_720 = dc.probe_douyin_streams(parsed)
        self.assertEqual(res_720["high_q"], "720x1280")
        self.assertTrue(any("ratio=720p" in u for u in seen_fb720))

        # Dedupe when 540p and 1080p resolve to identical file size -> same_stream=True
        def fake_same_size(req, timeout=6):
            return FakeRangeResp("https://cdn.example/only.mp4", _make_mock_mp4_header(720, 1280), 2_100_000)

        with mock.patch("urllib.request.urlopen", side_effect=fake_same_size):
            res_same = dc.probe_douyin_streams(parsed)
        self.assertTrue(res_same["same_stream"])
        self.assertTrue(res_same["prefer_single_high"])

        # Short-video adaptive min_gap & max_frames cap vs explicit values
        self.assertEqual(vsf.effective_max_frames(6.6, max_frames=None, default_max=40), 8)
        self.assertEqual(vsf.effective_max_frames(22.0, max_frames=None, default_max=40), 12)
        self.assertEqual(vsf.effective_max_frames(45.0, max_frames=None, default_max=40), 18)
        self.assertEqual(vsf.effective_max_frames(300.0, max_frames=None, default_max=40), 40)
        self.assertEqual(vsf.effective_max_frames(6.6, max_frames=25, default_max=40), 25)
        self.assertLessEqual(vsf.effective_min_gap(6.6, min_gap=None, max_frames=8), 1.5)
        self.assertLessEqual(vsf.effective_min_gap(35.0, min_gap=None, max_frames=18), 3.0)
        self.assertGreater(vsf.effective_min_gap(600.0, min_gap=None, max_frames=40), 5.0)
        self.assertEqual(vsf.effective_min_gap(600.0, min_gap=8.0, max_frames=40), 8.0)

        # Portrait higher-positioned subtitles (y=0.68..0.78) must be detected by calibrated band
        portrait_hard = []
        for k in range(5):
            arr = np.full((320, 180, 3), 24, dtype=np.uint8)
            y0, y1 = int(320 * 0.68), int(320 * 0.78)
            x0, x1 = int(180 * (0.14 + 0.04 * (k % 3))), int(180 * 0.86)
            for yy in range(y0, y1, 4):
                for xx in range(x0, x1, 5):
                    arr[yy:yy + 2, xx:xx + 3] = 240 if ((yy + xx + k * 7) % 2 == 0) else 35
            portrait_hard.append(arr)
        self.assertTrue(vsf.detect_bottom_hard_subs_from_arrays(portrait_hard, is_portrait=True)["detected"])

    def test_21_douyin_video_and_images_end_to_end_offline(self):
        # 21a. Image post end-to-end without ffmpeg installed
        fake_images_item = {
            "aweme_id": "7000000000000000010",
            "desc": "图文测试标题\n详细图文正文说明",
            "author": {"nickname": "图文作者"},
            "statistics": {"digg_count": 55, "comment_count": 6, "collect_count": 12, "share_count": 2},
            "images": [
                {"width": 720, "height": 960, "url_list": ["https://img.example/1.jpeg"]},
                {"width": 720, "height": 960, "url_list": ["https://img.example/2.jpeg"]},
                {"width": 720, "height": 960, "url_list": ["https://img.example/3.jpeg"]},
            ],
        }
        buf_img = io.BytesIO()
        Image.new("RGB", (180, 240), (90, 120, 180)).save(buf_img, "JPEG")
        jpeg_bytes = buf_img.getvalue()

        class FakeImgResp:
            def read(self):
                return jpeg_bytes

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        out_buf = io.StringIO()
        with mock.patch("bili_common.require_ffmpeg", side_effect=RuntimeError("no ffmpeg")), \
             mock.patch("douyin_common.fetch_douyin_item", return_value=("7000000000000000010", fake_images_item)), \
             mock.patch("urllib.request.urlopen", return_value=FakeImgResp()), \
             mock.patch.object(sys, "argv", [
                 "video_digest.py", "看图文 https://v.douyin.com/MockImg01/", "-o", str(self.out_dir), "--json",
             ]), \
             contextlib.redirect_stdout(out_buf), \
             contextlib.redirect_stderr(io.StringIO()):
            rc = vd.main()

        self.assertEqual(rc, 0)
        res = json.loads(out_buf.getvalue().strip())
        self.assertTrue(res["ok"])
        self.assertEqual(res["media_kind"], "images")
        self.assertEqual(res["frame_count"], 3)
        self.assertTrue(res["contact_sheets"])
        self.assertTrue(Path(res["contact_sheets"][0]).is_file())
        md_txt = Path(res["index_md"]).read_text(encoding="utf-8")
        self.assertIn("- 作者：图文作者", md_txt)
        self.assertIn("- 类型：图文（3 张）", md_txt)
        self.assertIn("每格标序号", md_txt)
        self.assertIn("`#01` img_01.jpg", md_txt)
        self.assertEqual(bc.verify_archive(res["out_dir"], md_path=res["index_md"]), [])

        # 21b. Video post passes subtitle_strip="auto" and short adaptive min_gap
        fake_vid_item = {
            "aweme_id": "7000000000000000020",
            "desc": "短视频标题",
            "author": {"nickname": "视频作者"},
            "statistics": {"digg_count": 321, "comment_count": 10, "collect_count": 5, "share_count": 1},
            "video": {"duration": 9000, "width": 1080, "height": 1920, "play_addr": {"uri": "v_u20", "url_list": []}},
        }

        def fake_dy_proc(src, outroot, **kw):
            d = Path(outroot) / kw["name_override"]
            (d / "frames").mkdir(parents=True, exist_ok=True)
            jf = d / "frames" / "f00002.00s.jpg"
            Image.new("RGB", (180, 320), (40, 60, 80)).save(jf)
            return {
                "name": kw["name_override"],
                "points": [2.0],
                "contact_sheets": [],
                "sheet_layout": {"orientation": "portrait", "cols": 1, "rows": 1, "cell": [540, 960]},
                "subtitle_strips": [],
                "hard_sub_detection": {"detected": False},
                "video_kind": "实拍/剪辑",
                "frames": [{"t": 2.0, "file": str(jf), "representative": True}],
                "subtitle_strip_arg": kw.get("subtitle_strip"),
                "min_gap_arg": kw.get("min_gap"),
            }

        buf_v = io.StringIO()
        with mock.patch("bili_common.require_ffmpeg"), \
             mock.patch("douyin_common.fetch_douyin_item", return_value=("7000000000000000020", fake_vid_item)), \
             mock.patch("video_scene_frames.process", side_effect=fake_dy_proc) as m_proc, \
             mock.patch.object(sys, "argv", [
                 "video_digest.py", "https://www.douyin.com/video/7000000000000000020", "-o", str(self.out_dir), "--json",
             ]), \
             contextlib.redirect_stdout(buf_v), \
             contextlib.redirect_stderr(io.StringIO()):
            rc_v = vd.main()
        self.assertEqual(rc_v, 0)
        res_v = json.loads(buf_v.getvalue().strip())
        self.assertTrue(res_v["ok"])
        self.assertTrue(res_v["name"].startswith("dy_7000000000000000020_"))
        self.assertEqual(m_proc.call_args.kwargs.get("subtitle_strip"), "auto")
        self.assertIsNone(m_proc.call_args.kwargs.get("min_gap"))
        md_v = Path(res_v["index_md"]).read_text(encoding="utf-8")
        self.assertIn("- 作者：视频作者", md_v)
        self.assertIn("👍 321", md_v)

        # 21c. Temporary DouyinError falls back to yt-dlp; permanent DouyinError stops immediately
        fb_buf = io.StringIO()
        with mock.patch("bili_common.require_ffmpeg"), \
             mock.patch("douyin_common.fetch_douyin_item", side_effect=dc.DouyinError("分享页暂时异常", permanent=False)), \
             mock.patch("video_scene_frames.ytdlp_meta", return_value={"id": "fb1", "title": "兜底视频", "duration": 10}) as m_yt, \
             mock.patch("video_digest.fetch_ytdlp_subtitles", return_value=("", "无字幕", "", [])), \
             mock.patch("video_scene_frames.fetch_url"), \
             mock.patch.object(sys, "argv", [
                 "video_digest.py", "https://v.douyin.com/MockFb01/", "--no-frames", "-o", str(self.out_dir), "--json",
             ]), \
             contextlib.redirect_stdout(fb_buf), \
             contextlib.redirect_stderr(io.StringIO()):
            rc_fb = vd.main()
        self.assertEqual(rc_fb, 0)
        self.assertEqual(m_yt.call_count, 1)

        perm_buf = io.StringIO()
        with mock.patch("bili_common.require_ffmpeg"), \
             mock.patch("douyin_common.fetch_douyin_item", side_effect=dc.DouyinError("该作品已设为私密", permanent=True)), \
             mock.patch("video_scene_frames.ytdlp_meta") as m_yt_no, \
             mock.patch.object(sys, "argv", [
                 "video_digest.py", "https://v.douyin.com/MockPriv/", "--no-frames", "-o", str(self.out_dir), "--json",
             ]), \
             contextlib.redirect_stdout(perm_buf), \
             contextlib.redirect_stderr(io.StringIO()):
            rc_perm = vd.main()
        self.assertEqual(rc_perm, 1)
        self.assertEqual(m_yt_no.call_count, 0)
        self.assertIn("私密", json.loads(perm_buf.getvalue().strip())["error"])

    def test_22_bili_small_video_single_high_fast_path(self):
        # 22a. Shared DASH estimator & threshold helpers
        self.assertEqual(bc.estimate_dash_bytes({"bandwidth": 2_000_000}, 12.0), 3_000_000)
        self.assertIsNone(bc.estimate_dash_bytes({"bandwidth": 0}, 12.0))
        self.assertIsNone(bc.estimate_dash_bytes({}, 12.0))

        self.assertTrue(bc.should_prefer_single_high(500_000, 5_000_000))
        self.assertTrue(bc.should_prefer_single_high(13_000_000, 16_000_000))
        self.assertTrue(bc.should_prefer_single_high(50_000_000, 50_000_000, same_stream=True))
        self.assertFalse(bc.should_prefer_single_high(10_000_000, 80_000_000))
        self.assertFalse(bc.should_prefer_single_high(None, None))

        # 22b. Bilibili end-to-end fast path vs --dry vs long video
        def _fake_scores(path, fps=3.0, **kw):
            return (
                np.array([1.0, 20.0, 2.0, 18.0, 1.0, 15.0], dtype=np.float32),
                np.array([1.0, 3.0, 5.0, 7.0, 9.0, 11.0], dtype=np.float32),
                np.array([0.3, 0.3, 0.3, 0.3, 0.3, 0.3], dtype=np.float32),
            )

        fake_probe_mp4 = Path(self.tmp) / "probe_fast.mp4"
        fake_probe_mp4.write_bytes(b"\x00" * 20480)

        prep_small = {
            "bvid": "BV1fast00001", "page": 1, "part": "", "total_pages": 1, "cid": 11,
            "title": "B站短片直拉测试", "duration": 12.0, "duration_api": 12.0, "duration_stream": 12.0,
            "width": 1080, "height": 1920, "fps": 0.0,
            "low_url": "https://low1.example/a.m4s", "low_urls": ["https://low1.example/a.m4s"], "low_q": "360x640",
            "high_url": "https://hi1.example/a.m4s", "high_urls": ["https://hi1.example/a.m4s"], "high_q": "1080x1920",
            "codec": "avc1", "same_stream": False, "prefer_single_high": True,
        }

        dl_calls = []
        grab_calls = []

        def fake_dl(urls, dst, **kw):
            dl_calls.append(list(urls))
            return fake_probe_mp4

        def fake_grab(points, frames_dir, stream_url=None, backup_urls=None, headers="", src_path=None, gap=0.5, **kw):
            grab_calls.append({"stream_url": stream_url, "src_path": str(src_path) if src_path else None})
            Path(frames_dir).mkdir(parents=True, exist_ok=True)
            out = []
            for t in points[:4]:
                fp = Path(frames_dir) / f"f{t:08.2f}s.jpg"
                Image.new("RGB", (180, 320), (30, 50, 90)).save(fp)
                out.append((t, str(fp)))
            return out

        with mock.patch("bili_common.require_ffmpeg"), \
             mock.patch("video_scene_frames.bili_prepare", return_value=prep_small), \
             mock.patch("video_scene_frames.bili_download_probe", side_effect=fake_dl), \
             mock.patch("video_scene_frames.scan_scores", side_effect=_fake_scores), \
             mock.patch("video_scene_frames.grab_frames", side_effect=fake_grab), \
             mock.patch("video_scene_frames.dedupe_frames", side_effect=lambda fs, **kw: (fs, [])), \
             mock.patch("video_scene_frames.build_contact_sheets", return_value=([], {})):
            res_fast = vsf.process(
                "https://www.bilibili.com/video/BV1fast00001",
                self.out_dir,
                max_frames=None,
                default_max_frames=40,
                subtitle_strip="off",
            )
            self.assertEqual(dl_calls[-1], prep_small["high_urls"])
            self.assertIsNone(grab_calls[-1]["stream_url"])
            self.assertEqual(grab_calls[-1]["src_path"], str(fake_probe_mp4))
            self.assertTrue(res_fast["bili"]["prefer_single_high"])

            # --dry must still download only low_urls even when prefer_single_high=True
            vsf.process(
                "https://www.bilibili.com/video/BV1fast00001",
                self.out_dir,
                dry=True,
                force=True,
                subtitle_strip="off",
            )
            self.assertEqual(dl_calls[-1], prep_small["low_urls"])

            # Long video (prefer_single_high=False) keeps dual-stream low probe + remote Range seek
            prep_long = dict(prep_small, duration=300.0, duration_stream=300.0, prefer_single_high=False)
            with mock.patch("video_scene_frames.bili_prepare", return_value=prep_long):
                vsf.process(
                    "https://www.bilibili.com/video/BV1fast00001",
                    self.out_dir,
                    force=True,
                    subtitle_strip="off",
                )
            self.assertEqual(dl_calls[-1], prep_long["low_urls"])
            self.assertEqual(grab_calls[-1]["stream_url"], prep_long["high_url"])
            self.assertIsNone(grab_calls[-1]["src_path"])


class TestLongVideoOptimization(VideoDigestTestBase):
    def test_23_long_video_adaptive_curves_cue_boost_and_range_parser(self):
        # 23a. Adaptive max_frames, sample_fps, probe_timeout & H:MM:SS formatter
        self.assertEqual(vsf.effective_max_frames(6.6, None, 40), 8)
        self.assertEqual(vsf.effective_max_frames(300.0, None, 40), 40)
        self.assertEqual(vsf.effective_max_frames(2000.0, None, 40), 54)
        self.assertEqual(vsf.effective_max_frames(3600.0, None, 40), 72)
        self.assertEqual(vsf.effective_max_frames(7200.0, None, 40), 90)
        self.assertEqual(vsf.effective_max_frames(7200.0, max_frames=30, default_max=40), 30)

        self.assertEqual(vsf.effective_sample_fps(600.0, None), 3.0)
        self.assertEqual(vsf.effective_sample_fps(2400.0, None), 1.5)
        self.assertEqual(vsf.effective_sample_fps(5400.0, None), 1.0)
        self.assertEqual(vsf.effective_sample_fps(5400.0, 2.5), 2.5)

        self.assertEqual(vsf.effective_probe_timeout(300.0), 180)
        self.assertGreater(vsf.effective_probe_timeout(5400.0), 600)
        self.assertEqual(vsf.effective_probe_timeout(36000.0), 900)

        self.assertEqual(bc.format_ts_label(65.4), "01:05")
        self.assertEqual(bc.format_ts_label(3665.4), "1:01:05")
        self.assertEqual(bc.format_ts_label(3665.4, include_decimal=True), "1:01:05.4")

        # 23b. Visual cue extraction (all lengths) & soft boost never promotes 0-diff frames
        segs = [
            (2.0, 5.0, "我们先举个例子聊聊背景"),
            (10.0, 14.0, "大家看屏幕上这张架构图里的参数"),
            (11.0, 13.0, "如图所示这里对比明显"),
            (25.0, 28.0, "Check the benchmark chart on this slide"),
        ]
        cues = bc.extract_visual_cue_times(segs, min_gap_sec=3.0)
        self.assertEqual(len(cues), 2)
        self.assertTrue(10.0 <= cues[0] <= 12.0)
        self.assertTrue(25.0 <= cues[1] <= 27.0)

        base_scores = np.array([0.0, 20.0, 50.0, 0.0], dtype=np.float32)
        times_s = np.array([2.0, 11.0, 20.0, 26.0], dtype=np.float32)
        boosted = vsf.apply_visual_cue_boost(base_scores, times_s, cues, boost=1.5, window=1.5)
        self.assertEqual(float(boosted[0]), 0.0)
        self.assertAlmostEqual(float(boosted[1]), 30.0, places=3)
        self.assertEqual(float(boosted[2]), 50.0)
        self.assertEqual(float(boosted[3]), 0.0)

        # 23c. Local-normalized peak selection on long video prevents energetic intro from starving late PPT slides
        times_long = np.arange(1.0, 2401.0, 2.0, dtype=np.float32)
        scores_long = np.full(len(times_long), 3.0, dtype=np.float32)
        # First 10 min (0-600s): noisy high-action cuts with scores ~180..220
        for idx, t in enumerate(times_long):
            if t < 550.0 and idx % 5 == 0:
                scores_long[idx] = 200.0
        # Late PPT slide flips at t=1400s and t=2100s with modest score 45.0 (below global P90)
        scores_long[np.argmin(np.abs(times_long - 1400.0))] = 45.0
        scores_long[np.argmin(np.abs(times_long - 2100.0))] = 45.0
        pts_long = vsf.pick_points(
            scores_long, times_long, pct=90.0, max_frames=54, min_gap=8.0, duration=2400.0, snap_stable=False
        )
        self.assertTrue(any(abs(p - 1400.0) <= 5.0 for p in pts_long), f"late flip 1400s starved: {pts_long}")
        self.assertTrue(any(abs(p - 2100.0) <= 5.0 for p in pts_long), f"late flip 2100s starved: {pts_long}")

        # 23d. parse_time_range valid & invalid inputs
        self.assertEqual(vsf.parse_time_range("05:00-07:30", duration=1000.0), (300.0, 450.0))
        self.assertEqual(vsf.parse_time_range("120~300", duration=1000.0), (120.0, 300.0))
        self.assertEqual(vsf.parse_time_range("01:00:00-01:15:00", duration=5000.0), (3600.0, 4500.0))
        self.assertEqual(vsf.parse_time_range("-10:00", duration=1000.0), (0.0, 600.0))
        self.assertEqual(vsf.parse_time_range("15:00-", duration=1200.0), (900.0, 1200.0))
        for bad_rng in ("", "35:00", "20:00-10:00", "10:00-10:00"):
            with self.assertRaises(ValueError):
                vsf.parse_time_range(bad_rng, duration=2000.0)

    def test_24_long_video_sections_nav_exact_lines_and_streaming_strips(self):
        # 24a. Build a 45-min long video with chapters (one >15m to verify sub-splitting) and long transcript
        segs = []
        t = 5.0
        while t < 2680.0:
            segs.append((t, t + 8.0, f"这是第{int(t)}秒的关键技术讲解内容与参数说明。"))
            t += 22.0

        frames_dir = self.out_dir / "long_test" / "frames"
        frames_dir.mkdir(parents=True, exist_ok=True)
        # Intentionally place 0 frames inside [700, 1600) to trigger sparse section warning
        frame_times = [60.0, 320.0, 1750.0, 2200.0]
        frames = []
        for ft in frame_times:
            fp = frames_dir / f"f{ft:08.2f}s.jpg"
            Image.new("RGB", (160, 90), (20, 40, 70)).save(fp)
            frames.append({"t": ft, "file": str(fp), "representative": True})

        info = {
            "kind": "bilibili",
            "bvid": "BV1long00001",
            "page": 1,
            "part": "",
            "total_pages": 1,
            "title": "45分钟长教程测试",
            "author": "测试UP",
            "duration": 2700.0,
            "sub_src": "AI字幕",
            "lan": "zh",
            "url": "https://www.bilibili.com/video/BV1long00001",
            "desc": "长视频简介",
            "chapters": [
                {"from": 0.0, "title": "基础概念"},
                {"from": 700.0, "title": "核心源码拆解"},  # span 2000s > 900s -> auto sub-split
            ],
            "transcript": "".join(s[2] for s in segs),
            "segments": segs,
            "contact_sheets": [str(self.out_dir / "long_test" / "sheets" / "sheet_01.jpg")],
            "sheet_layout": {
                "orientation": "landscape",
                "cols": 2,
                "rows": 2,
                "pages": [{"name": "sheet_01.jpg", "start": 60.0, "end": 2200.0, "count": 4}],
            },
        }
        md_text = vd.render_md(info, frames, frame_times)
        self.assertIn("## 分段导航（长视频导读）", md_text)
        self.assertIn("核心源码拆解 (1/", md_text)
        self.assertIn("可 `--range` 下钻", md_text)
        self.assertGreater(len(info["sections"]), 3)

        # Verify every backfilled line_start..line_end slice points to the exact transcript lines in index.md
        md_lines = md_text.splitlines()
        for sec in info["sections"]:
            l0, l1 = sec.get("line_start"), sec.get("line_end")
            self.assertIsNotNone(l0)
            self.assertIsNotNone(l1)
            sliced = "\n".join(md_lines[l0 - 1:l1])
            self.assertRegex(sliced, r"^\[\d{2}:\d{2}\]")

        md_path = self.out_dir / "long_test" / "index.md"
        md_path.write_text(md_text, encoding="utf-8")
        self.assertEqual(bc.verify_archive(self.out_dir / "long_test", frames=[(f["t"], f["file"]) for f in frames], md_path=str(md_path)), [])

        # Short video must NOT emit long-video navigation table
        short_md = vd.render_md({
            "kind": "bilibili", "bvid": "BV1short", "page": 1, "title": "短片",
            "duration": 180.0, "sub_src": "CC字幕", "lan": "zh",
            "url": "https://www.bilibili.com/video/BV1short",
            "transcript": "短字幕内容。", "segments": [(1.0, 3.0, "短字幕内容。")],
        }, [], [])
        self.assertNotIn("## 分段导航（长视频导读）", short_md)

        # 24b. Streaming build_subtitle_strip_sheets early-terminates without full buffer allocation
        class FakeSubPopen:
            def __init__(self, *a, **kw):
                self._i = 0
                self.stdout = self
                self.terminated = False

            def read(self, n):
                if self._i >= 20 or n <= 0:
                    return b""
                ch_h = max(1, n // (640 * 3))
                arr = np.full((ch_h, 640, 3), (self._i * 15) % 250, dtype=np.uint8)
                self._i += 1
                return arr.tobytes()[:n]

            def close(self):
                pass

            def poll(self):
                return 0 if self.terminated else None

            def terminate(self):
                self.terminated = True

            def wait(self):
                return 0

        fake_pop = FakeSubPopen()
        with mock.patch("video_scene_frames.probe", return_value={"width": 640, "height": 360, "duration": 20.0}), \
             mock.patch("subprocess.Popen", return_value=fake_pop):
            st_sheets, st_meta = vsf.build_subtitle_strip_sheets(
                Path(self.tmp) / "dummy.mp4",
                20.0,
                self.out_dir / "stream_strips",
                segments=[(2.0, 4.0, "第一句字幕"), (5.0, 7.0, "第二句字幕")],
            )
        self.assertEqual(len(st_sheets), 1)
        self.assertEqual(st_meta["strips"], 2)
        self.assertLess(fake_pop._i, 12)

    def test_25_drill_range_remote_scan_reuse_and_resume(self):
        # 25a. Setup archived long video directory with existing sheet_01.jpg & 310s frame
        arch = self.out_dir / "BV1rng00001_长视频样本"
        (arch / "frames").mkdir(parents=True, exist_ok=True)
        (arch / "sheets").mkdir(parents=True, exist_ok=True)
        orig_sheet = arch / "sheets" / "sheet_01.jpg"
        Image.new("RGB", (320, 180), (10, 10, 10)).save(orig_sheet)
        orig_sheet_bytes = orig_sheet.read_bytes()

        existing_f = arch / "frames" / "f00310.00s.jpg"
        Image.new("RGB", (320, 180), (100, 140, 180)).save(existing_f)

        meta_obj = {
            "info": {
                "kind": "bilibili",
                "bvid": "BV1rng00001",
                "title": "长视频样本",
                "duration": 1800.0,
                "url": "https://www.bilibili.com/video/BV1rng00001",
                "segments": [
                    (290.0, 295.0, "区间外内容"),
                    (312.0, 318.0, "这里是5分12秒区间内的核心推导"),
                    (345.0, 350.0, "继续讲解公式"),
                ],
            },
            "frames": [{"t": 310.0, "file": str(existing_f), "representative": True}],
            "contact_sheets": [str(orig_sheet)],
        }
        orig_meta_txt = json.dumps(meta_obj, ensure_ascii=False, indent=2)
        (arch / "meta.json").write_text(orig_meta_txt, encoding="utf-8")

        scan_calls = []

        def fake_range_scan(src_u, fps=3.0, width=256, height=144, tiles=8, start_sec=None, end_sec=None, headers=None):
            scan_calls.append({"url": src_u, "start": start_sec, "end": end_sec, "headers": headers})
            ts = np.arange(float(start_sec), float(end_sec), 1.0, dtype=np.float32)
            sc = np.full(len(ts), 4.0, dtype=np.float32)
            sc[np.argmin(np.abs(ts - 310.5))] = 90.0
            sc[np.argmin(np.abs(ts - 342.0))] = 95.0
            return sc, ts, np.full(len(ts), 0.2, dtype=np.float32)

        def fake_range_grab(points, frames_dir, stream_url=None, backup_urls=None, headers="", src_path=None, gap=0.5, reuse_existing=True):
            out = []
            for idx, pt in enumerate(points):
                fp = Path(frames_dir) / f"f{pt:08.2f}s.jpg"
                Image.new("RGB", (320, 180), (40 + idx * 30, 80, 120)).save(fp)
                out.append((pt, str(fp)))
            return out

        fake_prep = {
            "bvid": "BV1rng00001", "page": 1, "part": "", "total_pages": 1, "cid": 11,
            "title": "长视频样本", "duration": 1800.0, "duration_api": 1800.0, "duration_stream": 1800.0,
            "width": 1920, "height": 1080, "fps": 0.0,
            "low_url": "https://low.example/360.m4s", "low_urls": ["https://low.example/360.m4s"], "low_q": "640x360",
            "high_url": "https://hi.example/1080.m4s", "high_urls": ["https://hi.example/1080.m4s"], "high_q": "1920x1080",
            "codec": "avc1", "same_stream": False, "prefer_single_high": False,
        }

        buf = io.StringIO()
        with mock.patch("bili_common.require_ffmpeg"), \
             mock.patch("video_scene_frames.bili_prepare", return_value=fake_prep), \
             mock.patch("video_scene_frames.bili_download_probe", side_effect=AssertionError("should NOT download full probe")), \
             mock.patch("video_scene_frames.scan_scores", side_effect=fake_range_scan), \
             mock.patch("video_scene_frames.grab_frames", side_effect=fake_range_grab) as m_grab, \
             mock.patch.object(sys, "argv", [
                 "video_scene_frames.py", str(arch), "--range", "05:00-06:00", "--json",
             ]), \
             contextlib.redirect_stdout(buf), \
             contextlib.redirect_stderr(io.StringIO()):
            rc = vsf.main()

        self.assertEqual(rc, 0)
        res = json.loads(buf.getvalue().strip())
        self.assertTrue(res["ok"])
        self.assertEqual(res["mode"], "range")
        self.assertEqual(res["range"], [300.0, 360.0])
        self.assertEqual(scan_calls[0]["start"], 300.0)
        self.assertEqual(scan_calls[0]["end"], 360.0)
        self.assertIn("Referer:", scan_calls[0]["headers"])
        self.assertGreaterEqual(res["reused_count"], 1)
        self.assertGreaterEqual(res["frame_count"], 4)
        self.assertEqual(m_grab.call_count, 1)
        self.assertTrue(res["contact_sheets"])
        self.assertIn("range_05m00s_06m00s_", Path(res["contact_sheets"][0]).name)
        self.assertTrue(Path(res["contact_sheets"][0]).is_file())
        self.assertIn("核心推导", res["transcript_excerpt"])
        self.assertNotIn("区间外内容", res["transcript_excerpt"])
        # Original meta.json & sheet_01.jpg must remain untouched
        self.assertEqual((arch / "meta.json").read_text(encoding="utf-8"), orig_meta_txt)
        self.assertEqual(orig_sheet.read_bytes(), orig_sheet_bytes)

        # 25b. grab_frames reuse_existing=True skips ffmpeg for pre-existing frame files
        resume_dir = Path(self.tmp) / "resume_frames"
        resume_dir.mkdir(parents=True, exist_ok=True)
        pre_f = resume_dir / "f00010.00s.jpg"
        Image.new("RGB", (160, 90), (200, 100, 50)).save(pre_f)
        pre_bytes = pre_f.read_bytes()

        with mock.patch("video_scene_frames.run", side_effect=AssertionError("should skip ffmpeg for existing frame")):
            resumed = vsf.grab_frames([10.0], resume_dir, stream_url="https://hi.example/1.m4s", reuse_existing=True)
        self.assertEqual(len(resumed), 1)
        self.assertEqual(pre_f.read_bytes(), pre_bytes)

    def test_26_mid_length_montage_plus_lecture_round_robin(self):
        # 26a. 10-min mixed video: 0-120s energetic montage + 120-600s calm lecture with paired same-bucket slide flips
        times = np.arange(0.5, 600.0, 1.0, dtype=np.float32)
        scores = np.full(len(times), 3.0, dtype=np.float32)
        for idx, t in enumerate(times):
            if t < 120.0:
                scores[idx] = 200.0 if (idx % 8 == 0) else 50.0

        # Pairs sit inside the same 30s guard bucket (>=10s from adjacent bucket starts) so guard keeps at most 1 of each pair
        lecture_targets = [186.0, 198.0, 336.0, 348.0, 486.0, 498.0]
        for lt in lecture_targets:
            scores[np.argmin(np.abs(times - lt))] = 42.0

        pts_local = vsf.pick_points(
            scores, times, pct=90.0, max_frames=40, min_gap=8.0, duration=600.0, snap_stable=False
        )
        pts_global = vsf.pick_points(
            scores, times, pct=90.0, max_frames=40, min_gap=8.0, duration=600.0, snap_stable=False, local_window_sec=0
        )

        hits_local = sum(1 for lt in lecture_targets if any(abs(p - lt) <= 2.0 for p in pts_local))
        hits_global = sum(1 for lt in lecture_targets if any(abs(p - lt) <= 2.0 for p in pts_global))
        montage_cnt_local = sum(1 for p in pts_local if p < 120.0)
        self.assertGreaterEqual(hits_local, 5, f"expected >=5 lecture hits, got {hits_local}: {pts_local}")
        self.assertGreater(hits_local, hits_global, f"local={hits_local} should beat global={hits_global}")
        self.assertLess(montage_cnt_local / max(1, len(pts_local)), 0.45)

        # 26b. Pure static/black window [150, 300) must not steal peak budget via tiny compression noise
        scores_static = np.full(len(times), 6.0, dtype=np.float32)
        for idx, t in enumerate(times):
            if 150.0 <= t < 300.0:
                scores_static[idx] = 0.2 + 0.6 * ((idx % 5) / 4.0)
            elif idx % 20 == 0:
                scores_static[idx] = 55.0

        pts_static = vsf.pick_points(
            scores_static, times, pct=90.0, max_frames=40, min_gap=8.0, duration=600.0, snap_stable=False
        )
        pts_guard_only = vsf.pick_points(
            scores_static, times, pct=90.0, max_frames=20, cover_ratio=1.0, min_gap=8.0, duration=600.0, snap_stable=False
        )
        static_cnt = sum(1 for p in pts_static if 150.0 <= p < 300.0)
        static_guard_cnt = sum(1 for p in pts_guard_only if 150.0 <= p < 300.0)
        self.assertEqual(static_cnt, static_guard_cnt, f"static window stole peaks: total={static_cnt}, guard={static_guard_cnt}")


class TestV130Features(VideoDigestTestBase):
    def test_27_ytdlp_dual_stream_chapters_and_range_drill(self):
        # 27a. ytdlp_meta extracts chapters, formats & http_headers
        raw_yt = {
            "id": "ytDual1",
            "title": "System Architecture Deep Dive",
            "uploader": "TechChannel",
            "duration": 900.0,
            "description": "Talk overview",
            "webpage_url": "https://www.youtube.com/watch?v=ytDual1",
            "extractor_key": "Youtube",
            "http_headers": {"User-Agent": "MockUA/1.0", "Referer": "https://www.youtube.com/"},
            "chapters": [
                {"start_time": 120.0, "end_time": 420.0, "title": "Core Pipeline"},
                {"start_time": 0.0, "end_time": 120.0, "title": "Intro"},
            ],
            "formats": [
                {"format_id": "251", "url": "https://cdn.example/audio.webm", "protocol": "https", "vcodec": "none", "acodec": "opus"},
                {"format_id": "hls1", "url": "https://cdn.example/master.m3u8", "protocol": "m3u8_native", "vcodec": "avc1", "height": 1080},
                {"format_id": "18", "url": "https://cdn.example/360.mp4", "protocol": "https", "ext": "mp4", "vcodec": "avc1", "width": 640, "height": 360, "tbr": 400.0, "filesize": 45_000_000},
                {"format_id": "137", "url": "https://cdn.example/1080.mp4", "protocol": "https", "ext": "mp4", "vcodec": "avc1", "width": 1920, "height": 1080, "tbr": 3200.0, "filesize": 360_000_000},
            ],
        }
        fake_cp = subprocess.CompletedProcess([], 0, stdout=json.dumps(raw_yt), stderr="")
        with mock.patch("video_scene_frames.run", return_value=fake_cp):
            meta = vsf.ytdlp_meta("https://www.youtube.com/watch?v=ytDual1")
        self.assertEqual([c["title"] for c in meta["chapters"]], ["Intro", "Core Pipeline"])
        self.assertEqual(meta["chapters"][1]["from"], 120.0)
        self.assertEqual(meta["extractor_key"], "Youtube")

        # 27b. ytdlp_pick_streams picks direct HTTP low/high streams, single-high for tiny clip, None for HLS-only
        streams = vsf.ytdlp_pick_streams(meta)
        self.assertIsNotNone(streams)
        self.assertEqual(streams["low_url"], "https://cdn.example/360.mp4")
        self.assertEqual(streams["high_url"], "https://cdn.example/1080.mp4")
        self.assertEqual(streams["low_q"], "640x360")
        self.assertEqual(streams["high_q"], "1920x1080")
        self.assertFalse(streams["prefer_single_high"])
        self.assertIn("User-Agent: MockUA/1.0", streams["high_headers"])

        tiny_meta = dict(meta, duration=10.0, formats=[
            {"format_id": "18", "url": "https://cdn.example/360.mp4", "protocol": "https", "ext": "mp4", "vcodec": "avc1", "width": 640, "height": 360, "filesize": 800_000},
            {"format_id": "137", "url": "https://cdn.example/1080.mp4", "protocol": "https", "ext": "mp4", "vcodec": "avc1", "width": 1920, "height": 1080, "filesize": 4_500_000},
        ])
        self.assertTrue(vsf.ytdlp_pick_streams(tiny_meta)["prefer_single_high"])

        hls_only = dict(meta, formats=[
            {"format_id": "hls1", "url": "https://cdn.example/master.m3u8", "protocol": "m3u8_native", "vcodec": "avc1", "height": 1080},
        ])
        self.assertIsNone(vsf.ytdlp_pick_streams(hls_only))

        # 27c. vsf.process uses ytdlp_download_probe + remote high_url grab_frames without fetch_url
        probe_mp4 = Path(self.tmp) / "yt_probe.mp4"
        probe_mp4.write_bytes(b"\x00" * 20480)
        dl_probe_urls = []
        grab_reqs = []

        def fake_yt_dl_probe(u, dst, headers="", **kw):
            dl_probe_urls.append(u)
            return probe_mp4

        def fake_scores(path, fps=3.0, start_sec=None, end_sec=None, headers=None):
            if start_sec is not None:
                ts = np.arange(float(start_sec), float(end_sec), 2.0, dtype=np.float32)
            else:
                ts = np.arange(1.0, 900.0, 10.0, dtype=np.float32)
            sc = np.full(len(ts), 4.0, dtype=np.float32)
            if len(sc) > 3:
                sc[2] = 60.0
            return sc, ts, np.full(len(ts), 0.2, dtype=np.float32)

        def fake_grab(points, frames_dir, stream_url=None, backup_urls=None, headers="", src_path=None, gap=0.5, **kw):
            grab_reqs.append({"stream_url": stream_url, "headers": headers, "src_path": src_path})
            Path(frames_dir).mkdir(parents=True, exist_ok=True)
            out = []
            for t in points[:4]:
                fp = Path(frames_dir) / f"f{t:08.2f}s.jpg"
                Image.new("RGB", (160, 90), (20, 60, 100)).save(fp)
                out.append((t, str(fp)))
            return out

        with mock.patch("bili_common.require_ffmpeg"), \
             mock.patch("video_scene_frames.fetch_url", side_effect=AssertionError("should NOT call fetch_url when direct streams exist")), \
             mock.patch("video_scene_frames.ytdlp_download_probe", side_effect=fake_yt_dl_probe), \
             mock.patch("video_scene_frames.probe", return_value={"width": 640, "height": 360, "fps": 30.0, "duration": 900.0}), \
             mock.patch("video_scene_frames.scan_scores", side_effect=fake_scores), \
             mock.patch("video_scene_frames.grab_frames", side_effect=fake_grab):
            proc_res = vsf.process(
                "https://www.youtube.com/watch?v=ytDual1",
                self.out_dir,
                url_meta=meta,
                subtitle_strip="off",
            )
            self.assertEqual(dl_probe_urls[-1], "https://cdn.example/360.mp4")
            self.assertEqual(grab_reqs[-1]["stream_url"], "https://cdn.example/1080.mp4")
            self.assertIn("User-Agent: MockUA/1.0", grab_reqs[-1]["headers"])
            self.assertIsNotNone(proc_res["url_stream"])

            # 27d. vsf.drill_range uses remote direct streams for non-Bilibili URL
            with mock.patch("video_scene_frames.ytdlp_meta", return_value=meta):
                rng_res = vsf.drill_range(
                    "https://www.youtube.com/watch?v=ytDual1",
                    self.out_dir,
                    "01:00-02:00",
                )
            self.assertTrue(rng_res["ok"])
            self.assertEqual(rng_res["range"], [60.0, 120.0])
            self.assertEqual(grab_reqs[-1]["stream_url"], "https://cdn.example/1080.mp4")

            # 27e. video_digest.py passes url_meta & chapters without eager high-stream download
            buf_vd = io.StringIO()
            with mock.patch("video_scene_frames.ytdlp_meta", return_value=meta), \
                 mock.patch("video_digest.fetch_ytdlp_subtitles", return_value=("Intro talk", "平台字幕", "en", [(1.0, 4.0, "Intro talk")])), \
                 mock.patch.object(sys, "argv", [
                     "video_digest.py", "https://www.youtube.com/watch?v=ytDual1",
                     "-o", str(self.out_dir), "--force", "--json",
                 ]), \
                 contextlib.redirect_stdout(buf_vd), \
                 contextlib.redirect_stderr(io.StringIO()):
                rc_vd = vd.main()
        self.assertEqual(rc_vd, 0)
        vd_res = json.loads(buf_vd.getvalue().strip())
        self.assertEqual(vd_res["chapters_count"], 2)
        md_txt = Path(vd_res["index_md"]).read_text(encoding="utf-8")
        self.assertIn("## 视频章节", md_txt)
        self.assertIn("Core Pipeline", md_txt)

    def test_28_bili_multipart_toc_and_list_pages(self):
        # 28a. extract_pages_list hides single-page by default, returns full list with include_single=True or multipage
        single_view = {"title": "单P视频", "cid": 100, "duration": 90, "pages": [{"page": 1, "cid": 100, "part": "单P", "duration": 90}]}
        self.assertEqual(bc.extract_pages_list(single_view), [])
        self.assertEqual(len(bc.extract_pages_list(single_view, include_single=True)), 1)

        mp_pages = [{"page": i, "cid": 1000 + i, "part": f"第{i}讲 专题模块", "duration": 180 + i * 5} for i in range(1, 36)]
        mp_view = {"bvid": "BV1mp1234567", "title": "系列课程", "owner": {"name": "讲师"}, "duration": 8000, "pages": mp_pages}
        extracted = bc.extract_pages_list(mp_view)
        self.assertEqual(len(extracted), 35)
        self.assertEqual(extracted[1]["part"], "第2讲 专题模块")

        # 28b. render_md renders multipage TOC (with truncation for >30 pages) while keeping long-video Lx-Ly line numbers exact
        segs = [(t, t + 6.0, f"这是第{int(t)}秒的长视频讲解内容。") for t in range(10, 1500, 30)]
        info_long_mp = {
            "kind": "bilibili",
            "bvid": "BV1mp1234567",
            "page": 25,
            "part": "第25讲 专题模块",
            "total_pages": 35,
            "pages": extracted,
            "title": "系列课程",
            "author": "讲师",
            "duration": 1500.0,
            "sub_src": "CC字幕",
            "lan": "zh",
            "url": "https://www.bilibili.com/video/BV1mp1234567?p=25",
            "desc": "系列课程简介",
            "chapters": [],
            "transcript": "".join(s[2] for s in segs),
            "segments": segs,
        }
        md_mp = vd.render_md(info_long_mp, [], [])
        self.assertIn("## 分 P 目录（共 35 集，当前 P25）", md_mp)
        self.assertIn("**P25（当前）**", md_mp)
        self.assertIn("中间省略", md_mp)
        self.assertIn("## 分段导航（长视频导读）", md_mp)
        md_lines = md_mp.splitlines()
        for sec in info_long_mp["sections"]:
            l0, l1 = sec["line_start"], sec["line_end"]
            self.assertRegex("\n".join(md_lines[l0 - 1:l1]), r"^\[\d{2}:\d{2}\]")

        # 28c. --list-pages --json works offline without ffmpeg
        os.environ.pop("BILIBILI_COOKIE", None)
        os.environ["BILIBILI_CRED_PATH"] = str(Path(self.tmp) / "missing_cred.json")
        buf = io.StringIO()
        with mock.patch("bili_common.shutil.which", return_value=None), \
             mock.patch("bili_common.ensure_anon_cookie", return_value="buvid3=anon"), \
             mock.patch("bili_common.get_view_or_raise", return_value=mp_view), \
             mock.patch.object(sys, "argv", [
                 "video_digest.py", "https://www.bilibili.com/video/BV1mp1234567", "--list-pages", "--json",
             ]), \
             contextlib.redirect_stdout(buf), \
             contextlib.redirect_stderr(io.StringIO()):
            rc = vd.main()
        self.assertEqual(rc, 0)
        lp_res = json.loads(buf.getvalue().strip())
        self.assertTrue(lp_res["ok"])
        self.assertEqual(lp_res["mode"], "list_pages")
        self.assertEqual(lp_res["total_pages"], 35)
        self.assertEqual(len(lp_res["pages"]), 35)

    def test_29_doctor_check_and_secret_safety(self):
        # 29a. --doctor --json passes when ffmpeg & required deps exist and leaks zero secrets even with env cookie set
        os.environ["BILIBILI_COOKIE"] = "SESSDATA=SECRET_SESS_XYZ; bili_jct=SECRET_JCT_123"
        buf_out, buf_err = io.StringIO(), io.StringIO()
        with mock.patch("shutil.which", side_effect=lambda b: f"/usr/bin/{b}"), \
             mock.patch.object(sys, "argv", ["video_digest.py", "--doctor", "--json"]), \
             contextlib.redirect_stdout(buf_out), \
             contextlib.redirect_stderr(buf_err):
            rc = vd.main()
        self.assertEqual(rc, 0)
        raw_out = buf_out.getvalue()
        raw_err = buf_err.getvalue()
        self.assertNotIn("SECRET_SESS_XYZ", raw_out + raw_err)
        self.assertNotIn("SECRET_JCT_123", raw_out + raw_err)
        doc = json.loads(raw_out.strip())
        self.assertTrue(doc["ok"])
        self.assertEqual(doc["mode"], "doctor")
        self.assertTrue(doc["ready"])
        self.assertEqual(doc["bilibili_credential"]["source"], "env")
        self.assertTrue(doc["bilibili_credential"]["configured"])

        # 29b. Missing ffmpeg sets ready=False & includes install hint
        os.environ.pop("BILIBILI_COOKIE", None)
        os.environ["BILIBILI_CRED_PATH"] = str(Path(self.tmp) / "no_cred.json")
        buf_miss = io.StringIO()
        with mock.patch("shutil.which", return_value=None), \
             mock.patch.object(sys, "argv", ["video_digest.py", "--doctor", "--json"]), \
             contextlib.redirect_stdout(buf_miss), \
             contextlib.redirect_stderr(io.StringIO()):
            rc_miss = vd.main()
        self.assertEqual(rc_miss, 0)
        doc_miss = json.loads(buf_miss.getvalue().strip())
        self.assertFalse(doc_miss["ready"])
        self.assertFalse(doc_miss["ffmpeg"]["ok"])
        self.assertTrue(doc_miss["ffmpeg"]["install_hint"])
        self.assertEqual(doc_miss["bilibili_credential"]["source"], "none")

        # 29c. Missing source without --doctor fails cleanly with exit 1
        buf_nosrc = io.StringIO()
        with mock.patch.object(sys, "argv", ["video_digest.py", "--json"]), \
             contextlib.redirect_stdout(buf_nosrc), \
             contextlib.redirect_stderr(io.StringIO()):
            rc_nosrc = vd.main()
        self.assertEqual(rc_nosrc, 1)
        self.assertFalse(json.loads(buf_nosrc.getvalue().strip())["ok"])


if __name__ == "__main__":
    unittest.main()
