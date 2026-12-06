# -*- coding: utf-8 -*-
"""
Bilibili official web QR-code login tool (Agent-friendly, zero secret echo).

Modes:
    python scripts/bili_login.py                      # Interactive: print QR + save PNG + poll
    python scripts/bili_login.py --check --json       # Check current login status
    python scripts/bili_login.py --start --json       # Generate QR PNG & qrcode_key (non-blocking)
    python scripts/bili_login.py --poll <key> --json  # Poll until scanned/expired/timeout

Security:
    Never prints SESSDATA, bili_jct, ac_time_value, refresh_token, or raw cookies.
    Saves credentials directly to disk (~/.bilibili-cli/credential.json or BILIBILI_CRED_PATH).
"""
import argparse
import gzip
import hashlib
import http.cookiejar
import io
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bili_common as bc

PASSPORT_BASE = "https://passport.bilibili.com/x/passport-login/web/qrcode"
NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
SPI_URL = "https://api.bilibili.com/x/frontend/finger/spi"
COOKIE_INFO_URL = "https://passport.bilibili.com/x/passport-login/web/cookie/info"
CORRESPOND_URL_TMPL = "https://www.bilibili.com/correspond/1/{path}"
COOKIE_REFRESH_URL = "https://passport.bilibili.com/x/passport-login/web/cookie/refresh"
COOKIE_CONFIRM_URL = "https://passport.bilibili.com/x/passport-login/web/confirm/refresh"
POPULAR_URL = "https://api.bilibili.com/x/web-interface/popular?ps=5"

# Bilibili official RSA-1024 public key for web cookie correspondPath (RFC 8017 OAEP-SHA256)
_REFRESH_PUBKEY_N = int(
    "cb81dd8e02470656da04dd38544446e2a3412051cfe9adc6a330a5ef90228509"
    "684960970b91c3360ca29c49e1690ff8fa068cb9dfc6179d1e9585cb9424e847"
    "db1ef59f33e37dd4dca8ccfb7631ee9b4a92640d00c8204300152a0ab7cd8028"
    "89d3445aec69918fe6022b534912e7b095be3424dad1ba81145e969b533181f1",
    16,
)
_REFRESH_PUBKEY_E = 65537


def _make_opener(jar=None):
    if jar is None:
        jar = http.cookiejar.CookieJar()
    return jar, urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def _read_response_text(resp) -> str:
    raw = resp.read()
    enc = ""
    try:
        headers = getattr(resp, "headers", None)
        if headers is not None:
            enc = str(headers.get("Content-Encoding") or "").lower()
    except Exception:
        enc = ""
    if enc == "gzip" or raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.decompress(raw)
        except Exception:
            pass
    return raw.decode("utf-8", errors="replace")


def _api_get(opener, url, headers=None, timeout=20):
    hdrs = {
        "User-Agent": bc.UA,
        "Referer": bc.REFERER + "/",
        "Accept": "application/json, text/plain, */*",
    }
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    with opener.open(req, timeout=timeout) as r:
        raw = _read_response_text(r)
    return json.loads(raw)


