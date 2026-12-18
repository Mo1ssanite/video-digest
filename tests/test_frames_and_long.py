# -*- coding: utf-8 -*-
import sys
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from _test_base import (  # noqa: E402
    Image,
    Path,
    SCRIPTS_DIR,
    VideoDigestTestBase,
    bc,
    bl,
    contextlib,
    dc,
    email,
    gzip,
    io,
    json,
    mock,
    ms,
    np,
    os,
    shutil,
    subprocess,
    sys,
    tempfile,
    unittest,
    vd,
    vsf,
)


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
             mock.patch("bili_common.fetch_danmaku", return_value=[]), \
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

    def test_37_at_batch_auto_sheet_and_find_chapter_fallback(self):
        from PIL import Image
        src_mp4 = Path(self.tmp) / "at_demo.mp4"
        src_mp4.write_bytes(b"mock")

        def fake_grab(pts, outdir, **kw):
            outdir = Path(outdir)
            outdir.mkdir(parents=True, exist_ok=True)
            out = []
            for t in pts:
                fp = outdir / f"f{t:08.2f}s.jpg"
                Image.new("RGB", (320, 180), (40, 80, 120)).save(fp)
                out.append((t, str(fp)))
            return out

        with mock.patch("bili_common.require_ffmpeg"), \
             mock.patch("video_scene_frames.probe", return_value={"width": 320, "height": 180, "fps": 25.0, "duration": 60.0, "has_video": True, "media_kind": "video"}), \
             mock.patch("video_scene_frames.grab_frames", side_effect=fake_grab):
            r3 = vsf.grab_at(str(src_mp4), self.out_dir, [1.0, 5.0, 10.0], make_sheet="auto")
            self.assertEqual(r3["contact_sheets"], [])
            r4 = vsf.grab_at(str(src_mp4), self.out_dir, [1.0, 5.0, 10.0, 15.0], make_sheet="auto")
            self.assertEqual(len(r4["contact_sheets"]), 1)
            self.assertIn("at_", Path(r4["contact_sheets"][0]).name)
            r_off = vsf.grab_at(str(src_mp4), self.out_dir, [1.0, 5.0, 10.0, 15.0], make_sheet="off")
            self.assertEqual(r_off["contact_sheets"], [])

        # --find falls back to chapters & comment_timeline when archive has no subtitle segments
        arch = self.out_dir / "ch_arch"
        (arch / "frames").mkdir(parents=True, exist_ok=True)
        hit_jpg = arch / "frames" / "f00040.00s.jpg"
        Image.new("RGB", (320, 180), (80, 120, 60)).save(hit_jpg)
        (arch / "meta.json").write_text(
            json.dumps({
                "source": str(src_mp4),
                "info": {
                    "duration": 120.0,
                    "segments": [],
                    "chapters": [{"from": 40.0, "to": 80.0, "title": "性能对比测试"}],
                    "comment_timeline": [{"from": 80.0, "to": 120.0, "title": "课代表总结"}],
                },
                "frames": [{"t": 40.0, "file": str(hit_jpg), "representative": True}],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        fres = vsf.find_and_grab(str(arch), self.out_dir, "性能对比")
        self.assertEqual(len(fres["matches"]), 1)
        self.assertEqual(fres["matches"][0]["source"], "chapter")
        self.assertEqual(fres["reused_count"], 1)

    def test_38_focus_time_and_danmaku_cues_in_pipeline(self):
        # Verify render_md outputs focus_time, comment_timeline, danmaku_peaks and exact Lx-Ly line numbers
        segs = [(i * 20.0, i * 20.0 + 18.0, f"第{i}段测试字幕内容" * 18) for i in range(65)]
        transcript = "".join(s[2] for s in segs)
        info = {
            "kind": "bilibili",
            "bvid": "BV1ft1234567",
            "page": 1,
            "part": "",
            "total_pages": 1,
            "url": "https://www.bilibili.com/video/BV1ft1234567",
            "title": "焦点与弹幕测试",
            "author": "UP测试",
            "duration": 1300.0,
            "focus_time": 125.0,
            "collection": {"title": "系列合集", "total": 5, "episodes": []},
            "desc": "简介",
            "chapters": [],
            "comment_timeline": [
                {"from": 0.0, "to": 400.0, "title": "开场", "author": "课代表", "likes": 88},
                {"from": 400.0, "to": 900.0, "title": "主体", "author": "课代表", "likes": 88},
                {"from": 900.0, "to": 1300.0, "title": "结语", "author": "课代表", "likes": 88},
            ],
            "danmaku_peaks": [
                {"t": 620.0, "start": 615.0, "end": 630.0, "count": 42, "ratio": 3.5, "samples": ["前方高能", "太强了"]}
            ],
            "comments": [],
            "sub_src": "AI字幕",
            "lan": "ai-zh",
            "transcript": transcript,
            "segments": segs,
            "contact_sheets": [],
            "sheet_layout": {},
        }
        md = vd.render_md(info, [], [])
        self.assertIn("链接焦点时间", md)
        self.assertIn("系列合集", md)
        self.assertIn("评论区时间轴", md)
        self.assertIn("弹幕高能时段", md)
        self.assertIn("前方高能", md)

        md_lines = md.splitlines()
        self.assertTrue(len(info["sections"]) >= 2)
        for sec in info["sections"]:
            l0, l1 = sec["line_start"], sec["line_end"]
            self.assertIsNotNone(l0)
            self.assertGreaterEqual(l1, l0)
            self.assertTrue(md_lines[l0 - 1].startswith("["), f"L{l0} expected timestamp line, got: {md_lines[l0 - 1]!r}")

    def test_42_at_crop_smart_sheet_and_find_chapter_offset(self):
        from PIL import Image
        src_mp4 = Path(self.tmp) / "crop_at.mp4"
        src_mp4.write_bytes(b"mock")

        def fake_grab(pts, outdir, **kw):
            outdir = Path(outdir)
            outdir.mkdir(parents=True, exist_ok=True)
            out = []
            for t in pts:
                fp = outdir / f"f{t:08.2f}s.jpg"
                Image.new("RGB", (640, 360), (40, 80, 120)).save(fp)
                out.append((t, str(fp)))
            return out

        with mock.patch("bili_common.require_ffmpeg"), \
             mock.patch("video_scene_frames.probe", return_value={"width": 640, "height": 360, "fps": 25.0, "duration": 60.0, "has_video": True, "media_kind": "video"}), \
             mock.patch("video_scene_frames.grab_frames", side_effect=fake_grab):
            r_bottom = vsf.grab_at(str(src_mp4), self.out_dir, [1.0, 5.0, 10.0, 15.0], crop_spec="bottom", make_sheet="auto")
            self.assertEqual(r_bottom["sheet_layout"].get("mode"), "crop_strips")
            self.assertIn("_crop_", Path(r_bottom["contact_sheets"][0]).name)

            r_center = vsf.grab_at(str(src_mp4), self.out_dir, [1.0, 5.0, 10.0, 15.0], crop_spec="center", make_sheet="auto")
            self.assertEqual(r_center["sheet_layout"].get("mode"), "crop_grid")
            self.assertIn("_crop_", Path(r_center["contact_sheets"][0]).name)

        # --find chapter fallback offsets +1.5s when span >= 6s and no pad given
        arch = self.out_dir / "ch_off_arch"
        (arch / "frames").mkdir(parents=True, exist_ok=True)
        (arch / "meta.json").write_text(
            json.dumps({
                "source": str(src_mp4),
                "info": {
                    "duration": 120.0,
                    "segments": [],
                    "chapters": [{"from": 40.0, "to": 80.0, "title": "基准测试环节"}],
                },
                "frames": [],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        captured_pts = []
        def fake_grab_at(s, outroot, pts, **kw):
            captured_pts.extend(pts)
            fp = arch / "frames" / f"f{pts[0]:08.2f}s.jpg"
            Image.new("RGB", (320, 180), (10, 20, 30)).save(fp)
            return {"frames": [{"t": pts[0], "file": str(fp)}]}

        with mock.patch("video_scene_frames.grab_at", side_effect=fake_grab_at):
            fres = vsf.find_and_grab(str(arch), self.out_dir, "基准测试")
        self.assertEqual(captured_pts, [41.5])
        self.assertEqual(fres["matches"][0]["t"], 41.5)
        self.assertEqual(fres["matches"][0]["segment_start"], 40.0)

    def test_48_portrait_scan_and_local_block_dedupe_guard(self):
        from PIL import Image
        import numpy as np

        # 48a. Portrait video invokes scan_scores with width=144, height=256
        p_mp4 = Path(self.tmp) / "portrait_scan.mp4"
        p_mp4.write_bytes(b"mock")
        scan_dims = []
        def fake_scan(path, fps=3.0, width=256, height=144, **kw):
            scan_dims.append((width, height))
            t = np.linspace(0.5, 10.0, 20, dtype=np.float32)
            s = np.full(20, 5.0, dtype=np.float32)
            a = np.full(20, 0.3, dtype=np.float32)
            return s, t, a

        with mock.patch("bili_common.require_ffmpeg"), \
             mock.patch("video_scene_frames.probe", return_value={"width": 1080, "height": 1920, "fps": 30.0, "duration": 10.0, "has_video": True, "media_kind": "video"}), \
             mock.patch("video_scene_frames.scan_scores", side_effect=fake_scan):
            vsf.process(str(p_mp4), self.out_dir, dry=True)
        self.assertEqual(scan_dims, [(144, 256)])

        # 48b. Local 4x4 block edit inside mostly static slide must NOT be deduped, while uniform tiny jitter IS deduped
        ddir = Path(self.tmp) / "dedupe_local"
        ddir.mkdir(parents=True, exist_ok=True)
        f1 = ddir / "f1.png"
        f2 = ddir / "f2.png"
        f3 = ddir / "f3.png"
        base = np.full((64, 64, 3), 20, dtype=np.uint8)
        Image.fromarray(base).save(f1)
        jitter = np.full((64, 64, 3), 21, dtype=np.uint8)
        Image.fromarray(jitter).save(f2)
        popup = base.copy()
        popup[0:16, 0:16] = 180  # 1/16 area bright popup: global diff ~10, wait keep <1.5 global -> use delta=20 on 1/16 -> 1.25 global!
        popup = base.copy()
        popup[0:16, 0:16] = 40  # global diff = 20 / 16 = 1.25 < 1.5, local 4x4 block diff = 20.0 >= 12.0
        Image.fromarray(popup).save(f3)

        kept, skipped = vsf.dedupe_frames([(1.0, str(f1)), (2.0, str(f2)), (3.0, str(f3))], keep_at_least=1)
        kept_files = [fp for _, fp in kept]
        skipped_files = [fp for _, fp in skipped]
        self.assertIn(str(f1), kept_files)
        self.assertIn(str(f2), skipped_files)
        self.assertIn(str(f3), kept_files)

    def test_49_long_video_compact_sections_in_json(self):
        secs = [
            {"start": 0.0, "end": 600.0, "label": "开场与背景", "line_start": 25, "line_end": 120, "frame_count": 12, "sheets": ["sheet_01.jpg"]},
            {"start": 600.0, "end": 1300.0, "label": "核心实现", "line_start": 122, "line_end": 260, "frame_count": 15, "sheets": ["sheet_02.jpg"]},
        ]
        compact = vd._compact_sections(secs)
        self.assertEqual(len(compact), 2)
        self.assertEqual(compact[0]["lines"], "L25-L120")
        self.assertEqual(compact[1]["sheets"], ["sheet_02.jpg"])
        self.assertEqual(vd._compact_sections([]), [])

    def test_51_chapter_anchor_settle_and_dedupe_protection(self):
        from PIL import Image
        import numpy as np

        # 51a. Non-pinned chapter anchors shift past intro/transition blur within +2.5s; ?t= stays pinned exact
        times = np.arange(0.0, 120.0, 0.5, dtype=np.float32)
        scores = np.full(len(times), 1.0, dtype=np.float32)
        # Intro black screen fades in at t=1.0s (peak=35) and settles at t=1.5s
        scores[times == 1.0] = 35.0
        # Pinned focus at t=30.0s has high score=30.0 -> must NOT be shifted away from 30.0
        scores[times == 30.0] = 30.0
        # Chapter 2 boundary at t=60.0s spans transition blur (60.0 & 60.5), settles at t=61.0s
        scores[times == 60.0] = 32.0
        scores[times == 60.5] = 28.0

        pts = vsf.pick_points(
            scores, times, max_frames=20, min_gap=4.0, duration=120.0,
            sample_fps=2.0, snap_stable=True, must_include=[0.0, 30.0, 60.0], pinned_times=[30.0],
        )
        self.assertIn(30.0, pts)
        self.assertNotIn(0.0, pts)
        self.assertTrue(any(1.0 <= p <= 2.5 for p in pts))
        self.assertNotIn(60.0, pts)
        self.assertIn(61.0, pts)

        # 51b. dedupe_frames with protected_times preserves ?t= & chapter anchors even on identical frames & max_keep
        p_dir = Path(self.tmp) / "prot_dedupe"
        p_dir.mkdir(parents=True, exist_ok=True)
        ident_frames = []
        for t_val in (0.0, 10.0, 20.0, 30.0, 40.0, 61.0):
            fp = p_dir / f"f{t_val:06.2f}.png"
            Image.new("RGB", (64, 64), (50, 70, 90)).save(fp)
            ident_frames.append((t_val, str(fp)))

        kept, skipped = vsf.dedupe_frames(
            ident_frames, threshold=1.5, keep_at_least=1, max_keep=3, protected_times=[30.0, 61.0]
        )
        kept_ts = [round(t, 1) for t, _ in kept]
        self.assertEqual(len(kept_ts), 3)
        self.assertIn(30.0, kept_ts)
        self.assertIn(61.0, kept_ts)

    def test_52_find_punctuation_spread_context_and_crop_strip(self):
        from PIL import Image
        arch = self.out_dir / "BV1f5212345_检索升级"
        (arch / "frames").mkdir(parents=True, exist_ok=True)
        segs = []
        frames_meta = []
        variants = [
            "CUDA-12.4 版本配置", "注意 CUDA 12.4 驱动", "推荐「CUDA 12.4」环境",
            "关于 cuda_12.4 补丁", "测试 CUDA:12.4 算子", "切换 CUDA/12.4 容器",
            "部署 CUDA-12.4 镜像", "检查 CUDA,12.4 日志", "确认 CUDA·12.4 精度", "汇总 CUDA 12.4 参数",
        ]
        t_cur = 10.0
        for idx, txt in enumerate(variants):
            segs.append([t_cur - 4.0, t_cur - 1.0, f"前置上下文_{idx}"])
            segs.append([t_cur, t_cur + 3.0, txt])
            segs.append([t_cur + 3.5, t_cur + 6.0, f"后置上下文_{idx}"])
            fp = arch / "frames" / f"f{t_cur + 1.5:08.2f}s.jpg"
            Image.new("RGB", (640, 360), (20 + idx * 10, 60, 100)).save(fp)
            frames_meta.append({"t": round(t_cur + 1.5, 2), "file": str(fp), "representative": True})
            t_cur += 25.0

        (arch / "meta.json").write_text(
            json.dumps({
                "source": "https://www.bilibili.com/video/BV1f5212345",
                "info": {"duration": 300.0, "segments": segs, "url": "https://www.bilibili.com/video/BV1f5212345"},
                "frames": frames_meta,
            }, ensure_ascii=False),
            encoding="utf-8",
        )

        # Default max_per_term=3 -> spread sampling across 10 punctuation-insensitive hits + bottom strip sheet
        res3 = vsf.find_and_grab(str(arch), self.out_dir, "CUDA12.4", crop_spec="bottom")
        self.assertTrue(res3["ok"])
        self.assertEqual(res3["reused_count"], 3)
        self.assertEqual(res3["grabbed_count"], 0)
        ts_meta = res3["term_summary"]["CUDA12.4"]
        self.assertEqual(ts_meta["total_hits"], 10)
        self.assertEqual(ts_meta["selected_hits"], 3)
        self.assertTrue(ts_meta["truncated"])
        self.assertEqual(len(ts_meta["all_hit_times"]), 10)
        self.assertEqual(len(res3["matches"]), 3)
        self.assertEqual(res3["matches"][0]["context_before"], "前置上下文_0")
        self.assertEqual(res3["matches"][0]["context_after"], "后置上下文_0")
        self.assertIn("前置上下文_9", res3["matches"][-1]["context_before"])
        self.assertEqual(res3["sheet_layout"].get("mode"), "crop_strips")
        self.assertTrue(Path(res3["contact_sheets"][0]).is_file())

        # CLI --max-hits 5 widens sampling cleanly
        buf5 = io.StringIO()
        with mock.patch.object(sys, "argv", [
            "video_scene_frames.py", str(arch), "--find", "CUDA12.4", "--max-hits", "5", "--json",
        ]), contextlib.redirect_stdout(buf5), contextlib.redirect_stderr(io.StringIO()):
            rc = vsf.main()
        self.assertEqual(rc, 0)
        res5 = json.loads(buf5.getvalue().strip())
        self.assertEqual(res5["term_summary"]["CUDA12.4"]["selected_hits"], 5)
        self.assertEqual(len(res5["matches"]), 5)


if __name__ == "__main__":
    unittest.main()
