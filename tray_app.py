import ctypes
from ctypes import wintypes
import logging
import os
import subprocess
import sys
import threading
import time
import traceback
import winreg

import pystray
import webview
from PIL import Image, ImageDraw

import switcher_core as core
import wincred

wincred.patch_core(core)

IS_FROZEN = getattr(sys, "frozen", False)
BUNDLE_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.dirname(sys.executable) if IS_FROZEN else os.path.dirname(os.path.abspath(__file__))
HERE = APP_DIR
APP_NAME = "AntigravityTraySwitcher"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
CSS_WIDTH = 360

# Portable accounts folder support: if 'accounts/manifest.json' sits next to the exe, use it directly
_PORTABLE_ACCOUNTS = os.path.join(APP_DIR, "accounts")
if os.path.exists(os.path.join(_PORTABLE_ACCOUNTS, "manifest.json")):
    core.ACCOUNTS_DIR = _PORTABLE_ACCOUNTS
    core.MANIFEST_PATH = os.path.join(_PORTABLE_ACCOUNTS, "manifest.json")


def resolve_token_file(info: dict):
    """Resolve token_file even if manifest.json was copied from another machine/username."""
    tf = (info or {}).get("token_file") or ""
    if tf and os.path.exists(tf):
        return tf
    if tf:
        cand = os.path.join(core.ACCOUNTS_DIR, os.path.basename(tf))
        if os.path.exists(cand):
            return cand
    return None


def _extract_refresh_token(tok: str) -> str:
    """Extract the stable OAuth refresh_token from a saved or live credential blob."""
    if not tok:
        return ""
    import base64
    import json

    try:
        raw = base64.b64decode(tok[len(wincred.PREFIX):]).decode("utf-8") if tok.startswith(wincred.PREFIX) else tok
        data = json.loads(raw)
        if not isinstance(data, dict):
            return ""
        inner = data.get("token")
        if isinstance(inner, dict) and inner.get("refresh_token"):
            return str(inner["refresh_token"])
        return str(data.get("refresh_token") or "")
    except Exception:
        return ""


_LIVE_EMAIL_CACHE = {}
_FAILED_AT_CACHE = set()


def _resolve_live_email(current_tok: str, current_rt: str) -> str:
    """Resolve email for the live credential offline via id_token_email first, then cached userinfo."""
    if not current_tok:
        return ""
    if current_rt and current_rt in _LIVE_EMAIL_CACHE:
        return _LIVE_EMAIL_CACHE[current_rt]
    import base64
    import json
    import urllib.request

    try:
        raw = (
            base64.b64decode(current_tok[len(wincred.PREFIX):]).decode("utf-8")
            if current_tok.startswith(wincred.PREFIX)
            else current_tok
        )
        data = json.loads(raw) or {}
        if isinstance(data, dict):
            embedded = (data.get("id_token_email") or data.get("email") or "").strip().lower()
            if embedded and "@" in embedded:
                if current_rt:
                    _LIVE_EMAIL_CACHE[current_rt] = embedded
                return embedded
            at = (data.get("token") or {}).get("access_token")
            if at and at not in _FAILED_AT_CACHE:
                try:
                    req = urllib.request.Request(
                        "https://www.googleapis.com/oauth2/v3/userinfo",
                        headers={"Authorization": f"Bearer {at}"},
                    )
                    with urllib.request.urlopen(req, timeout=2.5) as r:
                        em = (json.loads(r.read().decode("utf-8")).get("email") or "").strip().lower()
                        if em:
                            if current_rt:
                                _LIVE_EMAIL_CACHE[current_rt] = em
                            return em
                except Exception:
                    if len(_FAILED_AT_CACHE) > 64:
                        _FAILED_AT_CACHE.clear()
                    _FAILED_AT_CACHE.add(at)
    except Exception:
        pass
    return ""


def _oauth_browser_login(timeout_sec: int = 180):
    """Authenticate a Google account in the default browser using core.OAUTH_CLIENT_ID
    so retrieveUserQuotaSummary returns true Gemini Weekly & 5h buckets."""
    import base64
    from datetime import datetime, timedelta, timezone
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import json
    import secrets
    import urllib.parse
    import urllib.request
    import webbrowser

    state = secrets.token_urlsafe(16)
    result = {"code": None, "error": None}

    class _CallbackHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/oauth-callback":
                self.send_response(404)
                self.end_headers()
                return
            qs = urllib.parse.parse_qs(parsed.query)
            if (qs.get("state") or [""])[0] != state:
                result["error"] = "OAuth state mismatch"
            elif "error" in qs:
                result["error"] = (qs.get("error") or ["OAuth error"])[0]
            else:
                result["code"] = (qs.get("code") or [None])[0]
            ok_html = (
                "<html><body style='font-family:sans-serif;background:#18181b;color:#f4f4f5;"
                "display:flex;align-items:center;justify-content:center;height:100vh;margin:0'>"
                "<div style='text-align:center'><h2>Antigravity Switcher</h2>"
                "<p>Login completed. You can close this tab now.</p></div></body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(ok_html)))
            self.end_headers()
            self.wfile.write(ok_html)

    server = HTTPServer(("127.0.0.1", 0), _CallbackHandler)
    server.timeout = 1.0
    port = server.server_address[1]
    redirect_uri = f"http://127.0.0.1:{port}/oauth-callback"
    scopes = (
        "email profile openid "
        "https://www.googleapis.com/auth/aicode "
        "https://www.googleapis.com/auth/cclog "
        "https://www.googleapis.com/auth/cloud-platform "
        "https://www.googleapis.com/auth/experimentsandconfigs "
        "https://www.googleapis.com/auth/userinfo.email "
        "https://www.googleapis.com/auth/userinfo.profile"
    )
    auth_url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(
        {
            "client_id": core.OAUTH_CLIENT_ID,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": scopes,
            "access_type": "offline",
            "prompt": "select_account consent",
            "state": state,
        }
    )

    webbrowser.open(auth_url)
    deadline = time.time() + timeout_sec
    try:
        while time.time() < deadline and not result["code"] and not result["error"]:
            server.handle_request()
    finally:
        server.server_close()

    if result["error"]:
        return None, None, f"OAuth error: {result['error']}"
    if not result["code"]:
        return None, None, "Timed out waiting for browser login"

    token_params = urllib.parse.urlencode(
        {
            "client_id": core.OAUTH_CLIENT_ID,
            "client_secret": core.OAUTH_CLIENT_SECRET,
            "code": result["code"],
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        }
    ).encode("utf-8")
    req_tok = urllib.request.Request("https://oauth2.googleapis.com/token", data=token_params)
    with urllib.request.urlopen(req_tok, timeout=10) as resp:
        tok_resp = json.loads(resp.read().decode("utf-8"))

    access_token = tok_resp.get("access_token")
    refresh_token = tok_resp.get("refresh_token")
    expires_in = int(tok_resp.get("expires_in") or 3600)
    if not access_token or not refresh_token:
        return None, None, "Missing access_token or refresh_token from Google"

    req_user = urllib.request.Request(
        "https://www.googleapis.com/oauth2/v3/userinfo",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    with urllib.request.urlopen(req_user, timeout=8) as resp_u:
        email = (json.loads(resp_u.read().decode("utf-8")).get("email") or "").strip()
    if not email:
        return None, None, "Could not retrieve account email"

    expiry_iso = (datetime.now(timezone.utc) + timedelta(seconds=expires_in)).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = {
        "token": {
            "access_token": access_token,
            "token_type": tok_resp.get("token_type") or "Bearer",
            "refresh_token": refresh_token,
            "expiry": expiry_iso,
        },
        "id_token_email": email,
        "auth_method": "consumer",
        "writer_id": "antigravity-switcher",
    }
    encoded = wincred.PREFIX + base64.b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode("ascii")
    return email, encoded, ""


def _setup_logging():
    for candidate in (os.path.join(APP_DIR, "tray.log"), os.path.join(os.environ.get("TEMP", "."), "antigravity_tray.log")):
        try:
            logging.basicConfig(
                filename=candidate,
                level=logging.INFO,
                format="%(asctime)s %(threadName)s %(message)s",
                encoding="utf-8",
            )
            return candidate
        except OSError:
            continue
    return None


LOG = _setup_logging()
sys.excepthook = lambda t, v, tb: logging.error("UNCAUGHT\n" + "".join(traceback.format_exception(t, v, tb)))
threading.excepthook = lambda a: logging.error("THREAD\n" + "".join(traceback.format_exception(a.exc_type, a.exc_value, a.exc_traceback)))


# ---------- Win32 / DWM / Shell Taskbar Helpers ----------
u32 = ctypes.windll.user32
ole32 = ctypes.windll.ole32
dwmapi = ctypes.windll.dwmapi

GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
SPI_GETWORKAREA = 0x0030
HWND_TOPMOST = ctypes.c_void_p(-1)
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
SWP_FRAMECHANGED = 0x0020
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOZORDER = 0x0004

u32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
u32.GetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int]
u32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
u32.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
u32.SetWindowPos.argtypes = [
    ctypes.c_void_p, ctypes.c_void_p,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
]
u32.SetWindowPos.restype = wintypes.BOOL
u32.GetDpiForWindow.argtypes = [ctypes.c_void_p]
u32.GetDpiForWindow.restype = ctypes.c_uint


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_ulong),
        ("Data2", ctypes.c_ushort),
        ("Data3", ctypes.c_ushort),
        ("Data4", ctypes.c_ubyte * 8),
    ]


