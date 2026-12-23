"""Native Win32 layered floating widget (Android LGL-style dual-ring overlay).

Outer ring: 7D (Weekly) remaining quota.
Inner ring: 5h remaining quota.
Center: compact countdowns (top = 7D CD, bottom = 5h CD).
Hover tooltip: active account label plus full time remaining.
Zero extra dependencies: uses ctypes (Win32 UpdateLayeredWindow) and Pillow.
"""

import ctypes
from ctypes import wintypes
import logging
import math
import os
import re
import threading
import time

from PIL import Image, ImageDraw, ImageFont

# Win32 constants
WS_POPUP = 0x80000000
WS_EX_LAYERED = 0x00080000
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TRANSPARENT = 0x00000020

SW_HIDE = 0
SW_SHOWNOACTIVATE = 4
HWND_TOP = 0
HWND_TOPMOST = -1
GW_HWNDPREV = 3
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
SWP_NOOWNERZORDER = 0x0200

EVENT_SYSTEM_FOREGROUND = 0x0003
EVENT_SYSTEM_MINIMIZESTART = 0x0016
EVENT_SYSTEM_MINIMIZEEND = 0x0017
EVENT_OBJECT_LOCATIONCHANGE = 0x800B
WINEVENT_OUTOFCONTEXT = 0x0000
WINEVENT_SKIPOWNPROCESS = 0x0002
OBJID_WINDOW = 0

WM_DESTROY = 0x0002
WM_DISPLAYCHANGE = 0x007E
WM_DPICHANGED = 0x02E0
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_MOUSEMOVE = 0x0200
WM_MOUSELEAVE = 0x02A3
WM_RBUTTONUP = 0x0205
WM_TIMER = 0x0113
WM_APP_REFRESH = 0x8001

TME_LEAVE = 0x00000002
ULW_ALPHA = 0x00000002
AC_SRC_OVER = 0x00
AC_SRC_ALPHA = 0x01
DIB_RGB_COLORS = 0
BI_RGB = 0
SPI_GETWORKAREA = 0x0030
MF_STRING = 0x0000
TPM_RETURNCMD = 0x0100
TPM_NONOTIFY = 0x0080

IDC_ARROW = 32512
IDC_HAND = 32649

u32 = ctypes.WinDLL("user32", use_last_error=True)
g32 = ctypes.WinDLL("gdi32", use_last_error=True)
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi")

DWMWA_EXTENDED_FRAME_BOUNDS = 9
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TIMER_REFRESH = 1
TIMER_FOLLOW = 2
TIMER_LIVE_FETCH = 3
WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
WINEVENTPROC = ctypes.WINFUNCTYPE(
    None,
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.HWND,
    wintypes.LONG,
    wintypes.LONG,
    wintypes.DWORD,
    wintypes.DWORD,
)

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class SIZE(ctypes.Structure):
    _fields_ = [("cx", ctypes.c_long), ("cy", ctypes.c_long)]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_byte),
        ("BlendFlags", ctypes.c_byte),
        ("SourceConstantAlpha", ctypes.c_byte),
        ("AlphaFormat", ctypes.c_byte),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", ctypes.c_long),
        ("biHeight", ctypes.c_long),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class TRACKMOUSEEVENT(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("hwndTrack", wintypes.HWND),
        ("dwHoverTime", wintypes.DWORD),
    ]


u32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
u32.DefWindowProcW.restype = LRESULT
u32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
u32.RegisterClassExW.restype = wintypes.ATOM
u32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
]
u32.CreateWindowExW.restype = wintypes.HWND
u32.UpdateLayeredWindow.argtypes = [
    wintypes.HWND, wintypes.HDC, ctypes.POINTER(POINT), ctypes.POINTER(SIZE),
    wintypes.HDC, ctypes.POINTER(POINT), wintypes.COLORREF,
    ctypes.POINTER(BLENDFUNCTION), wintypes.DWORD,
]
u32.UpdateLayeredWindow.restype = wintypes.BOOL
u32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT,
]
u32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
u32.GetWindow.restype = wintypes.HWND
u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
u32.PostMessageW.restype = wintypes.BOOL
try:
    u32.GetDpiForWindow.argtypes = [wintypes.HWND]
    u32.GetDpiForWindow.restype = wintypes.UINT
except AttributeError:
    pass
