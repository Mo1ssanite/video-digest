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
             mock.patch("bili_common.fetch_danmaku", return_value=[]), \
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
    def test_30_subtitle_wbi_priority_and_default_out_root(self):
        # 30a. Authoritative wbi/v2 empty subtitles stop after 2 attempts without touching dead player/v2
        calls = []

        def fake_wbi(base_url, params, cookie="", **kw):
            calls.append(("wbi", base_url))
            return {"code": 0, "data": {"subtitle": {"subtitles": []}}}

        def fake_api(url, cookie="", **kw):
            calls.append(("v2", url))
            return {"code": 0, "data": {"subtitle": {"subtitles": []}}}

        with mock.patch("bili_common.wbi_api", side_effect=fake_wbi),              mock.patch("bili_common.api", side_effect=fake_api),              mock.patch("bili_common.jitter"):
            res = bc.get_subtitles_full("BV1empty", 999, cookie="buvid3=a", duration=15.0)
        self.assertEqual(res, ("", "无字幕", "", []))
        self.assertEqual([c[0] for c in calls], ["wbi", "wbi"])

        # 30b. When wbi/v2 fails, fallback player/v2 rejects mismatched long sub (1716s > 11s) and accepts valid duration sub
        sub_warns = []

        def fake_wbi_fail(*a, **kw):
            return {"code": -400}

        def fake_api_fallback(url, cookie="", **kw):
            return {
                "code": 0,
                "data": {"subtitle": {"subtitles": [
                    {"lan": "ai-zh", "subtitle_url": "//aisubtitle.hdslb.com/bfs/ai_subtitle/prod/wronghash"},
                ]}},
            }

        with mock.patch("bili_common.wbi_api", side_effect=fake_wbi_fail),              mock.patch("bili_common.api", side_effect=fake_api_fallback),              mock.patch("bili_common.fetch_subtitle_segments", return_value=[(0.0, 1716.5, "串台新疆自驾字幕")]),              mock.patch("bili_common.jitter"):
            res_cross = bc.get_subtitles_full("BV1short", 111, warn_fn=sub_warns.append, duration=11.0)
        self.assertEqual(res_cross, ("", "无字幕", "", []))
        self.assertTrue(any("超出视频时长" in w for w in sub_warns))

        # Valid duration sub without cid in URL is accepted when wbi/v2 falls back to player/v2
        with mock.patch("bili_common.wbi_api", side_effect=fake_wbi_fail),              mock.patch("bili_common.api", side_effect=fake_api_fallback),              mock.patch("bili_common.fetch_subtitle_segments", return_value=[(0.5, 9.2, "正确匹配的字幕")]),              mock.patch("bili_common.jitter"):
            txt_ok, lbl_ok, lan_ok, _ = bc.get_subtitles_full("BV1short", 111, duration=11.0)
        self.assertEqual(txt_ok, "正确匹配的字幕")
        self.assertEqual(lbl_ok, "AI字幕")

        # 30c. default_out_root redirects inside-skill-root runs to ~/video-digest-out, keeps external CWDs local
        skill_root = Path(self.tmp) / "skills" / "video-digest"
        (skill_root / "scripts").mkdir(parents=True, exist_ok=True)
        outside = Path(self.tmp) / "workspace_proj"
        outside.mkdir(parents=True, exist_ok=True)
        os.environ.pop("VIDEO_DIGEST_OUT", None)
        self.assertEqual(bc.default_out_root(cwd=skill_root, skill_root=skill_root), Path.home() / "video-digest-out")
        self.assertEqual(bc.default_out_root(cwd=skill_root / "scripts", skill_root=skill_root), Path.home() / "video-digest-out")
        self.assertEqual(bc.default_out_root(cwd=outside, skill_root=skill_root), Path("./video-digest-out"))
        os.environ["VIDEO_DIGEST_OUT"] = str(Path(self.tmp) / "custom_out")
        self.assertEqual(bc.default_out_root(cwd=skill_root, skill_root=skill_root), Path(self.tmp) / "custom_out")

    def test_33_url_start_time_and_bili_ref_full(self):
        self.assertEqual(bc.parse_url_start_time("https://www.bilibili.com/video/BV1xx411c7mD?t=123"), 123.0)
        self.assertEqual(bc.parse_url_start_time("https://www.youtube.com/watch?v=abc&t=2m10s"), 130.0)
        self.assertEqual(bc.parse_url_start_time("https://www.youtube.com/watch?v=abc&t=1h02m03s"), 3723.0)
        self.assertEqual(bc.parse_url_start_time("https://example.com/v.mp4#t=90"), 90.0)
        self.assertEqual(bc.parse_url_start_time("https://www.bilibili.com/video/BV1xx411c7mD?start_progress=125000"), 125.0)
        self.assertEqual(bc.parse_url_start_time("https://www.youtube.com/watch?v=abc&start=02:15"), 135.0)
        self.assertIsNone(bc.parse_url_start_time("https://www.youtube.com/watch?v=abc&t=-10"))
        self.assertIsNone(bc.parse_url_start_time("https://www.youtube.com/watch?v=abc&t=0"))
        self.assertIsNone(bc.parse_url_start_time(str(Path(self.tmp) / "local.mp4")))

        bvid, page, start_t = bc.parse_bili_ref_full("https://www.bilibili.com/video/BV1xx411c7mD?p=2&t=1m45s")
        self.assertEqual((bvid, page, start_t), ("BV1xx411c7mD", 2, 105.0))
        self.assertEqual(bc.parse_bili_ref("https://www.bilibili.com/video/BV1xx411c7mD?p=2&t=1m45s"), ("BV1xx411c7mD", 2))

    def test_34_comment_timeline_extraction(self):
        comments = [
            {"author": "路人", "likes": 999, "pinned": False, "text": "比分 1:02 对 2:03 最后 3:04 结束"},
            {
                "author": "课代表A",
                "likes": 500,
                "pinned": False,
                "text": "00:10 开场 02:30 核心原理 05:10-08:20 实操演示 09:00 总结",
                "_raw_text": "00:10 开场引入\n02:30 核心原理讲解\n05:10-08:20 实操演示过程\n09:00 总结回顾",
            },
            {
                "author": "UP置顶",
                "likes": 120,
                "pinned": True,
                "text": "0:00 简介 1:20：安装 04:05 测试 08:15 结论",
                "_raw_text": "0:00 项目简介\n1:20：环境安装\n04:05 性能测试\n08:15 结论建议",
            },
        ]
        tl = bc.extract_comment_timeline(comments, duration=600.0)
        self.assertEqual(len(tl), 4)
        self.assertEqual(tl[0]["author"], "UP置顶")
        self.assertEqual(tl[0]["from"], 0.0)
        self.assertEqual(tl[1]["from"], 80.0)
        self.assertEqual(tl[1]["title"], "环境安装")
        self.assertEqual(tl[3]["to"], 600.0)

        # Range timestamps must not split the end time into a fake entry
        tl_no_pin = bc.extract_comment_timeline([comments[1]], duration=600.0)
        self.assertEqual(len(tl_no_pin), 4)
        self.assertEqual(tl_no_pin[2]["from"], 310.0)
        self.assertEqual(tl_no_pin[2]["to"], 500.0)

        # Out-of-order and out-of-duration noise rejected
        bad = [
            {"author": "x", "likes": 1, "pinned": False, "text": "05:00 aa 01:00 bb 09:00 cc 02:00 dd"},
            {"author": "y", "likes": 1, "pinned": False, "text": "00:10 开场 15:00 超界 20:00 超界"},
        ]
        self.assertEqual(bc.extract_comment_timeline(bad, duration=120.0), [])

    def test_35_danmaku_xml_and_peak_detection(self):
        import zlib
        dm_xml = (
            '<?xml version="1.0" encoding="UTF-8"?><i>'
            '<d p="1.2,1,25,16777215,0,0,0,1">来了来了</d>'
            '<d p="2.0,1,25,16777215,0,0,0,2">第一</d>'
            + "".join(f'<d p="{65.0 + i * 0.2:.1f},1,25,16777215,0,0,0,{i}">前方高能</d>' for i in range(18))
            + "".join(f'<d p="{20.0 + i * 12.0:.1f},1,25,16777215,0,0,0,{100+i}">正常弹幕{i}</d>' for i in range(12))
            + "</i>"
        ).encode("utf-8")

        class FakeDmResp:
            def __init__(self, data):
                self._data = data
            def read(self):
                return self._data
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        # Test raw deflate decompression
        raw_comp = zlib.compressobj(level=6, wbits=-zlib.MAX_WBITS)
        raw_bytes = raw_comp.compress(dm_xml) + raw_comp.flush()
        with mock.patch("bili_common.urllib.request.urlopen", return_value=FakeDmResp(raw_bytes)):
            items = bc.fetch_danmaku(12345)
        self.assertGreaterEqual(len(items), 30)

        # Test plain XML decompression
        with mock.patch("bili_common.urllib.request.urlopen", return_value=FakeDmResp(dm_xml)):
            items_plain = bc.fetch_danmaku(12345)
        self.assertEqual(len(items_plain), len(items))

        peaks = bc.detect_danmaku_peaks(items, duration=180.0, max_peaks=3)
        self.assertEqual(len(peaks), 1)
        self.assertGreaterEqual(peaks[0]["start"], 60.0)
        self.assertLessEqual(peaks[0]["end"], 75.0)
        self.assertIn("前方高能", peaks[0]["samples"])

        # Too few danmaku returns empty silently
        self.assertEqual(bc.detect_danmaku_peaks(items[:5], duration=180.0), [])

    def test_36_bili_collection_parsing_and_season_api(self):
        self.assertEqual(
            bc.parse_bili_collection_ref("https://space.bilibili.com/12345/channel/collectiondetail?sid=67890"),
            ("12345", "67890"),
        )
        self.assertEqual(
            bc.parse_bili_collection_ref("https://space.bilibili.com/12345/lists/67890?type=season"),
            ("12345", "67890"),
        )
        self.assertEqual(
            bc.parse_bili_collection_ref("https://www.bilibili.com/list/12345?sid=67890"),
            ("12345", "67890"),
        )
        self.assertEqual(
            bc.parse_bili_collection_ref("https://www.bilibili.com/video/BV1xx411c7mD"),
            (None, None),
        )

        mock_view = {
            "owner": {"mid": 555},
            "ugc_season": {
                "id": 999,
                "mid": 555,
                "title": "测试合集",
                "ep_count": 2,
                "sections": [{
                    "episodes": [
                        {"bvid": "BV1aaa111111", "title": "第一集", "arc": {"duration": 100}},
                        {"bvid": "BV1bbb222222", "title": "第二集", "arc": {"duration": 200}},
                    ]
                }],
            },
        }
        col = bc.extract_bili_season_from_view(mock_view)
        self.assertEqual(col["title"], "测试合集")
        self.assertEqual(col["total"], 2)
        self.assertEqual(col["episodes"][1]["bvid"], "BV1bbb222222")

        fake_api = {
            "code": 0,
            "data": {
                "meta": {"name": "合集·测试", "total": 2},
                "archives": [
                    {"bvid": "BV1aaa111111", "title": "第一集", "duration": 100},
                    {"bvid": "BV1bbb222222", "title": "第二集", "duration": 200},
                ],
            },
        }
        with mock.patch("bili_common.api", return_value=fake_api):
            res = bc.get_bili_season_list("555", "999")
        self.assertTrue(res["ok"])
        self.assertEqual(res["list_kind"], "bili_season")
        self.assertEqual(res["total_pages"], 2)
        self.assertEqual(res["total_duration"], 300.0)

    def test_41_comment_timeline_bidirectional_and_danmaku_cap(self):
        # Title-before-timestamp multiline comment
        cm_rev = [{
            "author": "课代表B",
            "likes": 200,
            "pinned": False,
            "text": "开场引入 00:10 核心原理 02:30 实操演示 05:10 总结回顾 09:00",
            "_raw_text": "开场引入 00:10\n核心原理：02:30\n实操演示 05:10-06:00\n总结回顾 09:00",
        }]
        tl_rev = bc.extract_comment_timeline(cm_rev, duration=600.0)
        self.assertEqual(len(tl_rev), 4)
        self.assertEqual(tl_rev[0]["title"], "开场引入")
        self.assertEqual(tl_rev[0]["from"], 10.0)
        self.assertEqual(tl_rev[1]["title"], "核心原理")
        self.assertEqual(tl_rev[2]["from"], 310.0)
        self.assertEqual(tl_rev[2]["to"], 360.0)

        # Single-line title-before-timestamp fallback
        cm_single = [{
            "author": "课代表C",
            "likes": 50,
            "pinned": False,
            "text": "开场白 00:05 正文讲解 01:20 结尾总结 03:40",
        }]
        tl_s = bc.extract_comment_timeline(cm_single, duration=300.0)
        self.assertEqual(len(tl_s), 3)
        self.assertEqual(tl_s[1]["title"], "正文讲解")
        self.assertEqual(tl_s[1]["from"], 80.0)

        # Danmaku peak cap: 3 with subtitles vs 5 without subtitles
        dm_items = []
        for idx, center in enumerate([25.0, 80.0, 140.0, 200.0, 260.0]):
            for j in range(16):
                dm_items.append((center + j * 0.1, f"高能{idx}"))
        for i in range(60):
            dm_items.append((i * 5.0, f"普通{i}"))

        fake_view = {
            "aid": 1, "cid": 222, "title": "弹幕分档测试", "duration": 310,
            "owner": {"name": "UP", "mid": 99},
            "pages": [{"page": 1, "cid": 222, "part": "P1", "duration": 310}],
        }
        with mock.patch("bili_common.get_view_or_raise", return_value=fake_view), \
             mock.patch("bili_common.get_subtitles_full", return_value=("有字幕文本", "AI字幕", "ai-zh", [(0.0, 5.0, "有字幕文本")])), \
             mock.patch("bili_common.get_chapters", return_value=[]), \
             mock.patch("bili_common.get_official_summary", return_value=None), \
             mock.patch("bili_common.get_top_comments", return_value=[]), \
             mock.patch("bili_common.fetch_danmaku", return_value=dm_items):
            info_sub, _ = vd.gather_bili("https://www.bilibili.com/video/BV1dm1234567", cookie="")
        self.assertLessEqual(len(info_sub["danmaku_peaks"]), 3)

        with mock.patch("bili_common.get_view_or_raise", return_value=fake_view), \
             mock.patch("bili_common.get_subtitles_full", return_value=("", "无字幕", "", [])), \
             mock.patch("bili_common.get_chapters", return_value=[]), \
             mock.patch("bili_common.get_official_summary", return_value=None), \
             mock.patch("bili_common.get_top_comments", return_value=[]), \
             mock.patch("bili_common.fetch_danmaku", return_value=dm_items):
            info_nosub, _ = vd.gather_bili("https://www.bilibili.com/video/BV1dm1234567", cookie="")
        self.assertEqual(len(info_nosub["danmaku_peaks"]), 5)

    def test_44_multilang_transcript_and_ass_parser(self):
        en_segs = [
            (0.0, 2.5, "Welcome to our architecture walkthrough"),
            (2.5, 5.2, "covering streaming caches and queues"),
            (5.2, 8.0, "let us inspect the throughput curve."),
        ]
        en_blocks = bc.format_transcript_blocks(en_segs)
        self.assertEqual(len(en_blocks), 1)
        en_text = en_blocks[0]["text"]
        self.assertNotIn("，", en_text)
        self.assertNotIn("。", en_text)
        self.assertIn("walkthrough covering", en_text)

        zh_segs = [
            (0.0, 3.0, "这是一段用于测试中文分句和全角标点的字幕内容"),
            (3.0, 6.0, "当累计字数超过二十二个字时应当自动补上中文逗号"),
        ]
        zh_blocks = bc.format_transcript_blocks(zh_segs)
        self.assertTrue("，" in zh_blocks[0]["text"] or "。" in zh_blocks[0]["text"])

        ass_raw = (
            "[Script Info]\nTitle: Demo\n[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            "Dialogue: 0,0:00:01.00,0:00:03.50,Default,,0,0,0,,{\\an8}First\\Nline\n"
            "Dialogue: 0,0:00:04.00,0:00:06.00,Default,,0,0,0,,Second line\n"
        )
        parsed_ass = bc.parse_subtitle_text(ass_raw, ".ass")
        self.assertEqual(len(parsed_ass), 2)
        self.assertEqual(parsed_ass[0][2], "First line")
        self.assertEqual(parsed_ass[1][2], "Second line")

    def test_45_wbi_v2_chapter_reuse_and_dynamic_single_high(self):
        # Dynamic single-high cost model: 32MB high stream with 40 frames beats 15MB low + 40 seeks
        self.assertTrue(bc.should_prefer_single_high(15 * 1024 * 1024, 32 * 1024 * 1024, est_frames=40))
        # Large 120MB video stays dual-stream Range
        self.assertFalse(bc.should_prefer_single_high(15 * 1024 * 1024, 120 * 1024 * 1024, est_frames=40))

        # gather_bili reuses single wbi/v2 response for both subtitles & chapters
        wbi_calls = []
        sub_json = {"body": [{"from": 1.0, "to": 4.0, "content": "测试字幕"}]}
        def fake_wbi(base_url, params, cookie="", **kw):
            wbi_calls.append(base_url)
            if "wbi/v2" in base_url:
                return {
                    "code": 0,
                    "data": {
                        "subtitle": {"subtitles": [{"lan": "ai-zh", "subtitle_url": "https://sub.example/111?cid=222"}]},
                        "view_points": [{"from": 0, "to": 60, "content": "合并章节"}],
                    },
                }
            return {"code": -404}

        fake_view = {
            "aid": 1, "cid": 222, "title": "合并wbi测试", "duration": 120,
            "owner": {"name": "UP", "mid": 99},
            "pages": [{"page": 1, "cid": 222, "part": "P1", "duration": 120}],
        }
        with mock.patch("bili_common.get_view_or_raise", return_value=fake_view), \
             mock.patch("bili_common.wbi_api", side_effect=fake_wbi), \
             mock.patch("bili_common.fetch_subtitle_segments", return_value=[(1.0, 4.0, "测试字幕")]), \
             mock.patch("bili_common.get_official_summary", return_value=None), \
             mock.patch("bili_common.get_top_comments", return_value=[]):
            info, _ = vd.gather_bili("https://www.bilibili.com/video/BV1wb1234567", cookie="")
        self.assertEqual(len([u for u in wbi_calls if "wbi/v2" in u]), 1)
        self.assertEqual(len(info["chapters"]), 1)
        self.assertEqual(info["chapters"][0]["title"], "合并章节")

    def test_50_description_timeline_extraction_and_priority(self):
        # 50a. Extract description timeline across Chinese/English formats & reject unordered noise
        desc_ok = (
            "本视频详细拆解系统架构：\n"
            "00:00 开场与目标\n"
            "01:45 核心管线设计\n"
            "05:30 性能对比测试\n"
        )
        desc_chs = bc.extract_text_timeline(desc_ok, duration=600.0, source="description")
        self.assertEqual(len(desc_chs), 3)
        self.assertEqual(desc_chs[0]["source"], "description")
        self.assertEqual(desc_chs[1]["from"], 105.0)
        self.assertEqual(desc_chs[1]["to"], 330.0)
        self.assertEqual(desc_chs[2]["title"], "性能对比测试")

        noise_desc = "记录一下 08:20 起床，昨天 01:10 睡着，上次 03:00 调试"
        self.assertEqual(bc.extract_text_timeline(noise_desc, duration=600.0), [])

        # 50b. Priority check: official chapters > description timeline > comment timeline
        fake_view = {
            "aid": 50, "cid": 505, "title": "章节优先级测试", "duration": 600,
            "desc": desc_ok,
            "owner": {"name": "UP主", "mid": 50},
            "pages": [{"page": 1, "cid": 505, "part": "P1", "duration": 600}],
        }
        top_cm = [{"author": "热心课代表", "likes": 120, "pinned": True, "text": "课代表", "_raw_text": "00:10 评论节点一\n02:00 评论节点二\n04:00 评论节点三"}]
        with mock.patch("bili_common.get_view_or_raise", return_value=fake_view), \
             mock.patch("bili_common.get_subtitles_full", return_value=("正文内容", "CC字幕", "zh", [(0.0, 2.0, "正文内容")])), \
             mock.patch("bili_common.get_chapters", return_value=[]), \
             mock.patch("bili_common.get_official_summary", return_value=None), \
             mock.patch("bili_common.get_top_comments", return_value=top_cm), \
             mock.patch("bili_common.fetch_danmaku", return_value=[]):
            info_desc, _ = vd.gather_bili("https://www.bilibili.com/video/BV1dt1234567", cookie="")
        self.assertEqual(len(info_desc["chapters"]), 3)
        self.assertEqual(info_desc["chapters"][0]["source"], "description")
        self.assertEqual(len(info_desc["comment_timeline"]), 3)
        md_desc = vd.render_md(info_desc, [], [])
        self.assertIn("## 视频章节（提取自简介）", md_desc)
        self.assertIn("核心管线设计", md_desc)

        official_ch = [{"from": 0.0, "to": 300.0, "title": "官方章节一"}]
        with mock.patch("bili_common.get_view_or_raise", return_value=fake_view), \
             mock.patch("bili_common.get_subtitles_full", return_value=("正文内容", "CC字幕", "zh", [(0.0, 2.0, "正文内容")])), \
             mock.patch("bili_common.get_chapters", return_value=official_ch), \
             mock.patch("bili_common.get_official_summary", return_value=None), \
             mock.patch("bili_common.get_top_comments", return_value=top_cm), \
             mock.patch("bili_common.fetch_danmaku", return_value=[]):
            info_off, _ = vd.gather_bili("https://www.bilibili.com/video/BV1dt1234567", cookie="")
        self.assertEqual(info_off["chapters"][0]["title"], "官方章节一")
        md_off = vd.render_md(info_off, [], [])
        self.assertIn("## 视频章节\n", md_off)
        self.assertNotIn("提取自简介", md_off)


class TestRegressionGuards(unittest.TestCase):
    def test_is_bili_accepts_bare_bv(self):
        self.assertTrue(bc.is_bili("BV1QFepznEoz"))
        self.assertTrue(bc.is_bili("BV1QFepznEoz?p=2"))
        self.assertFalse(bc.is_bili("not-a-bv.mp4"))

    def test_gather_local_rejects_missing_or_directory(self):
        with tempfile.TemporaryDirectory() as td:
            missing = os.path.join(td, "not-exist.mp4")
            with self.assertRaises(FileNotFoundError):
                vd.gather_local(missing)
            with self.assertRaises(IsADirectoryError):
                vd.gather_local(td)

    def test_grab_at_rejects_non_archive_directory(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch("bili_common.require_ffmpeg"):
                with self.assertRaises(RuntimeError):
                    vsf.grab_at(td, td, [1.0])


if __name__ == "__main__":
    unittest.main()