CLSID_TaskbarList = GUID(0x56FDF344, 0xFD6D, 0x11D0, (ctypes.c_ubyte * 8)(0x95, 0x8A, 0x00, 0x60, 0x97, 0xC9, 0xA0, 0x90))
IID_ITaskbarList = GUID(0x56FDF342, 0xFD6D, 0x11D0, (ctypes.c_ubyte * 8)(0x95, 0x8A, 0x00, 0x60, 0x97, 0xC9, 0xA0, 0x90))


def delete_taskbar_tab(hwnd: int):
    """Directly instruct Windows Explorer via ITaskbarList::DeleteTab to remove any taskbar icon,
    WITHOUT calling WinForms ShowInTaskbar (which would recreate the HWND and break WebView2)."""
    try:
        ole32.CoInitialize(None)
        ppv = ctypes.c_void_p()
        hr = ole32.CoCreateInstance(
            ctypes.byref(CLSID_TaskbarList), None, 1,  # CLSCTX_INPROC_SERVER
            ctypes.byref(IID_ITaskbarList), ctypes.byref(ppv),
        )
        if hr == 0 and ppv.value:
            vtbl = ctypes.cast(ctypes.cast(ppv, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
            # IUnknown: 0=QueryInterface, 1=AddRef, 2=Release; ITaskbarList: 3=HrInit, 4=AddTab, 5=DeleteTab
            HrInit = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(vtbl[3])
            DeleteTab = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)(vtbl[5])
            Release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtbl[2])
            if HrInit(ppv) == 0:
                DeleteTab(ppv, ctypes.c_void_p(hwnd))
            Release(ppv)
    except Exception as e:
        logging.warning("delete_taskbar_tab error: %s", e)


def apply_popup_chrome(hwnd: int):
    """Apply rounded corners, subtle dark border, tool-window style, and remove taskbar button."""
    if not hwnd:
        return
    # 1. ToolWindow style (hides from Alt+Tab and prevents new taskbar button)
    ex = u32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
    new_ex = (ex | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW
    if new_ex != ex:
        u32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, new_ex)
        u32.SetWindowPos(hwnd, None, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED)

    # 2. Explicitly delete tab from Explorer Taskbar
    delete_taskbar_tab(hwnd)

    # 3. Windows 11 DWM rounded corners (DWMWCP_ROUND = 2) & subtle border (#383333 BGR -> #333338)
    try:
        corner = ctypes.c_int(2)
        dwmapi.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), 33, ctypes.byref(corner), ctypes.sizeof(corner))
        border_color = ctypes.c_int(0x00383333)
        dwmapi.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), 34, ctypes.byref(border_color), ctypes.sizeof(border_color))
    except Exception:
        pass