u32.SetWinEventHook.argtypes = [
    wintypes.DWORD, wintypes.DWORD, wintypes.HMODULE, WINEVENTPROC,
    wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
]
u32.SetWinEventHook.restype = wintypes.HANDLE
u32.UnhookWinEvent.argtypes = [wintypes.HANDLE]
u32.UnhookWinEvent.restype = wintypes.BOOL
u32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
u32.TrackMouseEvent.argtypes = [ctypes.POINTER(TRACKMOUSEEVENT)]
u32.GetDC.argtypes = [wintypes.HWND]
u32.GetDC.restype = wintypes.HDC
u32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
g32.CreateCompatibleDC.argtypes = [wintypes.HDC]
g32.CreateCompatibleDC.restype = wintypes.HDC
g32.DeleteDC.argtypes = [wintypes.HDC]
g32.CreateDIBSection.argtypes = [
    wintypes.HDC, ctypes.POINTER(BITMAPINFO), wintypes.UINT,
    ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
]
g32.CreateDIBSection.restype = wintypes.HBITMAP
g32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
g32.SelectObject.restype = wintypes.HGDIOBJ
g32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
k32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
k32.GetModuleHandleW.restype = wintypes.HINSTANCE

ORB_BASE_SIZE = 74
ORB_SIZE = ORB_BASE_SIZE
SUPERSAMPLE = 3


def _get_dpi_scale(hwnd: int) -> float:
    """Return DPI scale factor (1.0 at 96 DPI, 2.0 at 192 DPI) for hwnd's coordinate space."""
    if hwnd:
        try:
            dpi = u32.GetDpiForWindow(hwnd)
            if dpi and dpi >= 72:
                return max(1.0, min(3.0, dpi / 96.0))
        except Exception:
            pass
    return 1.0


def _load_font(bold: bool, size: int):
    candidates = (
        [r"C:\Windows\Fonts\segoeuib.ttf", r"C:\Windows\Fonts\arialbd.ttf"]
        if bold
        else [r"C:\Windows\Fonts\segoeui.ttf", r"C:\Windows\Fonts\arial.ttf"]
    )
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                pass
    return ImageFont.load_default()


def _color_for_pct(pct):
    if pct is None:
        return (113, 113, 122, 255)
    if pct >= 50:
        return (34, 197, 94, 255)
    if pct >= 25:
        return (234, 179, 8, 255)
    return (239, 68, 68, 255)


def _compact_cd(reset_str: str, pct) -> str:
    if pct is None:
        return "-"
    if pct >= 100 or not reset_str:
        return "Full"
    m_d = re.search(r"(\d+)\s*d", reset_str)
    if m_d:
        return f"{m_d.group(1)}d"
    m_h = re.search(r"(\d+)\s*h", reset_str)
    if m_h:
        return f"{m_h.group(1)}h"
    m_m = re.search(r"(\d+)\s*m", reset_str)
    if m_m:
        return f"{m_m.group(1)}m"
    return reset_str.strip()[:4]


def _full_cd(reset_str: str, pct) -> str:
    if pct is None:
        return "No data"
    if pct >= 100 or not reset_str:
        return "Full"
    return reset_str.strip()


