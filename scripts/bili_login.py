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
import http.cookiejar
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bili_common as bc

PASSPORT_BASE = "https://passport.bilibili.com/x/passport-login/web/qrcode"
NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
SPI_URL = "https://api.bilibili.com/x/frontend/finger/spi"


def _make_opener(jar=None):
    if jar is None:
        jar = http.cookiejar.CookieJar()
    return jar, urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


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
        raw = r.read().decode("utf-8", errors="replace")
    return json.loads(raw)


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


def check_login(cred_path=None):
    target = Path(cred_path).expanduser() if cred_path else bc.default_cred_path()
    _, cookie_str = bc.load_cred_optional(target)
    if not cookie_str:
        return {
            "ok": True,
            "mode": "check",
            "status": "not_logged_in",
            "logged_in": False,
            "uname": "",
            "mid": None,
            "cred_path": str(target),
        }
    try:
        info = _verify_nav(cookie_str)
    except Exception as e:
        return {
            "ok": False,
            "mode": "check",
            "status": "error",
            "logged_in": False,
            "cred_path": str(target),
            "error": str(e)[:200],
        }
    if info["logged_in"]:
        return {
            "ok": True,
            "mode": "check",
            "status": "ok",
            "logged_in": True,
            "uname": info["uname"],
            "mid": info["mid"],
            "cred_path": str(target),
        }
    return {
        "ok": True,
        "mode": "check",
        "status": "expired",
        "logged_in": False,
        "uname": "",
        "mid": None,
        "cred_path": str(target),
        "hint": "凭证已失效，请重新运行 python scripts/bili_login.py 扫码登录",
    }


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
                    _log("[提示] 暂未获取到设备指纹 buvid3/buvid4，后续请求将自动兜底补齐")
            if (cred.get("buvid3") or cred.get("buvid4")) and not cred.get("b_nut"):
                cred["b_nut"] = str(int(time.time()))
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
        print(msg, file=log_stream, flush=True)

    def _emit(payload):
        if a.json:
            print(json.dumps(payload, ensure_ascii=False))

    try:
        if a.check:
            res = check_login(a.cred_out)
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
            return 0 if res.get("ok") else 1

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