def _kill_antigravity_windows(timeout_sec: float = 4.0):
    """Terminate Antigravity and language_server and wait until both have fully exited."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    subprocess.run(["taskkill", "/F", "/IM", "Antigravity.exe", "/T"], capture_output=True, creationflags=flags)
    subprocess.run(["taskkill", "/F", "/IM", "language_server.exe", "/T"], capture_output=True, creationflags=flags)
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        out = subprocess.run(
            ["tasklist", "/NH"],
            capture_output=True,
            text=True,
            errors="replace",
            creationflags=flags,
        ).stdout.lower()
        if "antigravity.exe" not in out and "language_server.exe" not in out:
            break
        time.sleep(0.25)
    time.sleep(0.35)


def _launch_antigravity_windows():
    exe = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Antigravity", "Antigravity.exe")
    if os.path.exists(exe):
        subprocess.Popen([exe], close_fds=True)


def restart_antigravity_windows():
    _kill_antigravity_windows()
    _launch_antigravity_windows()


def _refresh_token_blob(tok: str) -> tuple[str, bool]:
    """Refresh the OAuth access_token before writing to Credential Manager so Antigravity
    never boots with a stale/expired access_token and falls back to the login screen."""
    if not tok or not tok.startswith(wincred.PREFIX):
        return tok, False
    import base64
    from datetime import datetime, timedelta, timezone
    import json
    import urllib.parse
    import urllib.request

    try:
        raw = base64.b64decode(tok[len(wincred.PREFIX):]).decode("utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            return tok, False
        t_obj = data.get("token")
        if not isinstance(t_obj, dict) or not t_obj.get("refresh_token"):
            return tok, False

        params = urllib.parse.urlencode(
            {
                "client_id": core.OAUTH_CLIENT_ID,
                "client_secret": core.OAUTH_CLIENT_SECRET,
                "grant_type": "refresh_token",
                "refresh_token": t_obj["refresh_token"],
            }
        ).encode("utf-8")
        req = urllib.request.Request("https://oauth2.googleapis.com/token", data=params)
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        new_at = res.get("access_token")
        if not new_at:
            return tok, False
        expires_in = int(res.get("expires_in") or 3600)
        t_obj["access_token"] = new_at
        t_obj["token_type"] = res.get("token_type") or t_obj.get("token_type") or "Bearer"
        t_obj["expiry"] = (datetime.now(timezone.utc) + timedelta(seconds=expires_in)).strftime("%Y-%m-%dT%H:%M:%SZ")
        data["token"] = t_obj
        # Refresh succeeded with core.OAUTH_CLIENT_ID, so this is a legacy-client token;
        # clear any stale "unified": true flag so Antigravity does not refresh it with the wrong client.
        data.pop("unified", None)
        fresh = wincred.PREFIX + base64.b64encode(json.dumps(data, separators=(",", ":")).encode("utf-8")).decode("ascii")
        return fresh, True
    except Exception as exc:
        logging.warning("[WARN] pre-switch token refresh failed: %s", exc)
        return tok, False


core.restart_antigravity = restart_antigravity_windows


def msgbox(text, title="Antigravity Switcher", yesno=False):
    flags = 0x00040000 | 0x00001000  # TOPMOST | SYSTEMMODAL
    flags |= 0x24 if yesno else 0x40
    return u32.MessageBoxW(0, text, title, flags) == 6 if yesno else None


def startup_cmd():
    if IS_FROZEN:
        return f'"{sys.executable}" --autostart'
    pw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return f'"{pw if os.path.exists(pw) else sys.executable}" "{os.path.join(APP_DIR, "tray_app.py")}" --autostart'


def autostart_enabled():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, APP_NAME)
            return True
    except OSError:
        return False


def tray_image():
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((6, 6, 58, 58), fill="#18181b", outline="#38bdf8", width=4)
    d.ellipse((20, 20, 44, 44), fill="#22c55e")
    return img


def format_reset_short(iso_str: str):
    """Format an ISO-8601 UTC timestamp into a compact countdown like '6d 22h', '3h 53m', or '15m'."""
    if not iso_str:
        return None
    try:
        from datetime import datetime, timezone
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        secs = int((dt - datetime.now(timezone.utc)).total_seconds())
        if secs <= 0:
            return None
        days, rem = divmod(secs, 86400)
        hours, rem = divmod(rem, 3600)
        mins = rem // 60
        if days > 0:
            return f"{days}d {hours}h"
        if hours > 0:
            return f"{hours}h {mins}m"
        return f"{max(1, mins)}m"
    except Exception:
        return None


def _get_antigravity_user_agent() -> str:
    """Build versioned User-Agent (e.g. 'antigravity/hub/2.36.0 windows/amd64') required by
    daily-cloudcode-pa retrieveUserQuotaSummary to include the 'Gemini Models' quota group."""
    import json
    pkg_candidates = [
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Antigravity", "resources", "app", "package.json"),
    ]
    ver = "2.40.0"
    for p in pkg_candidates:
        if os.path.exists(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    ver = json.load(f).get("version") or ver
                break
            except Exception:
                pass
    return f"antigravity/hub/{ver} windows/amd64"


ANTIGRAVITY_UA = _get_antigravity_user_agent()


def fetch_gemini_quota_only(token_str: str, known_email: str = None):
    """Query Antigravity's authoritative quota summary endpoint
    (POST https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary)
    with a versioned User-Agent so the server returns the true 'Gemini Models' Weekly & 5h buckets."""
    import base64
    import json
    import urllib.parse
    import urllib.request

    if not token_str or not token_str.startswith("go-keyring-base64:"):
        return None
    try:
        raw_b64 = token_str.split("go-keyring-base64:", 1)[1]
        data = json.loads(base64.b64decode(raw_b64).decode("utf-8"))
        t_obj = data.get("token", {})
        access_token = t_obj.get("access_token")
        rf = t_obj.get("refresh_token")

        quota_summary = None
        for attempt in range(2):
            try:
                req = urllib.request.Request(
                    "https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary",
                    headers={
                        "Authorization": f"Bearer {access_token}",
                        "Content-Type": "application/json",
                        "User-Agent": ANTIGRAVITY_UA,
                    },
                    data=b"{}",
                )
                with urllib.request.urlopen(req, timeout=4.5) as resp:
                    quota_summary = json.loads(resp.read().decode("utf-8"))
                break
            except Exception:
                if attempt == 0 and rf:
                    try:
                        params = urllib.parse.urlencode({
                            "client_id": core.OAUTH_CLIENT_ID,
                            "client_secret": core.OAUTH_CLIENT_SECRET,
                            "grant_type": "refresh_token",
                            "refresh_token": rf,
                        }).encode("utf-8")
                        req_rf = urllib.request.Request("https://oauth2.googleapis.com/token", data=params)
                        with urllib.request.urlopen(req_rf, timeout=4.5) as r:
                            access_token = json.loads(r.read().decode("utf-8")).get("access_token")
                    except Exception:
                        return None
                else:
                    return None

        if not quota_summary:
            return None

        email = known_email
        if not email or "@" not in email:
            try:
                req_u = urllib.request.Request(
                    "https://www.googleapis.com/oauth2/v3/userinfo",
                    headers={"Authorization": f"Bearer {access_token}"},
                )
                with urllib.request.urlopen(req_u, timeout=2.5) as r:
                    email = json.loads(r.read().decode("utf-8")).get("email") or email
            except Exception:
                pass

        week_pct = None
        h5_pct = None
        week_reset = None
        h5_reset = None

        groups = quota_summary.get("groups", [])
        for grp in groups:
            is_gemini_grp = "gemini" in (grp.get("displayName") or "").lower()
            if not is_gemini_grp:
                continue
            for b in grp.get("buckets", []):
                bid = (b.get("bucketId") or "").lower()
                win = (b.get("window") or b.get("refreshWindowLabel") or "").lower()
                # proto3 JSON omits remainingFraction when it is 0.0 (0% left)
                rem = b.get("remainingFraction", 0.0)
                pct_val = round(float(rem) * 100.0, 1)
                reset_str = format_reset_short(b.get("resetTime"))
                if "week" in bid or win == "weekly":
                    week_pct, week_reset = pct_val, reset_str
                elif "5h" in bid or win == "5h":
                    h5_pct, h5_reset = pct_val, reset_str

        # Fallback 1: accounts returning a single "All Models" group (e.g. unused/free-tier
        # accounts with per-model buckets and no resetTime yet).
        if week_pct is None and h5_pct is None:
            gemini_buckets = []
            for grp in groups:
                for b in grp.get("buckets", []):
                    bid = (b.get("bucketId") or "").lower()
                    if "gemini" in bid:
                        rem = b.get("remainingFraction", 0.0)
                        gemini_buckets.append((float(rem), b.get("resetTime")))
            if gemini_buckets:
                min_frac, min_reset = min(gemini_buckets, key=lambda x: x[0])
                pct_val = round(min_frac * 100.0, 1)
                rstr = format_reset_short(min_reset)
                if pct_val >= 100.0:
                    week_pct, week_reset = 100.0, rstr
                    h5_pct, h5_reset = 100.0, rstr
                else:
                    h5_pct, h5_reset = pct_val, rstr

        # Fallback: when retrieveUserQuotaSummary omits the 'Gemini Models' group (e.g. after
        # server/version routing changes), query fetchAvailableModels for the active Gemini quota.
        if week_pct is None or h5_pct is None:
            try:
                req_m = urllib.request.Request(
                    "https://daily-cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels",
                    headers={
                        "Authorization": f"Bearer {access_token}",
                        "Content-Type": "application/json",
                        "User-Agent": ANTIGRAVITY_UA,
                    },
                    data=b"{}",
                )
                with urllib.request.urlopen(req_m, timeout=4.5) as r:
                    models = json.loads(r.read().decode("utf-8")).get("models", {})
                best = None
                for mid, minfo in models.items():
                    q = minfo.get("quotaInfo") or {}
                    if "gemini" not in mid.lower() or mid.startswith("tab_") or not q.get("resetTime"):
                        continue
                    frac = float(q.get("remainingFraction", 0.0))
                    if best is None or frac < best[0]:
                        best = (frac, q["resetTime"])
                if best is not None:
                    frac, rtime = best
                    pct_val = round(frac * 100.0, 1)
                    rstr = format_reset_short(rtime)
                    from datetime import datetime, timezone
                    try:
                        dt = datetime.fromisoformat(rtime.replace("Z", "+00:00"))
                        left = (dt - datetime.now(timezone.utc)).total_seconds()
                    except Exception:
                        left = 0
                    if pct_val >= 100.0:
                        if week_pct is None:
                            week_pct, week_reset = 100.0, None
                        if h5_pct is None:
                            h5_pct, h5_reset = 100.0, None
                    elif left > 6 * 3600:
                        if week_pct is None:
                            week_pct, week_reset = pct_val, rstr
                    else:
                        if h5_pct is None:
                            h5_pct, h5_reset = pct_val, rstr
            except Exception as e:
                logging.info("fetchAvailableModels fallback failed: %s", e)

        return {
            "email": email,
            "week": week_pct,
            "h5": h5_pct,
            "week_reset": week_reset,
            "h5_reset": h5_reset,
        }
    except Exception as e:
        logging.warning("fetch_gemini_quota_only error: %s", e)
        return None


# ---------- JS <-> Python bridge ----------
class Api:
    def __init__(self):
        self._window = None
        self._icon = None
        self._hwnd = 0
        self._css_height = 290
        self._visible = False
        self._last_blur = 0.0
        self._shown_at = 0.0
        self._ready = threading.Event()
        self._lock = threading.Lock()
        self._switch_lock = threading.Lock()
        self._widget = None
        self._cache = self._load_cache()

    # Last known quota per account, persisted so a restart does not lose it.
    _CACHE_PATH = os.path.join(core.ACCOUNTS_DIR, "tray_quota_cache.json")
    _SETTINGS_PATH = os.path.join(core.ACCOUNTS_DIR, "tray_settings.json")

    def _load_settings(self):
        import json
        try:
            with open(self._SETTINGS_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _save_settings(self, data):
        import json
        try:
            with open(self._SETTINGS_PATH, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            logging.info("save settings failed: %s", e)

    def get_hide_emails(self):
        return bool(self._load_settings().get("hide_emails", False))

    def set_hide_emails(self, enabled):
        s = self._load_settings()
        s["hide_emails"] = bool(enabled)
        self._save_settings(s)
        return bool(s["hide_emails"])

    def get_priority_order(self):
        raw = self._load_settings().get("priority_order")
        return [str(k) for k in raw] if isinstance(raw, list) else []

    def set_priority_order(self, order):
        clean = []
        seen = set()
        for k in (order or []):
            ks = str(k)
            if ks and ks not in seen:
                seen.add(ks)
                clean.append(ks)
        s = self._load_settings()
        s["priority_order"] = clean
        self._save_settings(s)
        return clean

    def get_auto_failover(self):
        return bool(self._load_settings().get("auto_failover", False))

    def set_auto_failover(self, enabled):
        s = self._load_settings()
        s["auto_failover"] = bool(enabled)
        self._save_settings(s)
        return bool(s["auto_failover"])

    def get_auto_return(self):
        return bool(self._load_settings().get("auto_return", False))

    def set_auto_return(self, enabled):
        s = self._load_settings()
        s["auto_return"] = bool(enabled)
        self._save_settings(s)
        return bool(s["auto_return"])

    def get_wait_for_idle(self):
        return bool(self._load_settings().get("wait_for_idle", True))

    def set_wait_for_idle(self, enabled):
        s = self._load_settings()
        s["wait_for_idle"] = bool(enabled)
        self._save_settings(s)
        return bool(s["wait_for_idle"])

    def get_auto_restart(self):
        return bool(self._load_settings().get("auto_restart", True))

    def set_auto_restart(self, enabled):
        s = self._load_settings()
        s["auto_restart"] = bool(enabled)
        self._save_settings(s)
        return bool(s["auto_restart"])

    def _load_cache(self):
        import json
        try:
            with open(self._CACHE_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _save_cache(self):
        import json
        try:
            with self._lock:
                data = dict(self._cache)
            with open(self._CACHE_PATH, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            logging.info("save cache failed: %s", e)

    def _get_hwnd(self) -> int:
        if self._hwnd:
            return self._hwnd
        native = getattr(self._window, "native", None)
        if native is not None:
            try:
                self._hwnd = int(native.Handle.ToInt64())
            except Exception:
                pass
        return self._hwnd

    def _place_native(self):
        hwnd = self._get_hwnd()
        if not hwnd:
            return
        dpi = u32.GetDpiForWindow(hwnd) or 96
        scale = dpi / 96.0

        rect = wintypes.RECT()
        u32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0)

        phys_w = int(round(CSS_WIDTH * scale))
        margin_x = int(round(12 * scale))
        margin_y = int(round(10 * scale))
        work_h = max(240, rect.bottom - rect.top)
        max_phys_h = max(int(round(220 * scale)), work_h - margin_y * 2)
        phys_h = min(int(round(self._css_height * scale)), max_phys_h)

        x = rect.right - phys_w - margin_x
        y = rect.bottom - phys_h - margin_y

        flags = SWP_SHOWWINDOW if self._visible else SWP_NOACTIVATE
        u32.SetWindowPos(hwnd, HWND_TOPMOST, x, y, phys_w, phys_h, flags)

    def resize(self, h):
        self._css_height = max(180, int(h))
        if self._visible:
            self._place_native()

    def show(self):
        if not self._ready.is_set():
            logging.info("show: waiting briefly for webview ready")
            self._ready.wait(3.0)
        hwnd = self._get_hwnd()
        self._visible = True
        self._shown_at = time.time()
        self._place_native()
        self._window.show()
        apply_popup_chrome(hwnd)
        self._place_native()
        u32.SetForegroundWindow(ctypes.c_void_p(hwnd))
        logging.info("show: displayed hwnd=%s h=%s", hwnd, self._css_height)
        threading.Thread(
            target=lambda: self._safe_eval("window.onShow && window.onShow()"),
            daemon=True,
        ).start()

    def _safe_eval(self, js: str):
        try:
            self._ready.wait(5.0)
            self._window.evaluate_js(js)
        except Exception as e:
            logging.warning("evaluate_js error: %s", e)

    def hide(self):
        self._visible = False
        try:
            self._window.hide()
        except Exception:
            pass

    def blurred(self):
        if self._visible and (time.time() - self._shown_at) > 0.45:
            self._last_blur = time.time()
            self.hide()

    def toggle(self, *_):
        if self._visible:
            self.hide()
        elif (time.time() - self._last_blur) > 0.30:
            self.show()

    # --- Account & Usage Data ---
    def get_accounts(self, fetch_usage=True):
        from concurrent.futures import ThreadPoolExecutor

        manifest = core.load_manifest()
        current = core.get_current_keychain_token()
        current_rt = _extract_refresh_token(current)
        current_email = _resolve_live_email(current, current_rt)
        manifest_dirty = False
        raw_items = list(manifest.items())
        order = self.get_priority_order()
        if order:
            rank = {k: idx for idx, k in enumerate(order)}
            fallback_base = len(order)
            items = sorted(
                raw_items,
                key=lambda kv: rank.get(kv[0], fallback_base + raw_items.index(kv)),
            )
        else:
            items = raw_items

        tokens = {}
        for key, info in items:
            tf = resolve_token_file(info)
            if tf:
                with open(tf, "r", encoding="utf-8") as f:
                    tokens[key] = f.read().strip()
            else:
                tokens[key] = ""

        # Substitute live token ONLY when it shares the exact same refresh_token, so a saved
        # quota-capable token is never masked by a unified-client token lacking quota groups.
        live_tokens = dict(tokens)
        if current and current_rt:
            for key, info in items:
                tok = tokens.get(key, "")
                if tok == current or _extract_refresh_token(tok) == current_rt:
                    live_tokens[key] = current

        fetched_map = {}
        if fetch_usage and items:
            def _fetch_one(kv):
                k, inf = kv
                tok = live_tokens.get(k, "")
                if not tok:
                    return k, None
                with self._lock:
                    c_email = self._cache.get(k, {}).get("email")
                known = inf.get("email") or c_email or k
                return k, fetch_gemini_quota_only(tok, known_email=known if "@" in known else None)

            with ThreadPoolExecutor(max_workers=min(8, len(items))) as pool:
                for k, res in pool.map(_fetch_one, items):
                    fetched_map[k] = res

        out = []
        for key, info in items:
            tok = tokens.get(key, "")
            with self._lock:
                cached = self._cache.get(key, {})

            email = info.get("email") or cached.get("email") or key
            h5 = cached.get("h5")
            wk = cached.get("week")
            h5_reset = cached.get("h5_reset")
            wk_reset = cached.get("week_reset")

            u = fetched_map.get(key)
            wk_stale = bool(cached.get("week_stale"))
            h5_stale = bool(cached.get("h5_stale"))
            if u:
                # Use a fresh value only when the server actually had data; otherwise keep the
                # last known value and flag it as stale instead of pretending the bar is full.
                if u["week"] is not None:
                    wk, wk_reset, wk_stale = u["week"], u.get("week_reset"), False
                else:
                    wk_stale = wk is not None
                if u["h5"] is not None:
                    h5, h5_reset, h5_stale = u["h5"], u.get("h5_reset"), False
                else:
                    h5_stale = h5 is not None
                real_email = u.get("email")
                if real_email and "@" in real_email:
                    email = real_email
                    if info.get("email") != real_email:
                        info["email"] = real_email
                        manifest_dirty = True
                with self._lock:
                    self._cache[key] = {
                        "h5": h5,
                        "week": wk,
                        "h5_reset": h5_reset,
                        "week_reset": wk_reset,
                        "h5_stale": h5_stale,
                        "week_stale": wk_stale,
                        "email": email,
                    }

            tok_rt = _extract_refresh_token(tok)
            is_active = bool(
                current
                and (
                    tok == current
                    or (current_rt and tok_rt and tok_rt == current_rt)
                    or (current_email and email and email.strip().lower() == current_email)
                )
            )
            out.append({
                "key": key,
                "email": email,
                "active": is_active,
                "h5": h5,
                "week": wk,
                "h5_reset": h5_reset,
                "week_reset": wk_reset,
                "h5_stale": h5_stale,
                "week_stale": wk_stale,
            })

        if fetch_usage:
            self._save_cache()
            self._notify_widget()

        if manifest_dirty:
            try:
                core.save_manifest(manifest)
            except Exception:
                pass
        return out

    def _notify_widget(self, force: bool = False):
        w = getattr(self, "_widget", None)
        if w is not None:
            try:
                w.notify_updated(force=force)
            except Exception:
                pass

    def refresh_active_usage(self):
        """Lightweight live quota fetch for ONLY the currently active account."""
        try:
            manifest = core.load_manifest()
            current = core.get_current_keychain_token()
            if not current or not manifest:
                return False
            current_rt = _extract_refresh_token(current)
            current_email = _resolve_live_email(current, current_rt)

            active_key = None
            active_info = None
            active_tok = ""
            for key, info in manifest.items():
                tf = resolve_token_file(info)
                tok = ""
                if tf:
                    with open(tf, "r", encoding="utf-8") as f:
                        tok = f.read().strip()
                with self._lock:
                    cached = self._cache.get(key, {})
                email = info.get("email") or cached.get("email") or key
                tok_rt = _extract_refresh_token(tok)
                if (
                    tok == current
                    or (current_rt and tok_rt and tok_rt == current_rt)
                    or (current_email and email and email.strip().lower() == current_email)
                ):
                    active_key = key
                    active_info = info
                    active_tok = current if (tok == current or (current_rt and tok_rt == current_rt)) else tok
                    break

            if not active_key or not active_tok:
                return False

            with self._lock:
                cached = dict(self._cache.get(active_key, {}))
            known = active_info.get("email") or cached.get("email") or active_key
            u = fetch_gemini_quota_only(active_tok, known_email=known if "@" in known else None)
            if not u:
                return False

            email = active_info.get("email") or cached.get("email") or active_key
            h5 = cached.get("h5")
            wk = cached.get("week")
            h5_reset = cached.get("h5_reset")
            wk_reset = cached.get("week_reset")
            wk_stale = bool(cached.get("week_stale"))
            h5_stale = bool(cached.get("h5_stale"))

            if u["week"] is not None:
                wk, wk_reset, wk_stale = u["week"], u.get("week_reset"), False
            else:
                wk_stale = wk is not None
            if u["h5"] is not None:
                h5, h5_reset, h5_stale = u["h5"], u.get("h5_reset"), False
            else:
                h5_stale = h5 is not None
            real_email = u.get("email")
            if real_email and "@" in real_email:
                email = real_email

            with self._lock:
                self._cache[active_key] = {
                    "h5": h5,
                    "week": wk,
                    "h5_reset": h5_reset,
                    "week_reset": wk_reset,
                    "h5_stale": h5_stale,
                    "week_stale": wk_stale,
                    "email": email,
                }
            self._save_cache()
            self._notify_widget()
            return True
        except Exception as exc:
            logging.warning("[WARN] refresh_active_usage failed: %s", exc)
            return False

    def select(self, key, restart):
        self.hide()
        threading.Thread(target=self._switch, args=(key, restart), daemon=True).start()

    def _switch(self, key, restart):
        with self._switch_lock:
            m = core.load_manifest()
            tf = resolve_token_file(m.get(key))
            if not tf:
                msgbox(f"ไม่พบไฟล์ Token ของบัญชี '{key}'")
                return
            with open(tf, "r", encoding="utf-8") as f:
                tok = f.read().strip()
            curr_now = core.get_current_keychain_token()
            curr_rt = _extract_refresh_token(curr_now)
            tok_rt = _extract_refresh_token(tok)
            if tok == curr_now or (curr_rt and tok_rt and curr_rt == tok_rt):
                logging.info("switch: %s already active, skipping", key)
                return

            # Pre-refresh access_token while Antigravity is still up (fast network call),
            # then kill Antigravity BEFORE writing Credential Manager to eliminate races.
            fresh_tok, refreshed = _refresh_token_blob(tok)
            if refreshed:
                try:
                    with open(tf, "w", encoding="utf-8") as f:
                        f.write(fresh_tok)
                except Exception as exc:
                    logging.warning("[WARN] could not persist refreshed token to %s: %s", tf, exc)
            logging.info("[INFO] switch: key=%s restart=%s refreshed=%s", key, restart, refreshed)

            if restart:
                _kill_antigravity_windows()

            ok, err = core.set_keychain_token(fresh_tok)
            if not ok:
                msgbox(f"สลับบัญชีไม่สำเร็จ: {err}")
                if restart:
                    _launch_antigravity_windows()
                return

            if restart:
                _launch_antigravity_windows()

            self._notify_widget(force=True)
            threading.Thread(target=self.refresh_active_usage, daemon=True).start()

    def get_autostart(self):
        return autostart_enabled()

    def set_autostart(self, enabled):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
                if enabled:
                    winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, startup_cmd())
                else:
                    try:
                        winreg.DeleteValue(k, APP_NAME)
                    except FileNotFoundError:
                        pass
        except OSError:
            pass
        return autostart_enabled()

    def add_account(self):
        self.hide()
        threading.Thread(target=self._add_wizard, daemon=True).start()

    def _add_wizard(self):
        try:
            if not msgbox(
                "ระบบจะเปิด Browser ให้ล็อกอิน Gmail ที่ต้องการเพิ่ม (หรืออัปเดต Token ให้แสดงโควตา % จริง)\n"
                "โดยไม่ปิด Antigravity และไม่กระทบบัญชีเดิม\n\nเปิด Browser เลยไหม?",
                yesno=True,
            ):
                return
            email, encoded_tok, err = _oauth_browser_login()
            if err or not email or not encoded_tok:
                msgbox(f"เพิ่มบัญชีไม่สำเร็จ: {err or 'Unknown error'}")
                return

            os.makedirs(core.ACCOUNTS_DIR, exist_ok=True)
            token_file = os.path.join(core.ACCOUNTS_DIR, f"{email.replace('/', '_')}.token")
            with open(token_file, "w", encoding="utf-8") as f:
                f.write(encoded_tok)

            manifest = core.load_manifest()
            # Update existing entry matching this email if present, otherwise add under email key.
            target_key = email
            for k, v in manifest.items():
                if (v.get("email") or k).strip().lower() == email.lower():
                    target_key = k
                    break
            manifest[target_key] = {
                "label": target_key,
                "email": email,
                "token_file": token_file,
                "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            core.save_manifest(manifest)

            self.get_accounts(fetch_usage=True)
            msgbox(f"บันทึกบัญชี '{email}' เรียบร้อยแล้ว! (โควตา Weekly & 5h พร้อมใช้งาน)")
        except Exception as e:
            msgbox(f"Add Account error: {e}")

    def quit(self):
        if self._icon:
            self._icon.stop()
        try:
            self._window.destroy()
        except Exception:
            os._exit(0)


def kill_previous_instances():
    """Ensure any stale/background instance is terminated so this desktop launch takes over cleanly."""
    my_pid = os.getpid()
    if IS_FROZEN:
        exe_name = os.path.basename(sys.executable)
        ps_cmd = (
            f"Get-CimInstance Win32_Process | Where-Object {{ $_.ProcessId -ne {my_pid} -and "
            f"$_.Name -eq '{exe_name}' }} | "
            f"ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}"
        )
    else:
        ps_cmd = (
            f"Get-CimInstance Win32_Process | Where-Object {{ $_.ProcessId -ne {my_pid} -and "
            f"$_.Name -match '^pythonw?\\.exe$' -and $_.CommandLine -match 'tray_app\\.py' }} | "
            f"ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}"
        )
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_cmd],
            capture_output=True,
            creationflags=0x08000000,  # CREATE_NO_WINDOW
            timeout=5,
        )
    except Exception:
        pass


def _start_tray_watchdog(icon):
    """Keep the Windows tray icon alive across RDP disconnect/reconnect, console switch,
    and Explorer taskbar rebuilds where WM_TASKBARCREATED is not always broadcast."""
    def _loop():
        from pystray._util import win32 as pw32

        wtsapi32 = ctypes.windll.wtsapi32
        WTS_CURRENT_SERVER_HANDLE = ctypes.c_void_p(0)
        WTS_CURRENT_SESSION = ctypes.c_uint32(0xFFFFFFFF)
        WTSConnectState = 8  # WTSActive=0, WTSConnected=1, WTSDisconnected=4

        def _get_connect_state():
            buf = ctypes.c_void_p()
            size = ctypes.c_uint32()
            if wtsapi32.WTSQuerySessionInformationW(
                WTS_CURRENT_SERVER_HANDLE, WTS_CURRENT_SESSION, WTSConnectState,
                ctypes.byref(buf), ctypes.byref(size),
            ):
                try:
                    return ctypes.cast(buf, ctypes.POINTER(ctypes.c_int)).contents.value
                finally:
                    wtsapi32.WTSFreeMemory(buf)
            return None

        last_state = _get_connect_state()
        while True:
            time.sleep(8.0)
            try:
                if not getattr(icon, "_running", True) or not getattr(icon, "visible", False):
                    continue
                hwnd = getattr(icon, "_hwnd", None)
                if not hwnd:
                    continue

                # 1. Re-register cleanly whenever session transitions back to Active (e.g. after RDP/unlock)
                cur_state = _get_connect_state()
                state_reconnected = (cur_state == 0 and last_state is not None and last_state != 0)
                last_state = cur_state

                # 2. Probe whether Explorer still has our icon (NIM_MODIFY returns 0 if dropped)
                nid = pw32.NOTIFYICONDATAW(
                    cbSize=ctypes.sizeof(pw32.NOTIFYICONDATAW),
                    hWnd=hwnd,
                    hID=id(icon),
                    uFlags=0,
                )
                exists = bool(pw32.Shell_NotifyIcon(pw32.NIM_MODIFY, nid))

                if state_reconnected or not exists:
                    logging.info(
                        "tray watchdog: re-registering icon (reconnected=%s, exists=%s)",
                        state_reconnected, exists,
                    )
                    try:
                        pw32.Shell_NotifyIcon(pw32.NIM_DELETE, nid)
                    except Exception:
                        pass
                    time.sleep(0.3)
                    icon._show()
            except Exception as e:
                logging.warning("tray watchdog error: %s", e)

    threading.Thread(target=_loop, name="TrayWatchdog", daemon=True).start()


def _count_running_chats() -> int:
    """Return the number of active/running Antigravity Desktop conversations (read-only)."""
    import sqlite3

    db_path = os.path.join(os.path.expanduser("~"), ".gemini", "antigravity", "conversation_summaries.db")
    if not os.path.isfile(db_path):
        return 0
    norm_db = db_path.replace("\\", "/")
    con = None
    sql = """
        SELECT COUNT(*)
        FROM conversation_summaries
        WHERE killed = 0
          AND (status != 'CASCADE_RUN_STATUS_IDLE' OR not_fully_idle != 0)
    """
    try:
        try:
            con = sqlite3.connect(f"file:{norm_db}?mode=ro", uri=True, timeout=1.5)
            row = con.execute(sql).fetchone()
        except sqlite3.OperationalError:
            if con:
                con.close()
                con = None
            con = sqlite3.connect(f"file:{norm_db}?immutable=1", uri=True, timeout=1.5)
            row = con.execute(sql).fetchone()
        return int(row[0]) if row else 0
    except Exception as exc:
        logging.warning("[WARN] _count_running_chats failed: %s", exc)
        return 0
    finally:
        if con:
            try:
                con.close()
            except Exception:
                pass


def _start_failover_monitor(api):
    """Background daemon that checks active account quota every 60s and switches to the
    highest-priority account with remaining quota when Auto-failover or Auto-return is enabled."""
    def _loop():
        last_failover_at = 0.0
        deferred = False
        while True:
            time.sleep(10.0 if deferred else 60.0)
            deferred = False
            try:
                settings = api._load_settings()
                auto_failover = bool(settings.get("auto_failover", False))
                auto_return = bool(settings.get("auto_return", False))
                if not auto_failover and not auto_return:
                    continue
                if (time.time() - last_failover_at) < 120.0:
                    continue
                wk_threshold = float(settings.get("failover_week_threshold", 1.0))
                h5_threshold = float(settings.get("failover_5h_threshold", 2.0))
                return_5h_threshold = float(settings.get("auto_return_5h_threshold", 95.0))
                accs = api.get_accounts(fetch_usage=True)
                active_idx = next((i for i, a in enumerate(accs) if a.get("active")), -1)
                if active_idx < 0:
                    continue
                active = accs[active_idx]
                h5 = active.get("h5")
                wk = active.get("week")
                wk_low = wk is not None and not active.get("week_stale") and wk < wk_threshold
                h5_low = h5 is not None and not active.get("h5_stale") and h5 < h5_threshold

                candidate = None
                reason = ""
                if auto_failover and (wk_low or h5_low):
                    # Pick the highest-priority non-active account with both Week and 5h above thresholds.
                    for a in accs:
                        if a.get("active"):
                            continue
                        ah5 = a.get("h5")
                        awk = a.get("week")
                        if ah5 is None and awk is None:
                            continue
                        if (awk is None or awk >= wk_threshold) and (ah5 is None or ah5 >= h5_threshold):
                            candidate = a
                            reason = "auto-failover"
                            break
                    if not candidate:
                        logging.info("[INFO] auto-failover: active %s low, no available backup account", active.get("key"))
                        continue
                elif auto_return and active_idx > 0:
                    # Return to a strictly higher-priority account once its 5h window has reset (>= 95%) and Week >= 1%.
                    for a in accs[:active_idx]:
                        ah5 = a.get("h5")
                        awk = a.get("week")
                        if ah5 is None or a.get("h5_stale") or a.get("week_stale"):
                            continue
                        if (awk is None or awk >= wk_threshold) and ah5 >= return_5h_threshold:
                            candidate = a
                            reason = "auto-return"
                            break
                    if not candidate:
                        continue
                else:
                    continue

                if bool(settings.get("wait_for_idle", True)):
                    running = _count_running_chats()
                    if running > 0:
                        logging.info(
                            "[INFO] %s deferred (%s -> %s): %d chat(s) still running",
                            reason, active.get("key"), candidate.get("key"), running,
                        )
                        deferred = True
                        continue

                do_restart = bool(settings.get("auto_restart", True))
                logging.info(
                    "[INFO] %s: %s (wk=%s, 5h=%s) -> %s (restart=%s)",
                    reason, active.get("key"), wk, h5, candidate.get("key"), do_restart,
                )
                last_failover_at = time.time()
                api._switch(candidate["key"], do_restart)
                if api._icon and hasattr(api._icon, "notify"):
                    try:
                        label = "Auto-returned" if reason == "auto-return" else "Auto-switched"
                        api._icon.notify(
                            f"{label} to {candidate.get('email') or candidate.get('key')}",
                            "Antigravity Switcher",
                        )
                    except Exception:
                        pass
            except Exception as exc:
                logging.warning("[WARN] failover monitor error: %s", exc)

    threading.Thread(target=_loop, name="FailoverMonitor", daemon=True).start()


def _token_seconds_until_expiry(tok: str):
    """Return seconds remaining until access_token expiry, or None if unparseable."""
    if not tok:
        return None
    import base64
    from datetime import datetime, timezone
    import json

    try:
        raw = base64.b64decode(tok[len(wincred.PREFIX):]).decode("utf-8") if tok.startswith(wincred.PREFIX) else tok
        data = json.loads(raw)
        if not isinstance(data, dict):
            return None
        t_obj = data.get("token")
        exp = t_obj.get("expiry") if isinstance(t_obj, dict) else None
        if not exp or not isinstance(exp, str):
            return None
        exp_dt = datetime.fromisoformat(exp.replace("Z", "+00:00"))
        if exp_dt.tzinfo is None:
            exp_dt = exp_dt.replace(tzinfo=timezone.utc)
        return (exp_dt - datetime.now(timezone.utc)).total_seconds()
    except Exception:
        return None


def _start_token_keepalive(api):
    """Background daemon that proactively refreshes the active legacy OAuth access_token
    ~15 minutes before its 1-hour expiry and updates Credential Manager with a fresh writer_id."""
    def _loop():
        native_unified_rts = set()
        while True:
            time.sleep(120.0)
            try:
                live_tok = core.get_current_keychain_token()
                if not live_tok:
                    continue
                live_rt = _extract_refresh_token(live_tok)
                if not live_rt or live_rt in native_unified_rts:
                    continue
                secs_left = _token_seconds_until_expiry(live_tok)
                if secs_left is not None and secs_left > 900.0:
                    continue

                fresh_tok, refreshed = _refresh_token_blob(live_tok)
                if not refreshed:
                    # Likely a native Antigravity unified token; let Antigravity manage it.
                    native_unified_rts.add(live_rt)
                    continue

                with api._switch_lock:
                    curr_after = core.get_current_keychain_token()
                    if _extract_refresh_token(curr_after) != live_rt:
                        continue
                    ok, err = core.set_keychain_token(fresh_tok)
                    if not ok:
                        logging.warning("[WARN] keepalive credential write failed: %s", err)
                        continue

                # Also persist the refreshed token to the matching saved account file.
                try:
                    m = core.load_manifest()
                    for _, info in m.items():
                        tf = resolve_token_file(info)
                        if not tf:
                            continue
                        with open(tf, "r", encoding="utf-8") as f:
                            saved = f.read().strip()
                        if _extract_refresh_token(saved) == live_rt:
                            with open(tf, "w", encoding="utf-8") as f:
                                f.write(fresh_tok)
                            break
                except Exception as exc:
                    logging.warning("[WARN] keepalive could not update saved token file: %s", exc)

                logging.info("[INFO] keepalive: proactively refreshed active access_token (was %.0fs left)", secs_left or 0.0)
            except Exception as exc:
                logging.warning("[WARN] token keepalive error: %s", exc)

    threading.Thread(target=_loop, name="TokenKeepAlive", daemon=True).start()


def main():
    kill_previous_instances()
    logging.info("start pid=%s frozen=%s argv=%s", os.getpid(), IS_FROZEN, sys.argv)
    api = Api()
    html_path = os.path.join(BUNDLE_DIR, "tray_ui.html")

    # Pre-warm usage cache in background immediately so first click is instant
    threading.Thread(target=lambda: api.get_accounts(fetch_usage=True), daemon=True).start()

    api._window = webview.create_window(
        "Antigravity Switcher",
        html_path,
        js_api=api,
        width=CSS_WIDTH,
        height=290,
        frameless=True,
        on_top=True,
        hidden=True,
        resizable=False,
        easy_drag=False,
        background_color="#18181b",
        focus=True,
    )

    def on_loaded():
        logging.info("webview page loaded")
        api._ready.set()
        apply_popup_chrome(api._get_hwnd())

    api._window.events.loaded += on_loaded

    api._icon = pystray.Icon(
        APP_NAME,
        tray_image(),
        "Antigravity Switcher",
        pystray.Menu(
            pystray.MenuItem("Open Switcher", api.toggle, default=True),
            pystray.MenuItem(
                "Floating Widget",
                lambda i, it: api._widget and api._widget.toggle(),
                checked=lambda it: bool(api._widget and api._widget.is_visible()),
            ),
            pystray.MenuItem("Refresh Usage", lambda i, it: threading.Thread(target=api.get_accounts, args=(True,), daemon=True).start()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", lambda i, it: api.quit()),
        ),
    )
    try:
        import floating_widget

        api._widget = floating_widget.FloatingWidget(api)
        api._widget.start()
        logging.info("[INFO] floating widget started visible=%s", api._widget.is_visible())
    except Exception as exc:
        logging.warning("[WARN] failed to start floating widget: %s", exc)
    api._icon.run_detached()
    _start_tray_watchdog(api._icon)
    _start_failover_monitor(api)
    _start_token_keepalive(api)
    logging.info("tray icon started")

    def on_start():
        logging.info("webview loop started")
        for _ in range(50):
            if api._get_hwnd():
                apply_popup_chrome(api._get_hwnd())
                break
            time.sleep(0.05)
        if "--autostart" not in sys.argv:
            api._ready.wait(5.0)
            api.show()

    webview.start(on_start)


if __name__ == "__main__":
    main()