def _render_orb_image(size: int, h5, wk, h5_reset: str, wk_reset: str) -> Image.Image:
    ss = SUPERSAMPLE
    w = size * ss
    u = (size / 68.0) * ss
    img = Image.new("RGBA", (w, w), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    pad = int(round(2 * u))
    # Dark glass circle background + subtle rim
    d.ellipse((pad, pad, w - pad, w - pad), fill=(16, 17, 22, 232), outline=(255, 255, 255, 42), width=max(1, int(round(u))))

    sw_outer = int(round(4.6 * u))
    sw_inner = int(round(3.8 * u))
    gap = int(round(2.4 * u))

    o_box = (pad + sw_outer, pad + sw_outer, w - pad - sw_outer, w - pad - sw_outer)
    inset_i = pad + sw_outer + sw_outer + gap
    i_box = (inset_i, inset_i, w - inset_i, w - inset_i)

    # Tracks
    d.arc(o_box, 0, 360, fill=(255, 255, 255, 28), width=sw_outer)
    d.arc(i_box, 0, 360, fill=(255, 255, 255, 22), width=sw_inner)

    # Progress arcs (12 o'clock clockwise)
    def draw_arc_pct(box, pct, width):
        if pct is None or pct <= 0:
            return
        clamped = max(0.0, min(100.0, float(pct)))
        span = 360.0 * (clamped / 100.0)
        col = _color_for_pct(clamped)
        if clamped >= 99.5:
            d.arc(box, 0, 360, fill=col, width=width)
        else:
            d.arc(box, -90, -90 + span, fill=col, width=width)

    draw_arc_pct(o_box, wk, sw_outer)
    draw_arc_pct(i_box, h5, sw_inner)

    # Center stacked countdown (top = 7D/Week, bottom = 5h)
    top_txt = _compact_cd(wk_reset, wk)
    bot_txt = _compact_cd(h5_reset, h5)
    top_col = (252, 165, 165, 255) if (wk is not None and wk < 25) else (248, 250, 252, 255)
    bot_col = (252, 165, 165, 255) if (h5 is not None and h5 < 25) else (203, 213, 225, 255)

    f_top = _load_font(True, max(10, int(round(13.5 * u))))
    f_bot = _load_font(True, max(9, int(round(11.5 * u))))
    cx = w // 2
    cy = w // 2

    # Divider hairline
    div_half = int(round(9 * u))
    d.line((cx - div_half, cy, cx + div_half, cy), fill=(255, 255, 255, 48), width=max(1, int(round(u))))

    d.text((cx, cy - int(round(2.5 * u))), top_txt, font=f_top, fill=top_col, anchor="mb")
    d.text((cx, cy + int(round(3.0 * u))), bot_txt, font=f_bot, fill=bot_col, anchor="mt")

    resampling = getattr(Image, "Resampling", Image).LANCZOS
    return img.resize((size, size), resampling)


def _render_tooltip_image(label: str, h5, wk, h5_reset: str, wk_reset: str, scale: float = 1.0) -> Image.Image:
    ss = 2
    u = ss * max(1.0, float(scale))
    pad_x = int(round(12 * u))
    pad_y = int(round(9 * u))
    f_title = _load_font(True, max(10, int(round(12 * u))))
    f_row = _load_font(False, max(9, int(round(11 * u))))
    f_row_b = _load_font(True, max(9, int(round(11 * u))))
    f_hint = _load_font(False, max(8, int(round(10 * u))))

    h5_val = f"{round(h5)}%  ·  {_full_cd(h5_reset, h5)}" if h5 is not None else "No data"
    wk_val = f"{round(wk)}%  ·  {_full_cd(wk_reset, wk)}" if wk is not None else "No data"
    hint_txt = "Click: Open Switcher  ·  Drag: Move"

    probe = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    tw_title = probe.textlength(f"●  {label}", font=f_title)
    tw_r1 = probe.textlength("7D (Outer)", font=f_row) + 18 * u + probe.textlength(wk_val, font=f_row_b)
    tw_r2 = probe.textlength("5h (Inner)", font=f_row) + 18 * u + probe.textlength(h5_val, font=f_row_b)
    tw_hint = probe.textlength(hint_txt, font=f_hint)

    inner_w = int(math.ceil(max(tw_title, tw_r1, tw_r2, tw_hint, 175 * u)))
    w = inner_w + pad_x * 2
    h = int(round(pad_y * 2 + 19 * u + 17 * u + 17 * u + 17 * u))

    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle(
        (1, 1, w - 2, h - 2),
        radius=int(round(10 * u)),
        fill=(18, 19, 24, 246),
        outline=(255, 255, 255, 38),
        width=max(1, int(round(u * 0.5))),
    )

    y = pad_y
    d.ellipse((pad_x, y + int(round(4 * u)), pad_x + int(round(6 * u)), y + int(round(10 * u))), fill=(56, 189, 248, 255))
    d.text((pad_x + int(round(11 * u)), y), label, font=f_title, fill=(56, 189, 248, 255))
    y += int(round(19 * u))

    d.text((pad_x, y), "7D (Outer)", font=f_row, fill=(156, 163, 175, 255))
    d.text((w - pad_x, y), wk_val, font=f_row_b, fill=_color_for_pct(wk) if wk is not None and wk < 25 else (244, 244, 245, 255), anchor="ra")
    y += int(round(17 * u))

    d.text((pad_x, y), "5h (Inner)", font=f_row, fill=(156, 163, 175, 255))
    d.text((w - pad_x, y), h5_val, font=f_row_b, fill=_color_for_pct(h5) if h5 is not None and h5 < 25 else (244, 244, 245, 255), anchor="ra")
    y += int(round(17 * u))

    d.text((pad_x, y + int(round(2 * u))), hint_txt, font=f_hint, fill=(113, 113, 122, 255))

    resampling = getattr(Image, "Resampling", Image).LANCZOS
    return img.resize((max(1, w // ss), max(1, h // ss)), resampling)


def _apply_layered_image(hwnd: int, pil_img: Image.Image, x: int, y: int):
    """Push a premultiplied-alpha PIL RGBA image into a Win32 WS_EX_LAYERED window."""
    if not hwnd:
        return
    rgba = pil_img.convert("RGBA")
    w, h = rgba.size

    # Convert straight RGBA -> premultiplied BGRA bytes for UpdateLayeredWindow.
    raw = bytearray(rgba.tobytes("raw", "BGRA"))
    for i in range(0, len(raw), 4):
        a = raw[i + 3]
        if a == 0:
            raw[i] = raw[i + 1] = raw[i + 2] = 0
        elif a < 255:
            raw[i] = (raw[i] * a + 127) // 255
            raw[i + 1] = (raw[i + 1] * a + 127) // 255
            raw[i + 2] = (raw[i + 2] * a + 127) // 255

    screen_dc = u32.GetDC(0)
    mem_dc = g32.CreateCompatibleDC(screen_dc)
    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = w
    bmi.bmiHeader.biHeight = -h  # top-down DIB
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = BI_RGB
    bits = ctypes.c_void_p()
    hbmp = g32.CreateDIBSection(screen_dc, ctypes.byref(bmi), DIB_RGB_COLORS, ctypes.byref(bits), 0, 0)
    old_bmp = g32.SelectObject(mem_dc, hbmp)
    ctypes.memmove(bits, bytes(raw), len(raw))

    pt_dst = POINT(int(x), int(y))
    sz = SIZE(w, h)
    pt_src = POINT(0, 0)
    blend = BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)
    u32.UpdateLayeredWindow(
        hwnd, screen_dc, ctypes.byref(pt_dst), ctypes.byref(sz),
        mem_dc, ctypes.byref(pt_src), 0, ctypes.byref(blend), ULW_ALPHA,
    )

    g32.SelectObject(mem_dc, old_bmp)
    g32.DeleteObject(hbmp)
    g32.DeleteDC(mem_dc)
    u32.ReleaseDC(0, screen_dc)


def _get_work_area():
    rect = wintypes.RECT()
    u32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0)
    return rect.left, rect.top, rect.right, rect.bottom


def _get_window_rect(hwnd: int):
    # Use GetWindowRect (not DWMWA_EXTENDED_FRAME_BOUNDS) so coordinates stay in the
    # same DPI space as SetWindowPos / GetCursorPos across mixed-DPI and Mac Retina RDP.
    rect = wintypes.RECT()
    u32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect))
    return rect.left, rect.top, rect.right, rect.bottom