def _api_text(opener, url, headers=None, timeout=20) -> str:
    hdrs = {
        "User-Agent": bc.UA,
        "Referer": bc.REFERER + "/",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    with opener.open(req, timeout=timeout) as r:
        return _read_response_text(r)


def _api_post_form(opener, url, form_dict, headers=None, timeout=20):
    hdrs = {
        "User-Agent": bc.UA,
        "Referer": bc.REFERER + "/",
        "Origin": bc.REFERER,
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    if headers:
        hdrs.update(headers)
    body = urllib.parse.urlencode(form_dict).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=hdrs, method="POST")
    with opener.open(req, timeout=timeout) as r:
        raw = _read_response_text(r)
    return json.loads(raw)


def _seed_jar(jar: http.cookiejar.CookieJar, cred: dict):
    pairs = (
        ("SESSDATA", cred.get("sessdata", "")),
        ("bili_jct", cred.get("bili_jct", "")),
        ("buvid3", cred.get("buvid3", "")),
        ("buvid4", cred.get("buvid4", "")),
        ("b_nut", cred.get("b_nut", "")),
        ("DedeUserID", cred.get("dedeuserid", "")),
    )
    for name, val in pairs:
        if not val:
            continue
        ck = http.cookiejar.Cookie(
            version=0,
            name=name,
            value=str(val),
            port=None,
            port_specified=False,
            domain=".bilibili.com",
            domain_specified=True,
            domain_initial_dot=True,
            path="/",
            path_specified=True,
            secure=False,
            expires=None,
            discard=True,
            comment=None,
            comment_url=None,
            rest={},
        )
        jar.set_cookie(ck)


def _mgf1_sha256(seed: bytes, mask_len: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < mask_len:
        c = counter.to_bytes(4, "big")
        out.extend(hashlib.sha256(seed + c).digest())
        counter += 1
    return bytes(out[:mask_len])


def _correspond_path(ts_ms: int, _seed: bytes = None) -> str:
    """Encrypt refresh_<ts_ms> using RFC 8017 RSAES-OAEP (SHA-256) with stdlib only."""
    k = 128
    h_len = 32
    msg = f"refresh_{int(ts_ms)}".encode("utf-8")
    if len(msg) > k - 2 * h_len - 2:
        raise ValueError("correspond message too long for RSA-1024 OAEP")
    l_hash = hashlib.sha256(b"").digest()
    ps = b"\x00" * (k - len(msg) - 2 * h_len - 2)
    db = l_hash + ps + b"\x01" + msg
    seed = _seed if _seed is not None else os.urandom(h_len)
    if len(seed) != h_len:
        raise ValueError("OAEP seed must be 32 bytes")
    db_mask = _mgf1_sha256(seed, k - h_len - 1)
    masked_db = bytes(a ^ b for a, b in zip(db, db_mask))
    seed_mask = _mgf1_sha256(masked_db, h_len)
    masked_seed = bytes(a ^ b for a, b in zip(seed, seed_mask))
    em = b"\x00" + masked_seed + masked_db
    m_int = int.from_bytes(em, "big")
    c_int = pow(m_int, _REFRESH_PUBKEY_E, _REFRESH_PUBKEY_N)
    return c_int.to_bytes(k, "big").hex()


def _fill_fingerprint(opener, cred: dict, log_fn=None):
    if not cred.get("buvid3") or not cred.get("buvid4"):
        try:
            spi = _api_get(opener, SPI_URL, timeout=10)
            spi_data = (spi or {}).get("data") or {}
            b3 = str(spi_data.get("b_3") or "").strip()
            b4 = str(spi_data.get("b_4") or "").strip()
            if b3 and not b3.endswith("infoc"):
                b3 += "infoc"
            if b3 and not cred.get("buvid3"):
                cred["buvid3"] = b3
            if b4 and not cred.get("buvid4"):
                cred["buvid4"] = b4
        except Exception:
            if log_fn:
                log_fn("[提示] 暂未获取到设备指纹 buvid3/buvid4，后续请求将自动兜底补齐")
    if (cred.get("buvid3") or cred.get("buvid4")) and not cred.get("b_nut"):
        cred["b_nut"] = str(int(time.time()))


def default_qr_path(qrcode_key: str) -> Path:
    prefix = (qrcode_key or "qr")[:8]
    return Path(tempfile.gettempdir()) / f"bili_login_qr_{prefix}.png"


def _unlink_quiet(path):
    if not path:
        return
    try:
        p = Path(path)
        if p.exists():
            p.unlink()
    except OSError:
        pass


def _print_ascii_qr(url: str, stream):
    import qrcode
    qr = qrcode.QRCode(border=2)
    qr.add_data(url)
    qr.make(fit=True)
    buf = io.StringIO()
    qr.print_ascii(out=buf, invert=True)
    text = buf.getvalue()
    try:
        stream.write(text)
        stream.flush()
    except UnicodeEncodeError:
        # Fallback for Windows GBK consoles that cannot encode Unicode block chars
        ascii_only = (
            text.replace("█", "#")
            .replace("▀", "^")
            .replace("▄", ".")
            .encode("ascii", errors="replace")
            .decode("ascii")
        )
        stream.write(ascii_only)
        stream.flush()


def generate_qr(qr_out=None, render_ascii=False, log_stream=None):
    """Call Bilibili QR generate endpoint and render QR PNG."""
    _, opener = _make_opener()
    gen = _api_get(opener, f"{PASSPORT_BASE}/generate?source=main-fe-header")
    if not isinstance(gen, dict) or gen.get("code") != 0:
        msg = (gen or {}).get("message") if isinstance(gen, dict) else "invalid response"
        raise RuntimeError(f"获取 B 站登录二维码失败: {msg}")

    data = gen.get("data") or {}
    qr_url = str(data.get("url") or "").strip()
    qrcode_key = str(data.get("qrcode_key") or "").strip()
    if not qr_url or not qrcode_key:
        raise RuntimeError("B 站二维码接口返回缺少 url 或 qrcode_key")

    target = Path(qr_out).expanduser() if qr_out else default_qr_path(qrcode_key)
    saved_qr = None
    qr_hint = ""
    try:
        import qrcode
        target.parent.mkdir(parents=True, exist_ok=True)
        img = qrcode.make(qr_url, box_size=10, border=2)
        img.save(str(target))
        saved_qr = str(target)
        if render_ascii and log_stream is not None:
            _print_ascii_qr(qr_url, log_stream)
    except ImportError:
        qr_hint = "未安装 qrcode 或 Pillow（请执行 python -m pip install -r requirements.txt），或使用已有环境后重试"

    return {
        "qrcode_key": qrcode_key,
        "qr_url": qr_url,
        "qr_path": saved_qr,
        "hint": qr_hint,
        "expires_in": 180,
    }


def _verify_nav(cookie_str: str):
    if not cookie_str:
        return {"logged_in": False, "uname": "", "mid": None}
    _, opener = _make_opener()
    nav = _api_get(opener, NAV_URL, headers={"Cookie": cookie_str})
    data = (nav or {}).get("data") or {}
    logged = bool(isinstance(nav, dict) and nav.get("code") == 0 and data.get("isLogin"))
    return {
        "logged_in": logged,
        "uname": str(data.get("uname") or "") if logged else "",
        "mid": data.get("mid") if logged else None,
    }


def save_credential(cred: dict, cred_path: Path):
    """Backup existing credential to .bak and atomically write new credential JSON."""
    cred_path = Path(cred_path).expanduser()
    cred_path.parent.mkdir(parents=True, exist_ok=True)
    if cred_path.exists() and cred_path.stat().st_size > 0:
        bak_path = Path(str(cred_path) + ".bak")
        try:
            shutil.copy2(cred_path, bak_path)
        except OSError:
            pass
    bc.atomic_write(cred_path, json.dumps(cred, ensure_ascii=False, indent=2))
    if os.name != "nt":
        try:
            os.chmod(cred_path, 0o600)
        except OSError:
            pass


def _diagnose_subtitle_probe(cookie_str: str) -> dict:
    eff_cookie = bc.ensure_anon_cookie(cookie_str)
    t0 = time.time()
    try:
        pop = bc.api(POPULAR_URL, cookie=eff_cookie, retries=1, timeout=12)
        items = ((pop or {}).get("data") or {}).get("list") or []
        target = next((x for x in items if isinstance(x, dict) and x.get("bvid") and x.get("cid")), None)
        if not target:
            return {"status": "error", "error": "未能从热门列表获取到测试视频", "elapsed_ms": int((time.time() - t0) * 1000)}
        bvid = target["bvid"]
        cid = target["cid"]
        pv = bc.wbi_api("https://api.bilibili.com/x/player/wbi/v2", {"bvid": bvid, "cid": cid}, cookie=eff_cookie, retries=0, timeout=12)
        elapsed_ms = int((time.time() - t0) * 1000)
        if isinstance(pv, dict) and (pv.get("_risk_controlled") or pv.get("code") == -352):
            return {"status": "risk_controlled", "code": -352, "bvid": bvid, "elapsed_ms": elapsed_ms}
        if isinstance(pv, dict) and pv.get("code") == 0:
            subs = ((pv.get("data") or {}).get("subtitle") or {}).get("subtitles") or []
            return {"status": "ok", "code": 0, "bvid": bvid, "has_subtitles": bool(subs), "elapsed_ms": elapsed_ms}
        code = (pv or {}).get("code") if isinstance(pv, dict) else None
        return {"status": "error", "code": code, "bvid": bvid, "elapsed_ms": elapsed_ms}
    except Exception as e:
        return {"status": "error", "error": str(e)[:150], "elapsed_ms": int((time.time() - t0) * 1000)}


def _build_diagnosis(cred: dict, cookie_str: str, logged_in: bool) -> dict:
    b3 = str((cred or {}).get("buvid3") or "")
    if not b3 and cookie_str:
        m3 = re.search(r"(?:^|;\s*)buvid3=([^;\s]+)", cookie_str)
        b3 = m3.group(1) if m3 else ""
    b4 = str((cred or {}).get("buvid4") or "")
    if not b4 and cookie_str:
        m4 = re.search(r"(?:^|;\s*)buvid4=([^;\s]+)", cookie_str)
        b4 = m4.group(1) if m4 else ""
    bnut = str((cred or {}).get("b_nut") or "")
    if not bnut and cookie_str:
        mn = re.search(r"(?:^|;\s*)b_nut=([^;\s]+)", cookie_str)
        bnut = mn.group(1) if mn else ""

    jct = str((cred or {}).get("bili_jct") or "")
    if not jct and cookie_str:
        mj = re.search(r"(?:^|;\s*)bili_jct=([^;\s]+)", cookie_str)
        jct = mj.group(1) if mj else ""

    refresh_needed = None
    if logged_in and jct:
        try:
            _, opener = _make_opener()
            ci = _api_get(
                opener,
                f"{COOKIE_INFO_URL}?csrf={urllib.parse.quote(jct)}",
                headers={"Cookie": cookie_str},
                timeout=10,
            )
            if isinstance(ci, dict) and ci.get("code") == 0:
                refresh_needed = bool((ci.get("data") or {}).get("refresh"))
        except Exception:
            refresh_needed = None

    return {
        "fingerprint": {
            "has_buvid3": bool(b3),
            "buvid3_infoc": bool(b3 and b3.endswith("infoc")),
            "has_buvid4": bool(b4),
            "has_b_nut": bool(bnut),
            "has_refresh_token": bool((cred or {}).get("ac_time_value")),
        },
        "refresh_needed": refresh_needed,
        "subtitle_probe": _diagnose_subtitle_probe(cookie_str),
    }


def check_login(cred_path=None, diagnose: bool = False):
    target = Path(cred_path).expanduser() if cred_path else bc.default_cred_path()
    cred_dict, cookie_str = bc.load_cred_optional(target)
    if not cookie_str:
        res = {
            "ok": True,
            "mode": "check",
            "status": "not_logged_in",
            "logged_in": False,
            "uname": "",
            "mid": None,
            "cred_path": str(target),
        }
        if diagnose:
            res["diagnosis"] = _build_diagnosis(cred_dict, "", False)
        return res
    try:
        info = _verify_nav(cookie_str)
    except Exception as e:
        res = {
            "ok": False,
            "mode": "check",
            "status": "error",
            "logged_in": False,
            "cred_path": str(target),
            "error": str(e)[:200],
        }
        if diagnose:
            res["diagnosis"] = _build_diagnosis(cred_dict, cookie_str, False)
        return res
    if info["logged_in"]:
        res = {
            "ok": True,
            "mode": "check",
            "status": "ok",
            "logged_in": True,
            "uname": info["uname"],
            "mid": info["mid"],
            "cred_path": str(target),
        }
        if diagnose:
            res["diagnosis"] = _build_diagnosis(cred_dict, cookie_str, True)
        return res
    res = {
        "ok": True,
        "mode": "check",
        "status": "expired",
        "logged_in": False,
        "uname": "",
        "mid": None,
        "cred_path": str(target),
        "hint": "凭证已失效，请重新运行 python scripts/bili_login.py 扫码登录",
    }
    if diagnose:
        res["diagnosis"] = _build_diagnosis(cred_dict, cookie_str, False)
    return res


def refresh_login(cred_path=None, force: bool = False, timeout: int = 15):
    """Refresh Bilibili web cookies via official correspondPath + refresh_token flow (stdlib only)."""
    target = Path(cred_path).expanduser() if cred_path else bc.default_cred_path()
    if not target.exists():
        return 1, {
            "ok": False,
            "mode": "refresh",
            "status": "not_logged_in",
            "cred_path": str(target),
            "error": "当前未登录或凭证文件不存在",
        }
    try:
        cred = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(cred, dict):
            cred = {}
    except Exception as e:
        return 1, {
            "ok": False,
            "mode": "refresh",
            "status": "invalid_cred",
            "cred_path": str(target),
            "error": f"凭证文件解析失败: {str(e)[:120]}",
        }

    if not cred.get("sessdata"):
        return 1, {
            "ok": False,
            "mode": "refresh",
            "status": "not_logged_in",
            "cred_path": str(target),
            "error": "当前凭证缺少 SESSDATA，请先扫码登录",
        }

    csrf = str(cred.get("bili_jct") or "").strip()
    old_token = str(cred.get("ac_time_value") or "").strip()
    if not csrf or not old_token:
        return 1, {
            "ok": False,
            "mode": "refresh",
            "status": "missing_token",
            "cred_path": str(target),
            "error": "当前凭证缺少 bili_jct 或 ac_time_value，无法续期，请重新扫码",
        }

    jar, opener = _make_opener()
    _seed_jar(jar, cred)

    info = _api_get(opener, f"{COOKIE_INFO_URL}?csrf={urllib.parse.quote(csrf)}", timeout=timeout)
    if not isinstance(info, dict):
        return 1, {
            "ok": False,
            "mode": "refresh",
            "status": "failed",
            "cred_path": str(target),
            "error": "检查续期状态失败：接口返回异常",
        }
    if info.get("code") == -101 and not force:
        return 2, {
            "ok": False,
            "mode": "refresh",
            "status": "expired",
            "cred_path": str(target),
            "error": "登录态已失效，请重新运行 python scripts/bili_login.py 扫码",
        }

    data = info.get("data") or {}
    if info.get("code") == 0 and not data.get("refresh") and not force:
        return 0, {
            "ok": True,
            "mode": "refresh",
            "status": "not_needed",
            "refreshed": False,
            "cred_path": str(target),
        }

    ts = int(data.get("timestamp") or time.time() * 1000)
    cpath = _correspond_path(ts)
    html_text = _api_text(opener, CORRESPOND_URL_TMPL.format(path=cpath), timeout=timeout)
    m = re.search(r'<div[^>]*id=["\']1-name["\'][^>]*>([^<]+)</div>', html_text)
    if not m:
        return 1, {
            "ok": False,
            "mode": "refresh",
            "status": "no_refresh_csrf",
            "cred_path": str(target),
            "error": "未能获取 refresh_csrf，请重新扫码",
        }
    refresh_csrf = m.group(1).strip()

    r = _api_post_form(
        opener,
        COOKIE_REFRESH_URL,
        {
            "csrf": csrf,
            "refresh_csrf": refresh_csrf,
            "source": "main_web",
            "refresh_token": old_token,
        },
        timeout=timeout,
    )
    if not isinstance(r, dict) or r.get("code") != 0:
        code = r.get("code") if isinstance(r, dict) else None
        msg = r.get("message") if isinstance(r, dict) else "invalid response"
        return 1, {
            "ok": False,
            "mode": "refresh",
            "status": "failed",
            "cred_path": str(target),
            "error": f"续期失败 ({code}): {str(msg)[:120]}",
        }

    cookies = {c.name: c.value for c in jar}
    new_token = str(((r.get("data") or {}).get("refresh_token")) or old_token)
    new_cred = {
        "sessdata": cookies.get("SESSDATA") or cred.get("sessdata", ""),
        "bili_jct": cookies.get("bili_jct") or cred.get("bili_jct", ""),
        "ac_time_value": cookies.get("ac_time_value", "") or new_token,
        "buvid3": cookies.get("buvid3") or cred.get("buvid3", ""),
        "buvid4": cookies.get("buvid4") or cred.get("buvid4", ""),
        "b_nut": cookies.get("b_nut") or cred.get("b_nut", ""),
        "dedeuserid": cookies.get("DedeUserID") or cred.get("dedeuserid", ""),
        "saved_at": cred.get("saved_at") or time.strftime("%Y-%m-%d %H:%M:%S"),
        "refreshed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    _fill_fingerprint(opener, new_cred)
    save_credential(new_cred, target)

    try:
        _api_post_form(
            opener,
            COOKIE_CONFIRM_URL,
            {"csrf": new_cred["bili_jct"], "refresh_token": old_token},
            timeout=timeout,
        )
    except Exception:
        pass

    try:
        nav_info = _verify_nav(bc._cookie_from_dict(new_cred))
    except Exception:
        nav_info = {"logged_in": True, "uname": "", "mid": new_cred.get("dedeuserid") or None}

    return 0, {
        "ok": True,
        "mode": "refresh",
        "status": "ok",
        "refreshed": True,
        "logged_in": bool(nav_info.get("logged_in", True)),
        "uname": nav_info.get("uname") or "",
        "mid": nav_info.get("mid"),
        "cred_path": str(target),
    }


def maybe_auto_refresh(cred_path=None, min_interval_sec: int = 86400, log_fn=None) -> bool:
    """Silently check & refresh credential at most once per min_interval_sec; never breaks video runs."""
    if os.environ.get("BILIBILI_COOKIE", "").strip():
        return False
    no_auto = os.environ.get("VIDEO_DIGEST_NO_AUTO_REFRESH", "").strip().lower()
    if no_auto and no_auto not in ("0", "false", "no"):
        return False

    target = Path(cred_path).expanduser() if cred_path else bc.default_cred_path()
    if not target.exists():
        return False

    marker = Path(str(target) + ".refresh_checked")
    now = time.time()
    try:
        if marker.exists() and (now - marker.stat().st_mtime) < min_interval_sec:
            return False
    except OSError:
        pass

    lock_path = Path(str(target) + ".refresh.lock")
    try:
        with bc.FileLock(lock_path) as locked:
            if not locked:
                return False
            try:
                if marker.exists() and (time.time() - marker.stat().st_mtime) < min_interval_sec:
                    return False
                cred = json.loads(target.read_text(encoding="utf-8"))
                if not isinstance(cred, dict) or not cred.get("sessdata") or not cred.get("bili_jct") or not cred.get("ac_time_value"):
                    return False
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.write_text(str(int(time.time())), encoding="utf-8")
            except Exception:
                return False

            rc, res = refresh_login(cred_path=target, force=False, timeout=10)
            if rc == 0 and res.get("refreshed"):
                msg = "[B站凭证] 已自动续期登录态（免重新扫码）"
                if log_fn:
                    log_fn(msg)
                else:
                    print(msg, file=sys.stderr)
                return True
    except Exception:
        pass
    return False


def poll_login(
    qrcode_key: str,
    wait_sec: int = 120,
    cred_path=None,
    qr_path=None,
    keep_qr: bool = False,
    log_fn=None,
):
    """Poll Bilibili QR status until logged in (0), expired (86038), or timeout."""
    def _log(msg):
        if log_fn:
            log_fn(msg)

    target = Path(cred_path).expanduser() if cred_path else bc.default_cred_path()
    cleanup_target = Path(qr_path).expanduser() if qr_path else default_qr_path(qrcode_key)
    jar, opener = _make_opener()

    deadline = time.time() + max(0, int(wait_sec))
    last_code = None
    refresh_token = ""

    while True:
        res = _api_get(opener, f"{PASSPORT_BASE}/poll?qrcode_key={qrcode_key}")
        data = (res or {}).get("data") or {}
        code = data.get("code")

        if code == 0:
            refresh_token = str(data.get("refresh_token") or "")
            cookies = {c.name: c.value for c in jar}
            cred = {
                "sessdata": cookies.get("SESSDATA", ""),
                "bili_jct": cookies.get("bili_jct", ""),
                "ac_time_value": cookies.get("ac_time_value", "") or refresh_token,
                "buvid3": cookies.get("buvid3", ""),
                "buvid4": cookies.get("buvid4", ""),
                "b_nut": cookies.get("b_nut", ""),
                "dedeuserid": cookies.get("DedeUserID", ""),
                "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            if not cred["sessdata"]:
                return 4, {
                    "ok": False,
                    "mode": "poll",
                    "status": "missing_cookie",
                    "error": "扫码确认成功但响应未包含有效会话 Cookie",
                }
            _fill_fingerprint(opener, cred, log_fn=_log)
            save_credential(cred, target)
            if not keep_qr:
                _unlink_quiet(cleanup_target)

            cookie_str = bc._cookie_from_dict(cred)
            try:
                nav_info = _verify_nav(cookie_str)
            except Exception:
                nav_info = {"logged_in": True, "uname": "", "mid": cred.get("dedeuserid") or None}

            return 0, {
                "ok": True,
                "mode": "poll",
                "status": "ok",
                "logged_in": bool(nav_info.get("logged_in", True)),
                "uname": nav_info.get("uname") or "",
                "mid": nav_info.get("mid"),
                "cred_path": str(target),
            }

        if code == 86038:
            if not keep_qr:
                _unlink_quiet(cleanup_target)
            return 2, {
                "ok": False,
                "mode": "poll",
                "status": "expired",
                "error": "二维码已过期，请重新生成",
            }

        if code != last_code:
            _log(f"[扫码] 状态 {code}: {data.get('message') or '等待扫码'}")
            last_code = code

        if time.time() >= deadline:
            return 3, {
                "ok": False,
                "mode": "poll",
                "status": "timeout",
                "last_code": last_code,
                "error": "等待扫码确认超时",
            }
        time.sleep(2)


def main():
    ap = argparse.ArgumentParser(description="B站官方扫码登录（生成二维码并安全落盘凭证）")
    ap.add_argument("--check", action="store_true", help="检查当前 B 站登录状态")
    ap.add_argument("--diagnose", action="store_true", help="配合 --check 进行指纹完整度、续期建议与字幕接口探测")
    ap.add_argument("--refresh", action="store_true", help="按 B 站官方协议续期本地 Cookie（免重新扫码）")
    ap.add_argument("--force", action="store_true", help="配合 --refresh 强制执行一次续期")
    ap.add_argument("--start", action="store_true", help="仅生成二维码并立即返回 qrcode_key 与 qr_path（适合 Agent）")
    ap.add_argument("--poll", metavar="QRCODE_KEY", help="轮询指定 qrcode_key 的扫码结果并落盘凭证")
    ap.add_argument("--wait", type=int, default=None, help="轮询等待秒数（--poll 默认 120，交互模式默认 180）")
    ap.add_argument("--qr-out", default=None, help="指定生成二维码 PNG 保存路径")
    ap.add_argument("--qr-path", default=None, help="--poll 时传入临时二维码路径以便成功后自动清理")
    ap.add_argument("--cred-out", default=None, help="指定凭证保存路径（默认 ~/.bilibili-cli/credential.json）")
    ap.add_argument("--keep-qr", action="store_true", help="登录成功或过期后保留临时二维码图片")
    ap.add_argument("--ascii", action="store_true", help="强制输出终端 ASCII 二维码（配合 --start --json 时输出到 stderr）")
    ap.add_argument("--json", action="store_true", help="以 JSON 输出到 stdout（人类日志走 stderr）")
    a = ap.parse_args()

    log_stream = sys.stderr if a.json else sys.stdout

    def _log(msg):
        bc.safe_print(msg, stream=log_stream, flush=True)

    def _emit(payload):
        if a.json:
            print(json.dumps(payload, ensure_ascii=False))

    try:
        if a.check:
            res = check_login(a.cred_out, diagnose=bool(a.diagnose))
            if a.json:
                _emit(res)
            else:
                if res.get("logged_in"):
                    _log(f"已登录 B 站：{res.get('uname')} (mid={res.get('mid')}) | 凭证: {res.get('cred_path')}")
                elif res.get("status") == "expired":
                    _log(f"B 站登录凭证已失效，请重新运行 python scripts/bili_login.py 扫码登录（凭证路径: {res.get('cred_path')}）")
                elif res.get("ok"):
                    _log(f"当前未登录 B 站（凭证路径: {res.get('cred_path')}）")
                else:
                    _log(f"登录状态检查失败: {res.get('error')}")
                if res.get("diagnosis"):
                    diag = res["diagnosis"]
                    fp = diag.get("fingerprint") or {}
                    probe = diag.get("subtitle_probe") or {}
                    _log(
                        "诊断：buvid3=%s(infoc=%s) buvid4=%s b_nut=%s refresh_token=%s | 需续期=%s | 字幕探测=%s(code=%s, bvid=%s, %sms)"
                        % (
                            fp.get("has_buvid3"),
                            fp.get("buvid3_infoc"),
                            fp.get("has_buvid4"),
                            fp.get("has_b_nut"),
                            fp.get("has_refresh_token"),
                            diag.get("refresh_needed"),
                            probe.get("status"),
                            probe.get("code"),
                            probe.get("bvid"),
                            probe.get("elapsed_ms"),
                        )
                    )
            return 0 if res.get("ok") else 1

        if a.refresh:
            rc, res = refresh_login(a.cred_out, force=bool(a.force))
            if a.json:
                _emit(res)
            else:
                if rc == 0 and res.get("refreshed"):
                    _log(f"续期成功：{res.get('uname')} (mid={res.get('mid')}) -> {res.get('cred_path')}")
                elif rc == 0:
                    _log(f"当前凭证无需续期（{res.get('cred_path')}）")
                else:
                    _log(f"续期未完成 ({res.get('status')}): {res.get('error')}")
            return rc

        if a.start:
            qr = generate_qr(qr_out=a.qr_out, render_ascii=(not a.json) or bool(a.ascii), log_stream=log_stream)
            payload = {"ok": True, "mode": "start", **qr}
            if a.json:
                _emit(payload)
            else:
                if qr.get("qr_path"):
                    _log(f"QR_READY {qr['qr_path']}")
                _log(f"QRCODE_KEY {qr['qrcode_key']}")
                if qr.get("hint"):
                    _log(f"[提示] {qr['hint']}")
            return 0

        if a.poll:
            wait_sec = 120 if a.wait is None else a.wait
            rc, res = poll_login(
                a.poll,
                wait_sec=wait_sec,
                cred_path=a.cred_out,
                qr_path=a.qr_path,
                keep_qr=bool(a.keep_qr),
                log_fn=_log,
            )
            if a.json:
                _emit(res)
            else:
                if rc == 0:
                    _log(f"登录成功：{res.get('uname')} (mid={res.get('mid')}) -> {res.get('cred_path')}")
                else:
                    _log(f"登录未完成 ({res.get('status')}): {res.get('error')}")
            return rc

        # Default interactive mode: generate + show ASCII/PNG + poll
        qr = generate_qr(qr_out=a.qr_out, render_ascii=(not a.json) or bool(a.ascii), log_stream=log_stream)
        if qr.get("qr_path"):
            _log(f"QR_READY {qr['qr_path']}")
        if qr.get("hint"):
            _log(f"[提示] {qr['hint']}")
        _log("请使用 B 站手机 App 扫描上方二维码并在手机上确认登录...")
        wait_sec = 180 if a.wait is None else a.wait
        try:
            rc, res = poll_login(
                qr["qrcode_key"],
                wait_sec=wait_sec,
                cred_path=a.cred_out,
                qr_path=qr.get("qr_path"),
                keep_qr=bool(a.keep_qr),
                log_fn=_log,
            )
        finally:
            if not a.keep_qr:
                _unlink_quiet(qr.get("qr_path"))
        if a.json:
            _emit(res)
        elif rc == 0:
            _log(f"登录成功：{res.get('uname')} (mid={res.get('mid')}) -> {res.get('cred_path')}")
        else:
            _log(f"登录未完成 ({res.get('status')}): {res.get('error')}")
        return rc
    except Exception as e:
        if a.json:
            _emit({"ok": False, "error": str(e)[:250]})
        else:
            print(f"[失败] {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
