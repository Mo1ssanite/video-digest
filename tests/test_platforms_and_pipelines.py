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
             mock.patch("bili_common.fetch_danmaku", return_value=[]), \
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

def _make_mock_mp4_header(width: int, height: int, rotate_90: bool = False, codec: bytes = b"avc1") -> bytes:
    """Build a minimal binary blob containing valid tkhd + stsd MP4 boxes for unit testing."""
    import struct

    tkhd = bytearray(92)
    tkhd[0:4] = struct.pack(">I", 92)
    tkhd[4:8] = b"tkhd"
    tkhd[8] = 0
    off = 8 + 4 + 20 + 16
    if rotate_90:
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
        joined_hints = "\n".join(doc_miss.get("hints") or [])
        self.assertIn("bili_login.py --start --json", joined_hints)
        self.assertIn("首次使用", joined_hints)

        # 29c. Missing source without --doctor fails cleanly with exit 1
        buf_nosrc = io.StringIO()
        with mock.patch.object(sys, "argv", ["video_digest.py", "--json"]), \
             contextlib.redirect_stdout(buf_nosrc), \
             contextlib.redirect_stderr(io.StringIO()):
            rc_nosrc = vd.main()
        self.assertEqual(rc_nosrc, 1)
        self.assertFalse(json.loads(buf_nosrc.getvalue().strip())["ok"])
    def test_31_media_source_unified_abstraction(self):
        # 31a. Local video resolves cleanly without remote URLs
        loc_mp4 = Path(self.tmp) / "sample_loc.mp4"
        loc_mp4.write_bytes(b"MP4")
        with mock.patch("bili_common.require_ffmpeg"),              mock.patch("video_scene_frames.probe", return_value={"width": 1280, "height": 720, "fps": 30.0, "duration": 25.0}):
            rm_loc = ms.resolve_media(str(loc_mp4), vsf)
        self.assertEqual(rm_loc.kind, "local")
        self.assertEqual(rm_loc.local_path, loc_mp4)
        self.assertEqual(rm_loc.duration, 25.0)

        # 31b. External URL with direct HTTP streams populates ResolvedMedia low/high URLs & url_stream summary
        meta_yt = {
            "id": "ytU1",
            "title": "Unified Route Test",
            "duration": 600.0,
            "http_headers": {"User-Agent": "UA/1"},
            "formats": [
                {"format_id": "18", "url": "https://cdn.example/low.mp4", "protocol": "https", "ext": "mp4", "vcodec": "avc1", "width": 640, "height": 360, "filesize": 30_000_000},
                {"format_id": "137", "url": "https://cdn.example/high.mp4", "protocol": "https", "ext": "mp4", "vcodec": "avc1", "width": 1920, "height": 1080, "filesize": 240_000_000},
            ],
        }
        with mock.patch("bili_common.require_ffmpeg"):
            rm_url = ms.resolve_media("https://www.youtube.com/watch?v=ytU1", vsf, url_meta=meta_yt)
        self.assertEqual(rm_url.kind, "url")
        self.assertEqual(rm_url.low_urls, ["https://cdn.example/low.mp4"])
        self.assertEqual(rm_url.high_urls, ["https://cdn.example/high.mp4"])
        self.assertEqual(rm_url.meta_field, "url_stream")

        # 31c. Unified cache loader restores frames/sheets from meta.json
        arch = self.out_dir / rm_url.name
        (arch / "frames").mkdir(parents=True, exist_ok=True)
        fp = arch / "frames" / "f00005.00s.jpg"
        Image.new("RGB", (160, 90), (10, 20, 30)).save(fp)
        (arch / "meta.json").write_text(json.dumps({
            "probe": {"width": 1920, "height": 1080, "fps": 30.0, "duration": 600.0},
            "frames": [{"t": 5.0, "file": str(fp), "representative": True}],
            "contact_sheets": [str(arch / "sheets" / "sheet_01.jpg")],
            "sheet_layout": {"orientation": "landscape", "cols": 1, "rows": 1},
        }), encoding="utf-8")
        cached = ms.load_cached_frames_result(arch, rm_url)
        self.assertTrue(cached["skipped"])
        self.assertEqual(len(cached["frames"]), 1)
        self.assertEqual(cached["meta"]["width"], 1920)

    def test_32_smoke_local_cli_and_report_format(self):
        import smoke_local as sl  # noqa: E402

        # 32a. --list prints built-in cases cleanly
        buf_list = io.StringIO()
        with mock.patch.object(sys, "argv", ["smoke_local.py", "--list"]), \
             contextlib.redirect_stdout(buf_list):
            rc_list = sl.main()
        self.assertEqual(rc_list, 0)
        self.assertIn("bili_short_nosub", buf_list.getvalue())
        self.assertIn("bili_long_video", buf_list.getvalue())

        # 32b. --cases + --json runs mocked cases & produces valid summary + Markdown report
        fake_lp_out = json.dumps({
            "ok": True, "mode": "list_pages", "total_pages": 4, "total_duration": 1304.0,
        })
        fake_bili_out = json.dumps({
            "ok": True, "out_dir": "", "index_md": "", "frame_count": 4,
            "contact_sheets": ["s1.jpg"], "subtitle_strips": [],
            "subtitle_source": "无字幕", "subtitle_chars": 0, "duration": 11.0,
        })

        def fake_subproc(cmd, **kw):
            if "--list-pages" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=fake_lp_out + "\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout=fake_bili_out + "\n", stderr="直拉流 2.6MB，用时 0.7s\n")

        buf_json = io.StringIO()
        with mock.patch("smoke_local.subprocess.run", side_effect=fake_subproc), \
             mock.patch.object(sys, "argv", [
                 "smoke_local.py", "--cases", "bili_short_nosub,bili_multipage_list", "--json",
             ]), \
             contextlib.redirect_stdout(buf_json):
            rc_run = sl.main()
        self.assertEqual(rc_run, 0)
        rep = json.loads(buf_json.getvalue().strip())
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["passed"], 2)
        self.assertEqual(rep["results"][0]["warnings"], 0)
        self.assertEqual(rep["results"][0]["bw_note"], "单流 2.6MB")
        md_tbl = sl.format_markdown_report(rep["results"])
        self.assertIn("| `bili_short_nosub` | PASS |", md_tbl)
        self.assertIn("| `bili_multipage_list` | PASS |", md_tbl)

    def test_39_direct_http_media_and_audio_only_graceful(self):
        self.assertTrue(vsf.is_direct_media_url("https://cdn.example.com/demo.mp4?token=1"))
        self.assertTrue(vsf.is_direct_media_url("https://cdn.example.com/podcast.mp3"))
        self.assertFalse(vsf.is_direct_media_url("https://www.bilibili.com/video/BV1xx411c7mD"))
        self.assertFalse(vsf.is_direct_media_url("https://www.youtube.com/watch?v=abc"))

        # Mock direct HTTP MP4 Range probe -> resolves zero yt-dlp
        mp4_head = _make_mock_mp4_header(1280, 720)
        class FakeDirectResp:
            status = 206
            headers = {
                "Content-Type": "video/mp4",
                "Content-Range": "bytes 0-65535/5000000",
                "Accept-Ranges": "bytes",
            }
            def read(self, n=-1):
                return mp4_head
            def geturl(self):
                return "https://cdn.example.com/demo.mp4"
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        with mock.patch("ytdlp_source.urllib.request.urlopen", return_value=FakeDirectResp()):
            d_info = vsf.probe_direct_http_media("https://cdn.example.com/demo.mp4")
        self.assertEqual(d_info["media_kind"], "video")
        self.assertTrue(d_info["accept_ranges"])
        self.assertTrue(d_info["prefer_single_high"])
        self.assertEqual((d_info["width"], d_info["height"]), (1280, 720))

        # Audio file with attached_pic cover art must be detected as audio-only
        audio_ffprobe = json.dumps({
            "streams": [
                {"codec_type": "audio", "duration": "123.4", "codec_name": "mp3"},
                {"codec_type": "video", "width": 500, "height": 500, "disposition": {"attached_pic": 1}},
            ],
            "format": {"duration": "123.4"},
        })
        fake_mp3 = Path(self.tmp) / "episode.mp3"
        fake_mp3.write_bytes(b"ID3")
        with mock.patch("video_scene_frames.run", return_value=subprocess.CompletedProcess(["ffprobe"], 0, audio_ffprobe, "")):
            p_audio = vsf.probe(str(fake_mp3))
        self.assertEqual(p_audio["media_kind"], "audio")
        self.assertFalse(p_audio["has_video"])
        self.assertTrue(p_audio["has_audio"])

        # video_digest gracefully skips frames for local audio
        buf = io.StringIO()
        with mock.patch("bili_common.require_ffmpeg"), \
             mock.patch("video_scene_frames.probe", return_value=p_audio), \
             mock.patch("video_scene_frames.process", side_effect=AssertionError("should skip frames for audio")), \
             mock.patch.object(sys, "argv", ["video_digest.py", str(fake_mp3), "-o", str(self.out_dir), "--json"]), \
             contextlib.redirect_stdout(buf):
            rc = vd.main()
        self.assertEqual(rc, 0)
        res = json.loads(buf.getvalue().strip())
        self.assertEqual(res["media_kind"], "audio")
        self.assertEqual(res["frame_count"], 0)
        self.assertIn("纯音频", Path(res["index_md"]).read_text(encoding="utf-8"))

        # video_scene_frames gives a clear message for audio-only input
        with mock.patch("bili_common.require_ffmpeg"), \
             mock.patch("video_scene_frames.probe", return_value=p_audio):
            with self.assertRaises(RuntimeError) as ctx:
                vsf.process(str(fake_mp3), self.out_dir)
        self.assertIn("纯音频", str(ctx.exception))

    def test_40_playlist_list_pages_and_pyproject_consistency(self):
        self.assertTrue(vsf.is_playlist_url("https://www.youtube.com/playlist?list=PL123", strict_only_playlist=True))
        self.assertFalse(vsf.is_playlist_url("https://www.youtube.com/watch?v=abc&list=PL123", strict_only_playlist=True))
        self.assertTrue(vsf.is_playlist_url("https://www.youtube.com/watch?v=abc&list=PL123", strict_only_playlist=False))

        # Direct HTTP media URL folder names avoid collisions across hosts while ignoring ?t=
        d1 = vsf.direct_media_folder_name("https://a.example.com/demo.mp4")
        d2 = vsf.direct_media_folder_name("https://b.example.com/demo.mp4")
        d1_t = vsf.direct_media_folder_name("https://a.example.com/demo.mp4?t=30")
        self.assertNotEqual(d1, d2)
        self.assertEqual(d1, d1_t)

        fake_pl_json = json.dumps({
            "title": "Demo Playlist",
            "uploader": "ChannelA",
            "entries": [
                {"id": "v1", "title": "Part 1", "duration": 60, "url": "v1"},
                {"id": "v2", "title": "Part 2", "duration": 120, "url": "v2"},
            ],
        })
        buf_pl = io.StringIO()
        with mock.patch("video_scene_frames.run", return_value=subprocess.CompletedProcess(["yt-dlp"], 0, fake_pl_json, "")), \
             mock.patch.object(sys, "argv", ["video_digest.py", "https://www.youtube.com/watch?v=abc&list=PL123", "--list-pages", "--json"]), \
             contextlib.redirect_stdout(buf_pl):
            rc_pl = vd.main()
        self.assertEqual(rc_pl, 0)
        pl_res = json.loads(buf_pl.getvalue().strip())
        self.assertEqual(pl_res["mode"], "list_pages")
        self.assertEqual(pl_res["list_kind"], "playlist")
        self.assertEqual(pl_res["total_pages"], 2)
        self.assertEqual(pl_res["pages"][0]["url"], "https://www.youtube.com/watch?v=v1")

        # Validate pyproject.toml py-modules cover runtime scripts/*.py and exclude smoke_local
        repo_root = Path(__file__).resolve().parents[1]
        pyproj_txt = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
        actual_mods = {p.stem for p in (repo_root / "scripts").glob("*.py") if p.stem != "smoke_local"}
        for mod in actual_mods:
            self.assertIn(f'"{mod}"', pyproj_txt, f"pyproject.toml missing py-module: {mod}")
        self.assertNotIn('"smoke_local"', pyproj_txt)

    def test_43_cached_focus_time_partial_update(self):
        from PIL import Image
        arch = self.out_dir / "BV1fc1234567_缓存焦点测试"
        (arch / "frames").mkdir(parents=True, exist_ok=True)
        (arch / "sheets").mkdir(parents=True, exist_ok=True)
        f10 = arch / "frames" / "f00010.00s.jpg"
        Image.new("RGB", (320, 180), (20, 40, 60)).save(f10)
        (arch / "index.md").write_text("# 缓存焦点测试\n\nold\n", encoding="utf-8")
        (arch / "meta.json").write_text(
            json.dumps({
                "info": {
                    "kind": "bilibili",
                    "bvid": "BV1fc1234567",
                    "page": 1,
                    "total_pages": 1,
                    "title": "缓存焦点测试",
                    "duration": 120.0,
                    "url": "https://www.bilibili.com/video/BV1fc1234567",
                    "sub_src": "AI字幕",
                    "transcript": "测试字幕",
                    "segments": [(0.0, 10.0, "测试字幕")],
                },
                "points": [10.0],
                "frames": [{"t": 10.0, "file": str(f10), "representative": True}],
                "contact_sheets": [],
                "sheet_layout": {},
            }, ensure_ascii=False),
            encoding="utf-8",
        )

        # Case A: missing frame near ?t=45 -> grab_at 1 frame & refresh index/meta
        grab_calls = []
        def fake_grab_at(src, outroot, pts, **kw):
            grab_calls.append(list(pts))
            fp = arch / "frames" / f"f{pts[0]:08.2f}s.jpg"
            Image.new("RGB", (320, 180), (80, 100, 120)).save(fp)
            return {"frames": [{"t": pts[0], "file": str(fp)}]}

        buf1 = io.StringIO()
        with mock.patch.object(vd, "_LOG_TO_STDERR", True), \
             mock.patch("video_scene_frames.grab_at", side_effect=fake_grab_at), \
             contextlib.redirect_stdout(buf1):
            vd._handle_cached_archive(
                arch, arch.name, "https://www.bilibili.com/video/BV1fc1234567?t=45",
                45.0, as_json=True,
            )
        self.assertEqual(grab_calls, [[45.0]])
        r1 = json.loads(buf1.getvalue().strip())
        self.assertTrue(r1["focus_updated"])
        self.assertFalse(r1["skipped"])
        self.assertEqual(r1["focus_time"], 45.0)
        self.assertEqual(r1["frame_count"], 2)
        self.assertIn("链接焦点时间", (arch / "index.md").read_text(encoding="utf-8"))

        # Case B: ?t=45.6 is within +/-1.0s of 45.0s -> zero-network skip returning focus_time & focus_frame
        buf2 = io.StringIO()
        with mock.patch.object(vd, "_LOG_TO_STDERR", True), \
             mock.patch("video_scene_frames.grab_at", side_effect=AssertionError("should not grab when nearby frame exists")), \
             contextlib.redirect_stdout(buf2):
            vd._handle_cached_archive(
                arch, arch.name, "https://www.bilibili.com/video/BV1fc1234567?t=45.6",
                45.6, as_json=True,
            )
        r2 = json.loads(buf2.getvalue().strip())
        self.assertTrue(r2["skipped"])
        self.assertEqual(r2["focus_time"], 45.6)
        self.assertTrue(r2["focus_frame"])

        # Case C: ?t=47.5 exceeds tightened +/-1.0s window -> triggers 1-frame refresh
        grab_calls.clear()
        buf3 = io.StringIO()
        with mock.patch.object(vd, "_LOG_TO_STDERR", True), \
             mock.patch("video_scene_frames.grab_at", side_effect=fake_grab_at), \
             contextlib.redirect_stdout(buf3):
            vd._handle_cached_archive(
                arch, arch.name, "https://www.bilibili.com/video/BV1fc1234567?t=47.5",
                47.5, as_json=True,
            )
        self.assertEqual(grab_calls, [[47.5]])
        r3 = json.loads(buf3.getvalue().strip())
        self.assertTrue(r3["focus_updated"])

    def test_46_ytdlp_manual_vs_auto_subs_and_orig_lang(self):
        # Manual English must beat auto-translated Chinese; auto orig lang preserved for non-zh/en
        meta_man = {
            "language": "en",
            "http_headers": {},
            "subtitles": {"en": [{"ext": "vtt", "url": "https://sub.example/en.vtt"}]},
            "automatic_captions": {"zh-Hans": [{"ext": "vtt", "url": "https://sub.example/zh_auto.vtt"}]},
        }
        t_man = vsf.ytdlp_pick_subtitle_track(meta_man)
        self.assertEqual(t_man["lan"], "en")
        self.assertFalse(t_man["is_auto"])

        meta_ja_auto = {
            "language": "ja",
            "http_headers": {},
            "subtitles": {},
            "automatic_captions": {
                "ja-orig": [{"ext": "vtt", "url": "https://sub.example/ja_orig.vtt"}],
                "es": [{"ext": "vtt", "url": "https://sub.example/es.vtt"}],
            },
        }
        t_ja = vsf.ytdlp_pick_subtitle_track(meta_ja_auto)
        self.assertEqual(t_ja["lan"], "ja-orig")
        self.assertTrue(t_ja["is_auto"])

        vtt_body = b"WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nHello world\n"
        class FakeSubResp:
            headers = {"Content-Encoding": ""}
            def read(self):
                return vtt_body
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        with mock.patch("video_digest.urllib.request.urlopen", return_value=FakeSubResp()):
            txt, lbl, lan, segs = vd.fetch_ytdlp_subtitles("https://youtube.com/watch?v=1", Path(self.tmp), url_meta=meta_man)
        self.assertEqual(lbl, "平台字幕")
        self.assertEqual(lan, "en")
        self.assertEqual(txt, "Hello world")

    def test_47_local_external_and_embedded_subtitles(self):
        # 47a. Sidecar .srt beats embedded streams
        vid1 = Path(self.tmp) / "lecture.mp4"
        vid1.write_bytes(b"mp4")
        srt1 = Path(self.tmp) / "lecture.zh.srt"
        srt1.write_text("1\n00:00:01,000 --> 00:00:03,000\n本地外挂测试字幕\n", encoding="utf-8")
        with mock.patch("video_scene_frames.probe", return_value={"width": 1280, "height": 720, "fps": 30.0, "duration": 20.0, "has_video": True, "media_kind": "video"}):
            info1 = vd.gather_local(str(vid1))
        self.assertEqual(info1["sub_src"], "本地外挂字幕")
        self.assertEqual(info1["lan"], "zh")
        self.assertIn("本地外挂测试字幕", info1["transcript"])

        # 47b. Embedded text soft subtitle extracted while skipping hdmv_pgs_subtitle
        vid2 = Path(self.tmp) / "movie.mkv"
        vid2.write_bytes(b"mkv")
        streams_json = json.dumps({
            "streams": [
                {"index": 2, "codec_name": "hdmv_pgs_subtitle", "tags": {"language": "chi"}},
                {"index": 3, "codec_name": "subrip", "tags": {"language": "eng"}},
            ]
        })
        vtt_out = "WEBVTT\n\n00:00:02.000 --> 00:00:04.000\nEmbedded soft caption\n"
        def fake_vsf_run(cmd, timeout=None):
            if cmd[0] == "ffprobe":
                return subprocess.CompletedProcess(cmd, 0, streams_json, "")
            return subprocess.CompletedProcess(cmd, 0, vtt_out, "")

        with mock.patch("video_scene_frames.run", side_effect=fake_vsf_run):
            txt2, lbl2, lan2, segs2 = vd.load_local_subtitles(str(vid2))
        self.assertEqual(lbl2, "本地内封字幕")
        self.assertEqual(lan2, "eng")
        self.assertEqual(txt2, "Embedded soft caption")

    def test_53_cache_incremental_upgrade_frames_subs_and_whisper(self):
        from PIL import Image

        # 53a. Archive created with --no-frames -> rerun without --force upgrades missing frames only
        os.environ.pop("BILIBILI_COOKIE", None)
        os.environ["BILIBILI_CRED_PATH"] = str(Path(self.tmp) / "no_cred_53.json")
        fake_view = {
            "aid": 530, "cid": 531, "title": "增量补缺测试", "duration": 60, "desc": "",
            "owner": {"name": "UP"}, "pages": [{"page": 1, "cid": 531, "part": "P1", "duration": 60}],
        }
        buf1 = io.StringIO()
        with mock.patch("bili_common.require_ffmpeg"), \
             mock.patch("bili_common.ensure_anon_cookie", return_value="buvid3=a53"), \
             mock.patch("bili_common.get_view_or_raise", return_value=fake_view), \
             mock.patch("bili_common.get_subtitles_full", return_value=("已有平台字幕内容。", "CC字幕", "zh", [(1.0, 4.0, "已有平台字幕内容。")])), \
             mock.patch("bili_common.get_chapters", return_value=[]), \
             mock.patch("bili_common.get_official_summary", return_value=None), \
             mock.patch("bili_common.get_top_comments", return_value=[]), \
             mock.patch("bili_common.fetch_danmaku", return_value=[]), \
             mock.patch.object(sys, "argv", ["video_digest.py", "https://www.bilibili.com/video/BV1up5312345", "--no-frames", "-o", str(self.out_dir), "--json"]), \
             contextlib.redirect_stdout(buf1), contextlib.redirect_stderr(io.StringIO()):
            rc1 = vd.main()
        self.assertEqual(rc1, 0)
        r1 = json.loads(buf1.getvalue().strip())
        self.assertEqual(r1["frame_count"], 0)

        arch = Path(r1["out_dir"])
        def fake_vsf_upgrade(src, outroot, **kw):
            name = kw["name_override"]
            fp = Path(outroot) / name / "frames" / "f00010.00s.jpg"
            fp.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (640, 360), (20, 80, 140)).save(fp)
            sp = Path(outroot) / name / "sheets" / "sheet_01.jpg"
            sp.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (640, 360), (10, 10, 10)).save(sp)
            return {
                "name": name, "points": [10.0],
                "frames": [{"t": 10.0, "file": str(fp), "representative": True}],
                "contact_sheets": [str(sp)],
                "sheet_layout": {"orientation": "landscape", "cols": 1, "rows": 1, "cell": [960, 540]},
                "video_kind": "讲解/录屏",
            }

        buf2 = io.StringIO()
        with mock.patch("bili_common.require_ffmpeg"), \
             mock.patch("bili_common.ensure_anon_cookie", return_value="buvid3=a53"), \
             mock.patch("bili_common.get_view_or_raise", return_value=fake_view), \
             mock.patch("bili_common.get_subtitles_full", return_value=("", "无字幕", "", [])), \
             mock.patch("bili_common.get_chapters", return_value=[]), \
             mock.patch("bili_common.get_official_summary", return_value=None), \
             mock.patch("bili_common.get_top_comments", return_value=[]), \
             mock.patch("bili_common.fetch_danmaku", return_value=[]), \
             mock.patch("video_scene_frames.process", side_effect=fake_vsf_upgrade), \
             mock.patch.object(sys, "argv", ["video_digest.py", "https://www.bilibili.com/video/BV1up5312345", "-o", str(self.out_dir), "--json"]), \
             contextlib.redirect_stdout(buf2), contextlib.redirect_stderr(io.StringIO()):
            rc2 = vd.main()
        self.assertEqual(rc2, 0)
        r2 = json.loads(buf2.getvalue().strip())
        self.assertFalse(r2["skipped"])
        self.assertEqual(r2["cache_upgraded"], ["frames"])
        self.assertEqual(r2["frame_count"], 1)
        self.assertEqual(r2["subtitle_source"], "CC字幕")
        self.assertIn("已有平台字幕内容", (arch / "index.md").read_text(encoding="utf-8"))

        # 53b. Anonymous archive with frames & no subtitles -> logged-in rerun upgrades missing subtitles without re-grabbing frames
        arch_sub = self.out_dir / "BV1lg5312345_登录补字幕"
        (arch_sub / "frames").mkdir(parents=True, exist_ok=True)
        fp_ex = arch_sub / "frames" / "f00005.00s.jpg"
        Image.new("RGB", (640, 360), (40, 40, 40)).save(fp_ex)
        (arch_sub / "index.md").write_text("# 登录补字幕\n\n" + ("旧归档正文占位说明。\n" * 60), encoding="utf-8")
        (arch_sub / "meta.json").write_text(json.dumps({
            "info": {
                "kind": "bilibili", "bvid": "BV1lg5312345", "page": 1, "total_pages": 1,
                "title": "登录补字幕", "duration": 60.0, "url": "https://www.bilibili.com/video/BV1lg5312345",
                "sub_src": "无字幕", "transcript": "", "segments": [],
            },
            "points": [5.0],
            "frames": [{"t": 5.0, "file": str(fp_ex), "representative": True}],
        }, ensure_ascii=False), encoding="utf-8")

        fake_view_lg = dict(fake_view, title="登录补字幕")
        buf3 = io.StringIO()
        with mock.patch("bili_common.require_ffmpeg"), \
             mock.patch("bili_common.load_cred_optional", return_value=({}, "SESSDATA=ok; buvid3=b")), \
             mock.patch("bili_common.ensure_anon_cookie", side_effect=lambda c: c), \
             mock.patch("bili_common.get_view_or_raise", return_value=fake_view_lg), \
             mock.patch("bili_common.get_subtitles_full", return_value=("登录后拿到的AI字幕", "AI字幕", "ai-zh", [(2.0, 6.0, "登录后拿到的AI字幕")])), \
             mock.patch("bili_common.get_chapters", return_value=[]), \
             mock.patch("bili_common.get_official_summary", return_value=None), \
             mock.patch("bili_common.get_top_comments", return_value=[]), \
             mock.patch("bili_common.fetch_danmaku", return_value=[]), \
             mock.patch("video_scene_frames.process", side_effect=AssertionError("must not re-extract existing frames")), \
             mock.patch.object(sys, "argv", ["video_digest.py", "https://www.bilibili.com/video/BV1lg5312345", "-o", str(self.out_dir), "--json"]), \
             contextlib.redirect_stdout(buf3), contextlib.redirect_stderr(io.StringIO()):
            rc3 = vd.main()
        self.assertEqual(rc3, 0)
        r3 = json.loads(buf3.getvalue().strip())
        self.assertFalse(r3["skipped"])
        self.assertEqual(r3["cache_upgraded"], ["subtitles"])
        self.assertEqual(r3["subtitle_source"], "AI字幕")
        self.assertEqual(r3["frame_count"], 1)
        self.assertIn("登录后拿到的AI字幕", (arch_sub / "index.md").read_text(encoding="utf-8"))

        # 53c. Local archive with frames & no subtitles -> rerun with --whisper runs transcription only
        loc_mp4 = Path(self.tmp) / "loc_up53.mp4"
        loc_mp4.write_bytes(b"mp4")
        arch_loc = self.out_dir / "loc_up53"
        (arch_loc / "frames").mkdir(parents=True, exist_ok=True)
        fp_loc = arch_loc / "frames" / "f00003.00s.jpg"
        Image.new("RGB", (640, 360), (60, 60, 60)).save(fp_loc)
        (arch_loc / "index.md").write_text("# loc_up53\n\n" + ("旧本地档案占位说明。\n" * 60), encoding="utf-8")
        (arch_loc / "meta.json").write_text(json.dumps({
            "info": {
                "kind": "local", "media_kind": "video", "title": "loc_up53", "duration": 20.0,
                "url": str(loc_mp4), "sub_src": "无字幕（本地文件）", "transcript": "", "segments": [],
            },
            "points": [3.0],
            "frames": [{"t": 3.0, "file": str(fp_loc), "representative": True}],
        }, ensure_ascii=False), encoding="utf-8")

        buf4 = io.StringIO()
        with mock.patch("bili_common.require_ffmpeg"), \
             mock.patch("bili_common.whisper_transcribe_file", return_value=("本地Whisper补齐字幕", [(1.0, 5.0, "本地Whisper补齐字幕")], "zh", None)), \
             mock.patch("video_scene_frames.process", side_effect=AssertionError("must not re-extract existing frames")), \
             mock.patch.object(sys, "argv", ["video_digest.py", str(loc_mp4), "--whisper", "-o", str(self.out_dir), "--json"]), \
             contextlib.redirect_stdout(buf4), contextlib.redirect_stderr(io.StringIO()):
            rc4 = vd.main()
        self.assertEqual(rc4, 0)
        r4 = json.loads(buf4.getvalue().strip())
        self.assertFalse(r4["skipped"])
        self.assertEqual(r4["cache_upgraded"], ["subtitles"])
        self.assertEqual(r4["subtitle_source"], "Whisper")
        self.assertIn("本地Whisper补齐字幕", (arch_loc / "index.md").read_text(encoding="utf-8"))

    def test_54_ytdlp_no_frames_no_ffmpeg_and_cache_before_subs(self):
        fake_yt_meta = {
            "id": "ytNF54", "title": "NoFFmpegTalk", "uploader": "Ch54",
            "duration": 120.0, "description": "", "chapters": [],
            "subtitles": {"en": [{"ext": "vtt", "url": "https://sub.example/54.vtt"}]},
            "automatic_captions": {}, "http_headers": {}, "formats": [],
        }

        # 54a. External URL with --no-frames never requires ffmpeg
        buf1 = io.StringIO()
        with mock.patch("bili_common.require_ffmpeg", side_effect=AssertionError("--no-frames should not require ffmpeg")), \
             mock.patch("video_scene_frames.ytdlp_meta", return_value=fake_yt_meta), \
             mock.patch("video_digest.fetch_ytdlp_subtitles", return_value=("External talk transcript", "平台字幕", "en", [(1.0, 4.0, "External talk transcript")])) as m_sub, \
             mock.patch.object(sys, "argv", ["video_digest.py", "https://www.youtube.com/watch?v=ytNF54", "--no-frames", "-o", str(self.out_dir), "--json"]), \
             contextlib.redirect_stdout(buf1), contextlib.redirect_stderr(io.StringIO()):
            rc1 = vd.main()
        self.assertEqual(rc1, 0)
        self.assertEqual(m_sub.call_count, 1)
        r1 = json.loads(buf1.getvalue().strip())
        self.assertEqual(r1["subtitle_source"], "平台字幕")
        self.assertIn("hard_sub_detection", r1)

        # 54b. Rerunning same URL checks cache BEFORE calling fetch_ytdlp_subtitles
        buf2 = io.StringIO()
        with mock.patch("bili_common.require_ffmpeg", side_effect=AssertionError("--no-frames skip should not require ffmpeg")), \
             mock.patch("video_scene_frames.ytdlp_meta", return_value=fake_yt_meta), \
             mock.patch("video_digest.fetch_ytdlp_subtitles", side_effect=AssertionError("should skip before fetching subtitles")) as m_sub2, \
             mock.patch.object(sys, "argv", ["video_digest.py", "https://www.youtube.com/watch?v=ytNF54", "--no-frames", "-o", str(self.out_dir), "--json"]), \
             contextlib.redirect_stdout(buf2), contextlib.redirect_stderr(io.StringIO()):
            rc2 = vd.main()
        self.assertEqual(rc2, 0)
        r2 = json.loads(buf2.getvalue().strip())
        self.assertTrue(r2["skipped"])
        self.assertEqual(m_sub2.call_count, 0)
        self.assertIn("hard_sub_detection", r2)

    def test_55_ytdlp_explicit_auth_proxy_and_secret_safety(self):
        import ytdlp_source as ys

        # 55a. Default runtime options read ZERO browser cookies or proxies automatically
        for k in ("VIDEO_DIGEST_YTDLP_COOKIES_FROM_BROWSER", "VIDEO_DIGEST_YTDLP_COOKIES", "VIDEO_DIGEST_PROXY"):
            os.environ.pop(k, None)
        snap0 = ys.set_runtime_options(None, None, None)
        try:
            self.assertEqual(ys.ytdlp_extra_args(), [])
            self.assertIsNone(ys.ffmpeg_proxy_env())

            # Env options + secret sanitization
            ck_file = Path(self.tmp) / "yt_cookies.txt"
            ck_file.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
            os.environ["VIDEO_DIGEST_YTDLP_COOKIES_FROM_BROWSER"] = "chrome"
            os.environ["VIDEO_DIGEST_YTDLP_COOKIES"] = str(ck_file)
            os.environ["VIDEO_DIGEST_PROXY"] = "http://alice:supersecret99@127.0.0.1:7890"
            args_env = ys.ytdlp_extra_args()
            self.assertIn("--cookies-from-browser", args_env)
            self.assertIn("chrome", args_env)
            self.assertIn("--cookies", args_env)
            self.assertIn("--proxy", args_env)
            ff_env = ys.ffmpeg_proxy_env()
            self.assertEqual(ff_env["HTTPS_PROXY"], "http://alice:supersecret99@127.0.0.1:7890")
            self.assertNotIn("alice", ys.sanitize_proxy_for_display(ff_env["HTTPS_PROXY"]))
            self.assertNotIn("supersecret99", ys.sanitize_proxy_for_display(ff_env["HTTPS_PROXY"]))

            # Missing cookies file raises readable error
            os.environ["VIDEO_DIGEST_YTDLP_COOKIES"] = str(Path(self.tmp) / "nonexistent_ck.txt")
            with self.assertRaises(RuntimeError):
                ys.ytdlp_extra_args()

            # --doctor --json leaks zero proxy credentials or raw proxy strings
            os.environ["VIDEO_DIGEST_YTDLP_COOKIES"] = str(ck_file)
            buf_doc = io.StringIO()
            with mock.patch("shutil.which", side_effect=lambda b: f"/usr/bin/{b}"), \
                 mock.patch.object(sys, "argv", ["video_digest.py", "--doctor", "--json"]), \
                 contextlib.redirect_stdout(buf_doc), contextlib.redirect_stderr(io.StringIO()):
                rc_doc = vd.main()
            self.assertEqual(rc_doc, 0)
            raw_doc = buf_doc.getvalue()
            self.assertNotIn("supersecret99", raw_doc)
            self.assertNotIn("alice", raw_doc)
            doc_obj = json.loads(raw_doc.strip())
            self.assertTrue(doc_obj["ytdlp_options"]["proxy_configured"])
            self.assertFalse(doc_obj["ytdlp_options"]["auto_read_browser_cookies"])
            self.assertEqual(doc_obj["ytdlp_options"]["cookies_from_browser"], "chrome")

            # Bot/login error yields clear actionable diagnostic
            diag = ys.classify_ytdlp_error("ERROR: Sign in to confirm you're not a bot. Use --cookies-from-browser")
            self.assertIn("--cookies-from-browser", diag)
            self.assertIn("--cookies", diag)

            # CLI args override env cleanly and restore on exit
            seen_cmds = []
            def fake_run(cmd, timeout=None, env=None):
                seen_cmds.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 1, "", "ERROR: Sign in to confirm you're not a bot")

            buf_cli = io.StringIO()
            with mock.patch("video_scene_frames.run", side_effect=fake_run), \
                 mock.patch.object(sys, "argv", [
                     "video_digest.py", "https://www.youtube.com/watch?v=botGate55",
                     "--no-frames", "--cookies-from-browser", "edge",
                     "--proxy", "http://127.0.0.1:8888", "-o", str(self.out_dir), "--json",
                 ]), contextlib.redirect_stdout(buf_cli), contextlib.redirect_stderr(io.StringIO()):
                rc_cli = vd.main()
            self.assertEqual(rc_cli, 1)
            self.assertIn("edge", seen_cmds[0])
            self.assertIn("http://127.0.0.1:8888", seen_cmds[0])
            err_res = json.loads(buf_cli.getvalue().strip())
            self.assertFalse(err_res["ok"])
            self.assertIn("登录", err_res["error"])
            # Runtime options restored cleanly after main() returns
            self.assertEqual(ys.get_runtime_options()["cookies_from_browser"], "chrome")
        finally:
            ys.restore_runtime_options(snap0)
            for k in ("VIDEO_DIGEST_YTDLP_COOKIES_FROM_BROWSER", "VIDEO_DIGEST_YTDLP_COOKIES", "VIDEO_DIGEST_PROXY"):
                os.environ.pop(k, None)

    def test_56_subtitle_mismatch_and_ai_density_guards(self):
        # 56a. Duration overflow must reject even when cid is present in subtitle URL
        bad_segs = [(0.0, 10.0, "开头内容"), (410.0, 421.0, "无关手机评测字幕")]
        ok, code, reason = bc.validate_subtitle_segments(bad_segs, duration=137.0, is_ai=True)
        self.assertFalse(ok)
        self.assertEqual(code, "bili_subtitle_mismatch")
        self.assertIn("421s", reason)

        # 56b. Extreme AI speech density must reject
        dense_text = "测试" * 300  # 600 CJK chars in 30s = 20 units/s
        ok_d, code_d, _ = bc.validate_subtitle_segments([(0.0, 29.0, dense_text)], duration=30.0, is_ai=True)
        self.assertFalse(ok_d)
        self.assertEqual(code_d, "bili_subtitle_anomaly")

        # 56c. Normal subtitle with slight tail drift passes
        good_segs = [(0.0, 5.0, "大家好"), (125.0, 145.0, "总结一下")]
        ok_g, _, _ = bc.validate_subtitle_segments(good_segs, duration=137.0, is_ai=True)
        self.assertTrue(ok_g)

        # 56d. End-to-end get_subtitles_full drops mismatched ai-zh even when cid_in_url is True and records warning
        warns = []
        wbi_resp = {
            "code": 0,
            "data": {
                "subtitle": {
                    "subtitles": [
                        {"lan": "ai-zh", "subtitle_url": "//aisubtitle.hdslb.com/bfs/ai_subtitle/prod/123456_777.json"}
                    ]
                }
            },
        }
        with mock.patch("bili_common.wbi_api", return_value=wbi_resp), \
             mock.patch("bili_common.fetch_subtitle_segments", return_value=bad_segs), \
             mock.patch("bili_common.jitter"):
            text, label, lan, segs = bc.get_subtitles_full(
                "BV1mis000001", 777, 1, cookie="SESSDATA=ok", duration=137.0, warnings_out=warns
            )
        self.assertEqual((text, label, lan, segs), ("", "无字幕", "", []))
        norm_w = bc.normalize_warnings(warns)
        self.assertTrue(any(w["code"] == "bili_subtitle_mismatch" for w in norm_w))

        # 56e. render_md surfaces mismatch warning near subtitle section
        info = {
            "kind": "bilibili",
            "bvid": "BV1mis000001",
            "page": 1,
            "title": "串台测试",
            "author": "UP",
            "duration": 137.0,
            "sub_src": "无字幕",
            "lan": "",
            "transcript": "",
            "segments": [],
            "url": "https://www.bilibili.com/video/BV1mis000001",
            "warnings": norm_w,
        }
        md_txt = vd.render_md(info, [], [])
        self.assertIn("疑似串台已丢弃", md_txt)

    def test_57_json_schema_version_and_jump_links(self):
        # 59a. bili_jump strips existing t= param before appending new timestamp
        self.assertEqual(
            bc.bili_jump("https://www.bilibili.com/video/BV1xx?p=2&t=30", 95, page=2),
            "https://www.bilibili.com/video/BV1xx?p=2&t=95",
        )
        self.assertEqual(
            bc.bili_jump("https://www.youtube.com/watch?v=abc123&t=12s", 90),
            "https://www.youtube.com/watch?v=abc123&t=90s",
        )

        # 59b. render_md renders clickable jump links for focus_time & official AI summary timestamps
        info = {
            "kind": "bilibili",
            "bvid": "BV1jmp000001",
            "page": 1,
            "title": "跳转测试",
            "author": "UP",
            "duration": 300.0,
            "focus_time": 42.0,
            "sub_src": "CC字幕",
            "lan": "zh-CN",
            "transcript": "hello world",
            "segments": [(0.0, 5.0, "hello world")],
            "url": "https://www.bilibili.com/video/BV1jmp000001",
            "official_summary": {
                "summary": "摘要",
                "outline": [{"title": "第一部分", "timestamp": 60, "points": [{"timestamp": 75, "content": "要点A"}]}],
            },
        }
        md_txt = vd.render_md(info, [], [])
        self.assertIn("[00:42](https://www.bilibili.com/video/BV1jmp000001?t=42)", md_txt)
        self.assertIn("[01:00](https://www.bilibili.com/video/BV1jmp000001?t=60)", md_txt)
        self.assertIn("[01:15](https://www.bilibili.com/video/BV1jmp000001?t=75)", md_txt)

        # 59c. --doctor --json and error --json always carry schema_version == "1.0"
        buf_doc = io.StringIO()
        with mock.patch.object(sys, "argv", ["video_digest.py", "--doctor", "--json"]), \
             contextlib.redirect_stdout(buf_doc), contextlib.redirect_stderr(io.StringIO()):
            rc = vd.main()
        self.assertEqual(rc, 0)
        doc_obj = json.loads(buf_doc.getvalue().strip())
        self.assertEqual(doc_obj["schema_version"], bc.JSON_SCHEMA_VERSION)

        buf_err = io.StringIO()
        with mock.patch.object(sys, "argv", ["video_digest.py", "--json"]), \
             contextlib.redirect_stdout(buf_err), contextlib.redirect_stderr(io.StringIO()):
            rc_err = vd.main()
        self.assertEqual(rc_err, 1)
        err_obj = json.loads(buf_err.getvalue().strip())
        self.assertEqual(err_obj["schema_version"], bc.JSON_SCHEMA_VERSION)


if __name__ == "__main__":
    unittest.main()