_PID_EXE_CACHE = {}


def _is_antigravity_pid(pid: int) -> bool:
    if not pid:
        return False
    cached = _PID_EXE_CACHE.get(pid)
    if cached is not None:
        return cached
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    is_agy = False
    if h:
        try:
            buf = ctypes.create_unicode_buffer(512)
            sz = wintypes.DWORD(512)
            if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz)):
                is_agy = buf.value.lower().endswith("\\antigravity.exe")
        finally:
            k32.CloseHandle(h)
    if len(_PID_EXE_CACHE) > 256:
        _PID_EXE_CACHE.clear()
    _PID_EXE_CACHE[pid] = is_agy
    return is_agy


def _find_antigravity_window():
    """Return (hwnd, (left, top, right, bottom)) for the main visible Antigravity window, or (0, None)."""
    fg = u32.GetForegroundWindow()
    candidates = []

    @WNDENUMPROC
    def _cb(hwnd, lp):
        if not u32.IsWindowVisible(hwnd) or u32.IsIconic(hwnd):
            return True
        pid = wintypes.DWORD()
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not _is_antigravity_pid(pid.value):
            return True
        l, t, r, b = _get_window_rect(hwnd)
        w, h = r - l, b - t
        if w < 300 or h < 200:
            return True
        candidates.append((hwnd == fg, w * h, hwnd, (l, t, r, b)))
        return True

    u32.EnumWindows(_cb, 0)
    if not candidates:
        return 0, None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][2], candidates[0][3]


def _window_above(hwnd: int, skip):
    """Return the first visible sibling HWND above hwnd that is not in skip, or HWND_TOP."""
    cur = u32.GetWindow(hwnd, GW_HWNDPREV)
    hops = 0
    while cur and hops < 64:
        if cur not in skip and u32.IsWindowVisible(cur):
            return cur
        cur = u32.GetWindow(cur, GW_HWNDPREV)
        hops += 1
    return HWND_TOP


def _is_immediately_above(target_hwnd: int, orb_hwnd: int, tip_hwnd: int) -> bool:
    """Return True if orb_hwnd is the first visible window above target_hwnd (ignoring tip_hwnd)."""
    cur = u32.GetWindow(target_hwnd, GW_HWNDPREV)
    hops = 0
    while cur and hops < 64:
        if cur == orb_hwnd:
            return True
        if cur != tip_hwnd and u32.IsWindowVisible(cur):
            return False
        cur = u32.GetWindow(cur, GW_HWNDPREV)
        hops += 1
    return False


class FloatingWidget:
    """Thread-safe controller for the LGL-style dual-ring overlay scoped to Antigravity."""

    def __init__(self, api):
        self.api = api
        self._orb_hwnd = 0
        self._tip_hwnd = 0
        self._visible = bool(self.api._load_settings().get("widget_visible", True))
        self._shown_now = False
        self._agy_hwnd = 0
        self._agy_rect = None
        self._scale = 1.0
        self._orb_size = ORB_BASE_SIZE
        self._x = 0
        self._y = 0
        self._rel_x = None
        self._rel_y = None
        self._dragging = False
        self._drag_moved = False
        self._drag_start = (0, 0)
        self._win_start = (0, 0)
        self._hovering = False
        self._tracking_leave = False
        self._last_sig = None
        self._last_label = None
        self._live_fetching = False
        self._last_live_fetch = 0.0
        self._ready = threading.Event()
        self._wndproc_ref = None
        self._tip_wndproc_ref = None
        self._winevent_proc_ref = None
        self._event_hooks = []
        self._state = {"label": "No account", "h5": None, "wk": None, "h5_reset": None, "wk_reset": None}

        s = self.api._load_settings()
        rx = s.get("widget_rel_x")
        ry = s.get("widget_rel_y")
        if isinstance(rx, (int, float)) and isinstance(ry, (int, float)):
            self._rel_x = int(rx)
            self._rel_y = int(ry)

    def _update_dpi_scale(self) -> bool:
        """Refresh DPI scale for the orb window; return True if size changed."""
        new_scale = _get_dpi_scale(self._orb_hwnd)
        new_size = int(round(ORB_BASE_SIZE * new_scale))
        if abs(new_scale - self._scale) > 0.01 or new_size != self._orb_size:
            self._scale = new_scale
            self._orb_size = new_size
            return True
        return False

    def _clamp_to_rect(self, x: int, y: int, rect):
        l, t, r, b = rect
        sc = self._scale
        orb_sz = self._orb_size
        pad_side = int(round(6 * sc))
        pad_top = int(round(38 * sc))  # keep clear of Antigravity titlebar buttons
        pad_bot = int(round(6 * sc))
        min_x = l + pad_side
        max_x = max(min_x, r - orb_sz - pad_side)
        min_y = t + pad_top
        max_y = max(min_y, b - orb_sz - pad_bot)
        return int(max(min_x, min(max_x, x))), int(max(min_y, min(max_y, y)))

    def _compute_pos_in_agy(self, rect):
        l, t, r, b = rect
        sc = self._scale
        orb_sz = self._orb_size
        if self._rel_x is None or self._rel_y is None:
            raw_x = r - orb_sz - int(round(26 * sc))
            raw_y = t + int(round(90 * sc))
        else:
            raw_x = l + int(round(self._rel_x * sc))
            raw_y = t + int(round(self._rel_y * sc))
        return self._clamp_to_rect(raw_x, raw_y, rect)

    def _set_orb_shown(self, show: bool, insert_after=None, force_pos: bool = False, force_size: bool = False):
        if not self._orb_hwnd:
            return
        if show:
            was_hidden = not self._shown_now
            if was_hidden or force_size:
                self._refresh_from_api(force=True)
            if was_hidden:
                u32.ShowWindow(self._orb_hwnd, SW_SHOWNOACTIVATE)
                self._shown_now = True
            if not (was_hidden or force_pos or force_size or insert_after is not None):
                return
            flags = SWP_NOACTIVATE | SWP_NOOWNERZORDER
            if not (was_hidden or force_size):
                flags |= SWP_NOSIZE
            if was_hidden:
                flags |= SWP_SHOWWINDOW
            if not (was_hidden or force_pos):
                flags |= SWP_NOMOVE
            if insert_after is None:
                flags |= SWP_NOZORDER
                target_after = HWND_TOP
            else:
                target_after = insert_after
            u32.SetWindowPos(
                self._orb_hwnd, target_after, self._x, self._y, self._orb_size, self._orb_size, flags,
            )
        else:
            if self._shown_now:
                self._hovering = False
                self._tracking_leave = False
                self._hide_tooltip()
                u32.ShowWindow(self._orb_hwnd, SW_HIDE)
                self._shown_now = False

    def _sync_to_antigravity(self):
        """Show/hide and keep the orb layered directly above Antigravity (even when unfocused)."""
        if not self._visible or not self._orb_hwnd:
            self._set_orb_shown(False)
            return

        dpi_changed = self._update_dpi_scale()

        agy_hwnd, rect = _find_antigravity_window()
        if not agy_hwnd or not rect:
            self._agy_hwnd = 0
            self._agy_rect = None
            self._set_orb_shown(False)
            return

        self._agy_hwnd = agy_hwnd
        self._agy_rect = rect

        moved = False
        if not self._dragging:
            nx, ny = self._compute_pos_in_agy(rect)
            moved = (nx != self._x or ny != self._y)
            self._x, self._y = nx, ny
            if (moved or dpi_changed) and self._hovering:
                self._show_tooltip()

        # Keep the orb directly above AGY in Z-order (ignoring invisible helper windows like IME)
        # so it stays visible when unfocused and avoids periodic Z-order churn / flicker.
        already_ordered = _is_immediately_above(agy_hwnd, self._orb_hwnd, self._tip_hwnd)
        insert_after = None if already_ordered else _window_above(agy_hwnd, {self._orb_hwnd, self._tip_hwnd})

        self._set_orb_shown(True, insert_after=insert_after, force_pos=moved or dpi_changed, force_size=dpi_changed)

    def is_visible(self) -> bool:
        return self._visible

    def set_visible(self, visible: bool):
        self._visible = bool(visible)
        s = self.api._load_settings()
        s["widget_visible"] = self._visible
        self.api._save_settings(s)
        if self._orb_hwnd:
            self._sync_to_antigravity()

    def toggle(self, *_):
        self.set_visible(not self._visible)

    def start(self):
        threading.Thread(target=self._run_loop, name="FloatingWidget", daemon=True).start()
        self._ready.wait(3.0)

    def notify_updated(self, force: bool = False):
        """Thread-safe signal to re-render the orb on the Win32 UI thread."""
        if self._orb_hwnd:
            try:
                u32.PostMessageW(self._orb_hwnd, WM_APP_REFRESH, 1 if force else 0, 0)
            except Exception:
                pass

    def _trigger_live_fetch(self, force: bool = False):
        """Fetch live quota for the active account in a background thread (non-overlapping)."""
        if self._live_fetching:
            return
        now = time.time()
        if not force and (now - self._last_live_fetch) < 25.0:
            return
        self._live_fetching = True
        self._last_live_fetch = now

        def _worker():
            try:
                if hasattr(self.api, "refresh_active_usage"):
                    self.api.refresh_active_usage()
                else:
                    self.api.get_accounts(fetch_usage=True)
            finally:
                self._live_fetching = False
                self.notify_updated(force=False)

        threading.Thread(target=_worker, name="WidgetLiveFetch", daemon=True).start()

    def _refresh_from_api(self, force: bool = False):
        try:
            accs = self.api.get_accounts(fetch_usage=False)
            hide_emails = self.api.get_hide_emails()
            idx = next((i for i, a in enumerate(accs) if a.get("active")), -1)
            if idx >= 0:
                a = accs[idx]
                label = f"Account #{idx + 1}" if hide_emails else (a.get("email") or a.get("key") or f"Account #{idx + 1}")
                state = {
                    "label": label,
                    "h5": a.get("h5"),
                    "wk": a.get("week"),
                    "h5_reset": a.get("h5_reset"),
                    "wk_reset": a.get("week_reset"),
                }
            else:
                state = {"label": "No active account", "h5": None, "wk": None, "h5_reset": None, "wk_reset": None}
            account_changed = self._last_label is not None and state["label"] != self._last_label
            self._last_label = state["label"]
            sig = (state["label"], state["h5"], state["wk"], state["h5_reset"], state["wk_reset"], self._orb_size)
            self._state = state
            if force or sig != self._last_sig:
                self._last_sig = sig
                if self._orb_hwnd and self._visible:
                    orb_img = _render_orb_image(
                        self._orb_size, state["h5"], state["wk"], state["h5_reset"], state["wk_reset"]
                    )
                    _apply_layered_image(self._orb_hwnd, orb_img, self._x, self._y)
                if self._hovering and self._tip_hwnd and self._visible:
                    self._show_tooltip()
            if account_changed:
                self._trigger_live_fetch(force=True)
        except Exception as exc:
            logging.warning("[WARN] floating widget refresh failed: %s", exc)

    def _show_tooltip(self):
        if not self._tip_hwnd or not self._visible or self._dragging:
            return
        st = self._state
        sc = self._scale
        orb_sz = self._orb_size
        tip_img = _render_tooltip_image(st["label"], st["h5"], st["wk"], st["h5_reset"], st["wk_reset"], scale=sc)
        tw, th = tip_img.size
        left, top, right, bottom = self._agy_rect if self._agy_rect else _get_work_area()
        gap = int(round(10 * sc))
        pad = int(round(6 * sc))
        tx = self._x - tw - gap
        if tx < left + int(round(8 * sc)):
            tx = self._x + orb_sz + gap
        tx = max(left + pad, min(right - tw - pad, tx))
        ty = self._y + (orb_sz - th) // 2
        ty = max(top + pad, min(bottom - th - pad, ty))
        _apply_layered_image(self._tip_hwnd, tip_img, tx, ty)
        insert_after = _window_above(self._orb_hwnd, {self._tip_hwnd}) if self._orb_hwnd else HWND_TOP
        u32.SetWindowPos(self._tip_hwnd, insert_after, tx, ty, tw, th, SWP_NOACTIVATE | SWP_SHOWWINDOW)

    def _hide_tooltip(self):
        if self._tip_hwnd:
            u32.ShowWindow(self._tip_hwnd, SW_HIDE)

    def _show_context_menu(self, hwnd):
        menu = u32.CreatePopupMenu()
        u32.AppendMenuW(menu, MF_STRING, 1, "Open Switcher")
        u32.AppendMenuW(menu, MF_STRING, 2, "Refresh Usage")
        u32.AppendMenuW(menu, MF_STRING, 3, "Hide Widget")
        pt = POINT()
        u32.GetCursorPos(ctypes.byref(pt))
        u32.SetForegroundWindow(hwnd)
        cmd = u32.TrackPopupMenu(menu, TPM_RETURNCMD | TPM_NONOTIFY, pt.x, pt.y, 0, hwnd, None)
        u32.DestroyMenu(menu)
        if cmd == 1:
            threading.Thread(target=self.api.toggle, daemon=True).start()
        elif cmd == 2:
            threading.Thread(target=lambda: (self.api.get_accounts(fetch_usage=True), self.notify_updated(True)), daemon=True).start()
        elif cmd == 3:
            self.set_visible(False)

    def _run_loop(self):
        hinst = k32.GetModuleHandleW(None)
        orb_cls = "AGSwitcherFloatingOrb"
        tip_cls = "AGSwitcherFloatingTip"

        def orb_proc(hwnd, msg, wp, lp):
            if msg == WM_LBUTTONDOWN:
                pt = POINT()
                u32.GetCursorPos(ctypes.byref(pt))
                self._dragging = True
                self._drag_moved = False
                self._drag_start = (pt.x, pt.y)
                self._win_start = (self._x, self._y)
                self._hide_tooltip()
                u32.SetCapture(hwnd)
                return 0
            if msg == WM_MOUSEMOVE:
                if self._dragging:
                    pt = POINT()
                    u32.GetCursorPos(ctypes.byref(pt))
                    dx = pt.x - self._drag_start[0]
                    dy = pt.y - self._drag_start[1]
                    if abs(dx) >= 4 or abs(dy) >= 4:
                        self._drag_moved = True
                    rect = self._agy_rect if self._agy_rect else _get_work_area()
                    self._x, self._y = self._clamp_to_rect(
                        self._win_start[0] + dx,
                        self._win_start[1] + dy,
                        rect,
                    )
                    u32.SetWindowPos(hwnd, HWND_TOP, self._x, self._y, 0, 0, SWP_NOSIZE | SWP_NOACTIVATE)
                else:
                    if not self._tracking_leave:
                        tme = TRACKMOUSEEVENT(ctypes.sizeof(TRACKMOUSEEVENT), TME_LEAVE, hwnd, 0)
                        u32.TrackMouseEvent(ctypes.byref(tme))
                        self._tracking_leave = True
                    if not self._hovering:
                        self._hovering = True
                        self._show_tooltip()
                return 0
            if msg == WM_MOUSELEAVE:
                self._tracking_leave = False
                self._hovering = False
                self._hide_tooltip()
                return 0
            if msg == WM_LBUTTONUP:
                if self._dragging:
                    self._dragging = False
                    u32.ReleaseCapture()
                    if self._drag_moved:
                        if self._agy_rect:
                            sc = self._scale or 1.0
                            self._rel_x = int(round((self._x - self._agy_rect[0]) / sc))
                            self._rel_y = int(round((self._y - self._agy_rect[1]) / sc))
                        s = self.api._load_settings()
                        if self._rel_x is not None and self._rel_y is not None:
                            s["widget_rel_x"] = self._rel_x
                            s["widget_rel_y"] = self._rel_y
                        self.api._save_settings(s)
                    else:
                        threading.Thread(target=self.api.toggle, daemon=True).start()
                return 0
            if msg == WM_RBUTTONUP:
                self._hide_tooltip()
                self._show_context_menu(hwnd)
                return 0
            if msg == WM_APP_REFRESH:
                if self._visible:
                    self._refresh_from_api(force=bool(wp))
                return 0
            if msg == WM_TIMER:
                if wp == TIMER_REFRESH:
                    if self._visible and self._shown_now:
                        self._refresh_from_api(force=False)
                elif wp == TIMER_LIVE_FETCH:
                    if self._visible and self._shown_now:
                        self._trigger_live_fetch(force=False)
                elif wp == TIMER_FOLLOW:
                    self._sync_to_antigravity()
                return 0
            if msg in (WM_DPICHANGED, WM_DISPLAYCHANGE):
                self._sync_to_antigravity()
                return 0
            if msg == WM_DESTROY:
                for hh in self._event_hooks:
                    if hh:
                        u32.UnhookWinEvent(hh)
                self._event_hooks.clear()
                u32.PostQuitMessage(0)
                return 0
            return u32.DefWindowProcW(hwnd, msg, wp, lp)

        def tip_proc(hwnd, msg, wp, lp):
            return u32.DefWindowProcW(hwnd, msg, wp, lp)

        self._wndproc_ref = WNDPROC(orb_proc)
        self._tip_wndproc_ref = WNDPROC(tip_proc)

        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.hCursor = u32.LoadCursorW(0, IDC_HAND)
        wc.lpszClassName = orb_cls
        u32.RegisterClassExW(ctypes.byref(wc))

        wc_t = WNDCLASSEXW()
        wc_t.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc_t.lpfnWndProc = self._tip_wndproc_ref
        wc_t.hInstance = hinst
        wc_t.hCursor = u32.LoadCursorW(0, IDC_ARROW)
        wc_t.lpszClassName = tip_cls
        u32.RegisterClassExW(ctypes.byref(wc_t))

        ex_orb = WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
        ex_tip = WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TRANSPARENT

        self._orb_hwnd = u32.CreateWindowExW(
            ex_orb, orb_cls, "AGWidget", WS_POPUP,
            self._x, self._y, self._orb_size, self._orb_size, 0, 0, hinst, None,
        )
        self._tip_hwnd = u32.CreateWindowExW(
            ex_tip, tip_cls, "AGWidgetTip", WS_POPUP,
            0, 0, 220, 90, 0, 0, hinst, None,
        )

        self._update_dpi_scale()
        self._refresh_from_api(force=True)
        self._sync_to_antigravity()

        # Event-driven hooks so focus/minimize/move changes sync immediately without timer flicker.
        def _on_win_event(h_hook, event, hwnd, id_obj, id_child, thread_id, event_time):
            if event == EVENT_OBJECT_LOCATIONCHANGE:
                if id_obj != OBJID_WINDOW or not hwnd or hwnd != self._agy_hwnd:
                    return
            self._sync_to_antigravity()

        self._winevent_proc_ref = WINEVENTPROC(_on_win_event)
        hook_flags = WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS
        for ev_min, ev_max in (
            (EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_FOREGROUND),
            (EVENT_SYSTEM_MINIMIZESTART, EVENT_SYSTEM_MINIMIZEEND),
            (EVENT_OBJECT_LOCATIONCHANGE, EVENT_OBJECT_LOCATIONCHANGE),
        ):
            hh = u32.SetWinEventHook(ev_min, ev_max, 0, self._winevent_proc_ref, 0, 0, hook_flags)
            if hh:
                self._event_hooks.append(hh)

        u32.SetTimer(self._orb_hwnd, TIMER_REFRESH, 5000, None)
        u32.SetTimer(self._orb_hwnd, TIMER_LIVE_FETCH, 30000, None)
        u32.SetTimer(self._orb_hwnd, TIMER_FOLLOW, 200, None)
        self._trigger_live_fetch(force=True)
        self._ready.set()

        msg = wintypes.MSG()
        while u32.GetMessageW(ctypes.byref(msg), 0, 0, 0) > 0:
            u32.TranslateMessage(ctypes.byref(msg))
            u32.DispatchMessageW(ctypes.byref(msg))
