"""On-demand Windows Session-1 desktop control bridge for TaemongWay.

Runs windowless under pythonw.exe inside the logged-in user's interactive
desktop session. Binds strictly to 127.0.0.1 with a per-session bearer token
and shuts down automatically after an idle timeout or explicit /shutdown.
"""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse

# 1. Per-Monitor DPI awareness MUST be set before any GUI / Win32 screen calls.
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

from PIL import Image, ImageDraw, ImageFont, ImageGrab
import win32con
import win32gui
import win32process

VERSION = "1.0.0"

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _anonymous_ = ("_u",)
    _fields_ = [
        ("type", wintypes.DWORD),
        ("_u", _INPUT_UNION),
    ]


user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
user32.SendInput.restype = wintypes.UINT
user32.OpenInputDesktop.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
user32.OpenInputDesktop.restype = wintypes.HANDLE
user32.CloseDesktop.argtypes = (wintypes.HANDLE,)
user32.CloseDesktop.restype = wintypes.BOOL
user32.OpenClipboard.argtypes = (wintypes.HWND,)
user32.OpenClipboard.restype = wintypes.BOOL
user32.CloseClipboard.argtypes = ()
user32.CloseClipboard.restype = wintypes.BOOL
user32.EmptyClipboard.argtypes = ()
user32.EmptyClipboard.restype = wintypes.BOOL
user32.SetClipboardData.argtypes = (wintypes.UINT, wintypes.HANDLE)
user32.SetClipboardData.restype = wintypes.HANDLE
kernel32.GlobalAlloc.argtypes = (wintypes.UINT, ctypes.c_size_t)
kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
kernel32.GlobalLock.argtypes = (wintypes.HGLOBAL,)
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = (wintypes.HGLOBAL,)
kernel32.GlobalUnlock.restype = wintypes.BOOL
kernel32.GlobalFree.argtypes = (wintypes.HGLOBAL,)
kernel32.GlobalFree.restype = wintypes.HGLOBAL
kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.QueryFullProcessImageNameW.argtypes = (
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
)
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL


VK_MAP = {
    "backspace": 0x08, "bs": 0x08,
    "tab": 0x09,
    "enter": 0x0D, "return": 0x0D,
    "shift": 0x10, "lshift": 0xA0, "rshift": 0xA1,
    "ctrl": 0x11, "control": 0x11, "lctrl": 0xA2, "rctrl": 0xA3,
    "alt": 0x12, "menu": 0x12, "lalt": 0xA4, "ralt": 0xA5,
    "pause": 0x13, "capslock": 0x14,
    "esc": 0x1B, "escape": 0x1B,
    "space": 0x20, " ": 0x20,
    "pageup": 0x21, "pgup": 0x21,
    "pagedown": 0x22, "pgdn": 0x22,
    "end": 0x23, "home": 0x24,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "printscreen": 0x2C, "insert": 0x2D, "ins": 0x2D,
    "delete": 0x2E, "del": 0x2E,
    "win": 0x5B, "lwin": 0x5B, "rwin": 0x5C, "meta": 0x5B, "super": 0x5B,
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73,
    "f5": 0x74, "f6": 0x75, "f7": 0x76, "f8": 0x77,
    "f9": 0x78, "f10": 0x79, "f11": 0x7A, "f12": 0x7B,
    "hangul": 0x15, "hanja": 0x19,
    "-": 0xBD, "=": 0xBB, "[": 0xDB, "]": 0xDD, "\\": 0xDC,
    ";": 0xBA, "'": 0xDE, ",": 0xBC, ".": 0xBE, "/": 0xBF, "`": 0xC0,
}
for _ch in "abcdefghijklmnopqrstuvwxyz":
    VK_MAP[_ch] = ord(_ch.upper())
for _ch in "0123456789":
    VK_MAP[_ch] = ord(_ch)

EXTENDED_VKS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C, 0xA3, 0xA5}


def _send_inputs(items: list[INPUT]) -> None:
    if not items:
        return
    arr = (INPUT * len(items))(*items)
    user32.SendInput(len(items), arr, ctypes.sizeof(INPUT))


def is_desktop_locked() -> bool:
    hdesk = user32.OpenInputDesktop(0, False, 0x0100)  # DESKTOP_SWITCHDESKTOP
    if not hdesk:
        return True
    user32.CloseDesktop(hdesk)
    return False


def get_screen_metrics() -> dict:
    vx = user32.GetSystemMetrics(76)
    vy = user32.GetSystemMetrics(77)
    vw = user32.GetSystemMetrics(78)
    vh = user32.GetSystemMetrics(79)
    pw = user32.GetSystemMetrics(0)
    ph = user32.GetSystemMetrics(1)
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return {
        "primary": [0, 0, pw, ph],
        "virtual": [vx, vy, vw, vh],
        "cursor": [pt.x, pt.y],
    }


def _proc_name(pid: int) -> str:
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(512)
        size = wintypes.DWORD(512)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return Path(buf.value).stem
        return ""
    finally:
        kernel32.CloseHandle(h)


def list_windows() -> list[dict]:
    fg = win32gui.GetForegroundWindow()
    results = []

    def _cb(hwnd, _):
        if not win32gui.IsWindowVisible(hwnd):
            return True
        title = win32gui.GetWindowText(hwnd) or ""
        if not title.strip():
            return True
        rect = win32gui.GetWindowRect(hwnd)
        w = rect[2] - rect[0]
        h = rect[3] - rect[1]
        if w <= 1 or h <= 1:
            return True
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        results.append({
            "hwnd": int(hwnd),
            "pid": int(pid),
            "process": _proc_name(pid),
            "title": title,
            "rect": [rect[0], rect[1], w, h],
            "minimized": bool(win32gui.IsIconic(hwnd)),
            "foreground": bool(hwnd == fg),
        })
        return True

    win32gui.EnumWindows(_cb, None)
    return results


def find_window(hwnd: int | None = None, process: str | None = None, title: str | None = None) -> dict | None:
    wins = list_windows()
    if hwnd is not None:
        for w in wins:
            if w["hwnd"] == int(hwnd):
                return w
        return None
    proc_q = (process or "").strip().lower()
    title_q = (title or "").strip().lower()
    if not proc_q and not title_q:
        for w in wins:
            if w["foreground"]:
                return w
        return wins[0] if wins else None
    for w in wins:
        if proc_q and proc_q not in w["process"].lower():
            continue
        if title_q and title_q not in w["title"].lower():
            continue
        return w
    return None


def focus_window(hwnd: int) -> dict:
    if not win32gui.IsWindow(hwnd):
        raise ValueError(f"invalid hwnd: {hwnd}")
    if win32gui.IsIconic(hwnd):
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        time.sleep(0.08)
    fg = win32gui.GetForegroundWindow()
    cur_tid = kernel32.GetCurrentThreadId()
    fg_tid = win32process.GetWindowThreadProcessId(fg)[0] if fg else 0
    tgt_tid = win32process.GetWindowThreadProcessId(hwnd)[0]
    attached_fg = False
    attached_tgt = False
    try:
        if fg_tid and fg_tid != cur_tid:
            attached_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
        if tgt_tid and tgt_tid != cur_tid:
            attached_tgt = bool(user32.AttachThreadInput(cur_tid, tgt_tid, True))
        win32gui.BringWindowToTop(hwnd)
        try:
            win32gui.SetForegroundWindow(hwnd)
        except Exception:
            pass
        if win32gui.GetForegroundWindow() != hwnd:
            # Fallback: hold Alt only during SetForegroundWindow if Windows blocked focus.
            _key_vk(0x12, down=True)
            try:
                win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
                win32gui.SetForegroundWindow(hwnd)
            except Exception:
                pass
            finally:
                _key_vk(0x12, down=False)
    finally:
        if attached_tgt:
            user32.AttachThreadInput(cur_tid, tgt_tid, False)
        if attached_fg:
            user32.AttachThreadInput(cur_tid, fg_tid, False)
    time.sleep(0.12)
    rect = win32gui.GetWindowRect(hwnd)
    _, pid = win32process.GetWindowThreadProcessId(hwnd)
    return {
        "hwnd": int(hwnd),
        "pid": int(pid),
        "process": _proc_name(pid),
        "title": win32gui.GetWindowText(hwnd) or "",
        "rect": [rect[0], rect[1], rect[2] - rect[0], rect[3] - rect[1]],
        "foreground": bool(win32gui.GetForegroundWindow() == hwnd),
    }


def _to_abs_coords(x: int, y: int) -> tuple[int, int]:
    vx = user32.GetSystemMetrics(76)
    vy = user32.GetSystemMetrics(77)
    vw = max(1, user32.GetSystemMetrics(78))
    vh = max(1, user32.GetSystemMetrics(79))
    ax = int(round((x - vx) * 65535 / max(1, vw - 1)))
    ay = int(round((y - vy) * 65535 / max(1, vh - 1)))
    return max(0, min(65535, ax)), max(0, min(65535, ay))


def mouse_move(x: int, y: int) -> None:
    ax, ay = _to_abs_coords(x, y)
    inp = INPUT(
        type=INPUT_MOUSE,
        mi=MOUSEINPUT(
            dx=ax,
            dy=ay,
            mouseData=0,
            dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
            time=0,
            dwExtraInfo=0,
        ),
    )
    _send_inputs([inp])
    user32.SetCursorPos(int(x), int(y))


def _mouse_button_flags(button: str) -> tuple[int, int]:
    b = (button or "left").lower()
    if b == "right":
        return MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
    if b == "middle":
        return MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP
    return MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP


def _key_vk(vk: int, down: bool) -> None:
    flags = 0 if down else KEYEVENTF_KEYUP
    if vk in EXTENDED_VKS:
        flags |= KEYEVENTF_EXTENDEDKEY
    inp = INPUT(
        type=INPUT_KEYBOARD,
        ki=KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=0),
    )
    _send_inputs([inp])


def mouse_click(x: int, y: int, button: str = "left", clicks: int = 1, modifiers: list[str] | None = None) -> None:
    down_f, up_f = _mouse_button_flags(button)
    mod_vks = [VK_MAP[m.lower()] for m in (modifiers or []) if m.lower() in VK_MAP]
    mouse_move(x, y)
    time.sleep(0.03)
    for vk in mod_vks:
        _key_vk(vk, True)
    try:
        for i in range(max(1, int(clicks))):
            _send_inputs([
                INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(0, 0, 0, down_f, 0, 0)),
                INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(0, 0, 0, up_f, 0, 0)),
            ])
            if i + 1 < clicks:
                time.sleep(0.06)
    finally:
        for vk in reversed(mod_vks):
            _key_vk(vk, False)


def mouse_drag(x1: int, y1: int, x2: int, y2: int, button: str = "left", duration: float = 0.25) -> None:
    down_f, up_f = _mouse_button_flags(button)
    mouse_move(x1, y1)
    time.sleep(0.04)
    _send_inputs([INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(0, 0, 0, down_f, 0, 0))])
    try:
        steps = max(4, min(40, int(duration * 60)))
        for i in range(1, steps + 1):
            t = i / steps
            cx = int(round(x1 + (x2 - x1) * t))
            cy = int(round(y1 + (y2 - y1) * t))
            mouse_move(cx, cy)
            time.sleep(max(0.005, duration / steps))
    finally:
        _send_inputs([INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(0, 0, 0, up_f, 0, 0))])


def mouse_scroll(clicks: int, x: int | None = None, y: int | None = None, horizontal: bool = False) -> None:
    if x is not None and y is not None:
        mouse_move(x, y)
        time.sleep(0.03)
    flag = MOUSEEVENTF_HWHEEL if horizontal else MOUSEEVENTF_WHEEL
    delta = int(clicks) * 120
    _send_inputs([INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(0, 0, ctypes.c_uint32(delta).value, flag, 0, 0))])


def set_clipboard_text(text: str) -> None:
    data = (text + "\x00").encode("utf-16le")
    for _ in range(15):
        if user32.OpenClipboard(None):
            try:
                user32.EmptyClipboard()
                hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
                if not hmem:
                    raise MemoryError("GlobalAlloc failed")
                ptr = kernel32.GlobalLock(hmem)
                if not ptr:
                    kernel32.GlobalFree(hmem)
                    raise MemoryError("GlobalLock failed")
                try:
                    ctypes.memmove(ptr, data, len(data))
                finally:
                    kernel32.GlobalUnlock(hmem)
                if not user32.SetClipboardData(CF_UNICODETEXT, hmem):
                    kernel32.GlobalFree(hmem)
                    raise OSError("SetClipboardData failed")
                return
            finally:
                user32.CloseClipboard()
        time.sleep(0.03)
    raise OSError("Could not open clipboard")


def send_hotkey(keys_spec: str) -> None:
    parts = [p.strip().lower() for p in keys_spec.split("+") if p.strip()]
    if not parts:
        raise ValueError("empty keys")
    vks = []
    for p in parts:
        if p not in VK_MAP:
            raise ValueError(f"unknown key: {p}")
        vks.append(VK_MAP[p])
    for vk in vks:
        _key_vk(vk, True)
        time.sleep(0.015)
    for vk in reversed(vks):
        _key_vk(vk, False)
        time.sleep(0.015)


def type_unicode(text: str, delay_ms: int = 8) -> None:
    delay = max(0, int(delay_ms)) / 1000.0
    for ch in text:
        if ch == "\r":
            continue
        if ch == "\n":
            send_hotkey("enter")
            continue
        utf16 = ch.encode("utf-16le")
        for i in range(0, len(utf16), 2):
            code_unit = int.from_bytes(utf16[i:i + 2], "little")
            _send_inputs([
                INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(0, code_unit, KEYEVENTF_UNICODE, 0, 0)),
                INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(0, code_unit, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, 0, 0)),
            ])
        if delay:
            time.sleep(delay)


def paste_text(text: str, clear_first: bool = False, submit: bool = False) -> None:
    set_clipboard_text(text)
    time.sleep(0.03)
    if clear_first:
        send_hotkey("ctrl+a")
        time.sleep(0.04)
    send_hotkey("ctrl+v")
    time.sleep(0.06)
    if submit:
        send_hotkey("enter")
        time.sleep(0.05)


def _draw_grid(img: Image.Image, origin_x: int, origin_y: int) -> Image.Image:
    out = img.convert("RGBA")
    overlay = Image.new("RGBA", out.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font = ImageFont.load_default()
    w, h = out.size
    step = 100
    start_x = ((origin_x + step - 1) // step) * step
    for sx in range(start_x, origin_x + w, step):
        lx = sx - origin_x
        major = (sx % 200 == 0)
        color = (255, 60, 60, 120) if major else (255, 60, 60, 55)
        draw.line([(lx, 0), (lx, h)], fill=color, width=1)
        if major:
            label = str(sx)
            draw.rectangle([lx + 2, 2, lx + 2 + len(label) * 7 + 4, 16], fill=(0, 0, 0, 180))
            draw.text((lx + 4, 4), label, fill=(255, 255, 0, 255), font=font)
    start_y = ((origin_y + step - 1) // step) * step
    for sy in range(start_y, origin_y + h, step):
        ly = sy - origin_y
        major = (sy % 200 == 0)
        color = (255, 60, 60, 120) if major else (255, 60, 60, 55)
        draw.line([(0, ly), (w, ly)], fill=color, width=1)
        if major:
            label = str(sy)
            draw.rectangle([2, ly + 2, 2 + len(label) * 7 + 4, ly + 16], fill=(0, 0, 0, 180))
            draw.text((4, ly + 4), label, fill=(255, 255, 0, 255), font=font)
    return Image.alpha_composite(out, overlay).convert("RGB")


def capture_screenshot(params: dict) -> tuple[bytes, str, dict]:
    metrics = get_screen_metrics()
    vx, vy, vw, vh = metrics["virtual"]
    pw, ph = metrics["primary"][2], metrics["primary"][3]
    mode = (params.get("mode") or "primary").lower()

    target_win = None
    if mode == "window":
        hwnd = int(params["hwnd"]) if params.get("hwnd") else None
        target_win = find_window(hwnd=hwnd, process=params.get("process"), title=params.get("title"))
        if not target_win:
            raise ValueError("matching window not found")
        if params.get("focus") in ("1", "true", "yes"):
            target_win = focus_window(target_win["hwnd"])
        x, y, w, h = target_win["rect"]
        x1 = max(vx, x)
        y1 = max(vy, y)
        x2 = min(vx + vw, x + w)
        y2 = min(vy + vh, y + h)
    elif mode == "region":
        x = int(params["x"])
        y = int(params["y"])
        w = int(params["w"])
        h = int(params["h"])
        x1 = max(vx, x)
        y1 = max(vy, y)
        x2 = min(vx + vw, x + w)
        y2 = min(vy + vh, y + h)
    elif mode == "all":
        x1, y1, x2, y2 = vx, vy, vx + vw, vy + vh
    else:
        x1, y1, x2, y2 = 0, 0, pw, ph

    if x2 <= x1 or y2 <= y1:
        raise ValueError("empty capture region")

    img = ImageGrab.grab(bbox=(x1, y1, x2, y2), all_screens=True)
    if params.get("grid") in ("1", "true", "yes"):
        img = _draw_grid(img, x1, y1)

    orig_w, orig_h = img.size
    max_width = int(params.get("max_width") or 0)
    if max_width > 0 and img.width > max_width:
        new_h = max(1, int(round(img.height * max_width / img.width)))
        img = img.resize((max_width, new_h), Image.Resampling.LANCZOS)

    fmt = (params.get("fmt") or "jpg").lower()
    buf = io.BytesIO()
    if fmt == "png":
        img.save(buf, format="PNG", optimize=True)
        ctype = "image/png"
    else:
        quality = max(40, min(95, int(params.get("quality") or 85)))
        img.convert("RGB").save(buf, format="JPEG", quality=quality, optimize=True)
        ctype = "image/jpeg"

    fg_hwnd = win32gui.GetForegroundWindow()
    fg_title = win32gui.GetWindowText(fg_hwnd) if fg_hwnd else ""
    meta = {
        "mode": mode,
        "origin": [x1, y1],
        "capture_size": [orig_w, orig_h],
        "image_size": [img.width, img.height],
        "scale": [round(orig_w / img.width, 4), round(orig_h / img.height, 4)],
        "primary_size": [pw, ph],
        "virtual_rect": [vx, vy, vw, vh],
        "cursor": metrics["cursor"],
        "foreground": {"hwnd": int(fg_hwnd), "title": fg_title},
    }
    if target_win:
        meta["window"] = target_win
    return buf.getvalue(), ctype, meta


def inspect_ui_tree(params: dict) -> dict:
    import uiautomation as auto

    hwnd = int(params["hwnd"]) if params.get("hwnd") else None
    target = find_window(hwnd=hwnd, process=params.get("process"), title=params.get("title"))
    if not target:
        raise ValueError("matching window not found")
    max_depth = max(1, min(12, int(params.get("depth") or 6)))
    limit = max(10, min(400, int(params.get("limit") or 120)))

    interesting = {
        "ButtonControl", "EditControl", "HyperlinkControl", "TabItemControl",
        "MenuItemControl", "CheckBoxControl", "RadioButtonControl", "ComboBoxControl",
        "ListItemControl", "TreeItemControl", "DocumentControl", "TextControl",
        "SplitButtonControl", "SliderControl", "DataItemControl",
    }
    elements = []
    deadline = time.monotonic() + 5.0
    with auto.UIAutomationInitializerInThread():
        root = auto.ControlFromHandle(target["hwnd"])
        if not root:
            raise RuntimeError("UIA control not found for hwnd")
        queue = [(root, 0)]
        visited = 0
        while queue and len(elements) < limit and time.monotonic() < deadline:
            ctrl, depth = queue.pop(0)
            visited += 1
            if visited > 1500:
                break
            try:
                ctype = ctrl.ControlTypeName or ""
                name = (ctrl.Name or "").strip()
                aid = (ctrl.AutomationId or "").strip()
                rect = ctrl.BoundingRectangle
                w = rect.right - rect.left if rect else 0
                h = rect.bottom - rect.top if rect else 0
                offscreen = bool(ctrl.IsOffscreen)
                enabled = bool(ctrl.IsEnabled)
            except Exception:
                continue

            if depth > 0 and not offscreen and w > 2 and h > 2:
                if ctype in interesting and (name or aid or ctype in ("EditControl", "ButtonControl", "ComboBoxControl")):
                    elements.append({
                        "idx": len(elements) + 1,
                        "type": ctype.removesuffix("Control"),
                        "name": name[:120],
                        "automation_id": aid[:80],
                        "rect": [rect.left, rect.top, w, h],
                        "center": [rect.left + w // 2, rect.top + h // 2],
                        "enabled": enabled,
                    })

            if depth < max_depth:
                try:
                    for child in ctrl.GetChildren():
                        queue.append((child, depth + 1))
                except Exception:
                    pass

    return {"ok": True, "window": target, "count": len(elements), "elements": elements}


def handle_file_dialog(path_str: str, timeout: float = 5.0) -> dict:
    import uiautomation as auto

    if not path_str or not path_str.strip():
        raise ValueError("path is required")
    deadline = time.monotonic() + max(1.0, float(timeout))
    dialog_hwnd = None

    while time.monotonic() < deadline:
        found = []

        def _cb(hwnd, _):
            if win32gui.IsWindowVisible(hwnd) and win32gui.GetClassName(hwnd) == "#32770":
                found.append(hwnd)
            return True

        win32gui.EnumWindows(_cb, None)
        if found:
            dialog_hwnd = found[0]
            break
        time.sleep(0.15)

    if not dialog_hwnd:
        return {"ok": False, "error": "file_dialog_not_found"}

    focus_window(dialog_hwnd)
    time.sleep(0.1)

    used_uia = False
    with auto.UIAutomationInitializerInThread():
        dlg = auto.ControlFromHandle(dialog_hwnd)
        if dlg:
            edit = dlg.EditControl(AutomationId="1148")
            if edit.Exists(1.5):
                try:
                    edit.Click(simulateMove=False)
                except Exception:
                    edit.SetFocus()
                time.sleep(0.08)
                paste_text(path_str, clear_first=True, submit=False)
                time.sleep(0.1)
                open_btn = dlg.ButtonControl(AutomationId="1")
                if open_btn.Exists(1.0):
                    open_btn.Click(simulateMove=False)
                else:
                    send_hotkey("enter")
                used_uia = True

    if not used_uia:
        # Fallback: Alt+N jumps to File name field in Korean/English Windows dialogs.
        send_hotkey("alt+n")
        time.sleep(0.1)
        paste_text(path_str, clear_first=True, submit=True)

    closed = False
    close_deadline = time.monotonic() + 4.0
    while time.monotonic() < close_deadline:
        if not win32gui.IsWindow(dialog_hwnd) or not win32gui.IsWindowVisible(dialog_hwnd):
            closed = True
            break
        time.sleep(0.12)

    return {"ok": closed, "closed": closed, "used_uia": used_uia, "path": path_str}


def find_ego_browser() -> str:
    candidates = [
        Path(r"C:\Program Files\Citro Labs\ego lite\Application\Current\ego-browser.exe"),
        Path(os.environ.get("USERPROFILE") or Path.home()) / ".local" / "share" / "ego" / "active_version_dir" / "ego-browser.exe",
    ]
    for p in candidates:
        if p.is_file():
            return str(p)
    found = shutil.which("ego-browser")
    if found:
        return found
    raise FileNotFoundError("ego-browser.exe not found on this PC")


def run_ego_browser(args: list[str], script: str | None = None, timeout: float = 120.0) -> dict:
    ego_bin = find_ego_browser()
    allowed_heads = {"skill", "nodejs", "--version", "-v", "help"}
    if not args or args[0] not in allowed_heads:
        raise ValueError(f"unsupported ego-browser subcommand: {args[:1]}")
    cmd = [ego_bin, *args]
    stdin_bytes = script.encode("utf-8") if script is not None else None
    t0 = time.monotonic()
    p = subprocess.run(
        cmd,
        input=stdin_bytes,
        capture_output=True,
        timeout=max(5.0, min(300.0, float(timeout))),
        creationflags=0x08000000,  # CREATE_NO_WINDOW
    )
    return {
        "ok": p.returncode == 0,
        "returncode": p.returncode,
        "elapsed_s": round(time.monotonic() - t0, 2),
        "stdout": p.stdout.decode("utf-8", "replace"),
        "stderr": p.stderr.decode("utf-8", "replace"),
    }


class BridgeState:
    def __init__(self, token: str, idle_timeout: int, state_path: Path, log_path: Path):
        self.token = token
        self.idle_timeout = max(30, int(idle_timeout))
        self.state_path = state_path
        self.log_path = log_path
        self.started_at = time.monotonic()
        self.last_activity = self.started_at
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.ego_lock = threading.Lock()
        self.server: ThreadingHTTPServer | None = None

    def touch(self) -> None:
        self.last_activity = time.monotonic()

    def log(self, msg: str) -> None:
        try:
            ts = time.strftime("%Y-%m-%d %H:%M:%S")
            with self.log_path.open("a", encoding="utf-8") as f:
                f.write(f"[{ts}] {msg}\n")
        except Exception:
            pass

    def shutdown_async(self) -> None:
        self.stop_event.set()
        srv = self.server
        if srv is not None:
            threading.Thread(target=srv.shutdown, daemon=True).start()


def make_handler(state: BridgeState):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            state.log(fmt % args)

        def _check_auth(self) -> bool:
            got = self.headers.get("X-Bridge-Token", "")
            if not hmac.compare_digest(got, state.token):
                self._send_json(403, {"ok": False, "error": "forbidden"})
                return False
            state.touch()
            return True

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            if length > 2_000_000:
                raise ValueError("body too large")
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def _send_json(self, code: int, obj: dict) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_bytes(self, code: int, data: bytes, content_type: str, extra_headers: dict | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if not self._check_auth():
                return
            parsed = urllib.parse.urlsplit(self.path)
            params = {k: v[-1] for k, v in urllib.parse.parse_qs(parsed.query).items()}
            try:
                if parsed.path == "/health":
                    now = time.monotonic()
                    metrics = get_screen_metrics()
                    fg = win32gui.GetForegroundWindow()
                    self._send_json(200, {
                        "ok": True,
                        "version": VERSION,
                        "pid": os.getpid(),
                        "uptime_s": round(now - state.started_at, 1),
                        "idle_remaining_s": round(max(0.0, state.idle_timeout - (now - state.last_activity)), 1),
                        "locked": is_desktop_locked(),
                        "metrics": metrics,
                        "foreground": {"hwnd": int(fg), "title": win32gui.GetWindowText(fg) if fg else ""},
                    })
                    return
                if parsed.path == "/windows":
                    self._send_json(200, {"ok": True, "windows": list_windows()})
                    return
                if parsed.path == "/screenshot":
                    if is_desktop_locked():
                        self._send_json(423, {"ok": False, "error": "screen_locked"})
                        return
                    with state.lock:
                        img_bytes, ctype, meta = capture_screenshot(params)
                    self._send_bytes(
                        200,
                        img_bytes,
                        ctype,
                        {"X-Capture-Meta": json.dumps(meta, ensure_ascii=True)},
                    )
                    return
                if parsed.path == "/ui-tree":
                    if is_desktop_locked():
                        self._send_json(423, {"ok": False, "error": "screen_locked"})
                        return
                    with state.lock:
                        res = inspect_ui_tree(params)
                    self._send_json(200, res)
                    return
                self._send_json(404, {"ok": False, "error": "not_found"})
            except Exception as exc:
                state.log("GET error: " + traceback.format_exc())
                self._send_json(500, {"ok": False, "error": str(exc)})

        def do_POST(self):
            if not self._check_auth():
                return
            parsed = urllib.parse.urlsplit(self.path)
            try:
                body = self._read_json()
                if parsed.path == "/shutdown":
                    self._send_json(200, {"ok": True, "stopping": True})
                    state.shutdown_async()
                    return
                if parsed.path == "/ego":
                    args = body.get("args") or ["nodejs"]
                    if not isinstance(args, list) or not all(isinstance(x, str) for x in args):
                        raise ValueError("args must be list of strings")
                    script = body.get("script")
                    timeout = float(body.get("timeout", 120.0))
                    with state.ego_lock:
                        res = run_ego_browser(args, script=script, timeout=timeout)
                    state.touch()
                    self._send_json(200, res)
                    return
                if is_desktop_locked():
                    self._send_json(423, {"ok": False, "error": "screen_locked"})
                    return
                with state.lock:
                    if parsed.path == "/focus":
                        w = find_window(hwnd=body.get("hwnd"), process=body.get("process"), title=body.get("title"))
                        if not w:
                            self._send_json(404, {"ok": False, "error": "window_not_found"})
                            return
                        info = focus_window(w["hwnd"])
                        self._send_json(200, {"ok": True, "window": info})
                        return
                    if parsed.path == "/mouse":
                        act = (body.get("action") or "click").lower()
                        if act == "move":
                            mouse_move(int(body["x"]), int(body["y"]))
                        elif act == "click":
                            mouse_click(
                                int(body["x"]),
                                int(body["y"]),
                                button=body.get("button", "left"),
                                clicks=int(body.get("clicks", 1)),
                                modifiers=body.get("modifiers") or [],
                            )
                        elif act == "drag":
                            mouse_drag(
                                int(body["x1"]),
                                int(body["y1"]),
                                int(body["x2"]),
                                int(body["y2"]),
                                button=body.get("button", "left"),
                                duration=float(body.get("duration", 0.25)),
                            )
                        elif act == "scroll":
                            mouse_scroll(
                                int(body["clicks"]),
                                x=int(body["x"]) if body.get("x") is not None else None,
                                y=int(body["y"]) if body.get("y") is not None else None,
                                horizontal=bool(body.get("horizontal", False)),
                            )
                        else:
                            raise ValueError(f"unknown mouse action: {act}")
                        self._send_json(200, {"ok": True, "action": act, "metrics": get_screen_metrics()})
                        return
                    if parsed.path == "/keyboard":
                        act = (body.get("action") or "paste").lower()
                        if act == "paste":
                            paste_text(
                                str(body.get("text", "")),
                                clear_first=bool(body.get("clear_first", False)),
                                submit=bool(body.get("submit", False)),
                            )
                        elif act == "type":
                            type_unicode(str(body.get("text", "")), delay_ms=int(body.get("delay_ms", 8)))
                        elif act == "key":
                            send_hotkey(str(body.get("keys", "")))
                        else:
                            raise ValueError(f"unknown keyboard action: {act}")
                        self._send_json(200, {"ok": True, "action": act})
                        return
                    if parsed.path == "/file-dialog":
                        res = handle_file_dialog(str(body.get("path", "")), timeout=float(body.get("timeout", 5.0)))
                        self._send_json(200 if res.get("ok") else 409, res)
                        return
                self._send_json(404, {"ok": False, "error": "not_found"})
            except Exception as exc:
                state.log("POST error: " + traceback.format_exc())
                self._send_json(500, {"ok": False, "error": str(exc)})

    return Handler


def _watchdog(state: BridgeState) -> None:
    while not state.stop_event.wait(5.0):
        if time.monotonic() - state.last_activity >= state.idle_timeout:
            state.log("Idle timeout reached; shutting down.")
            state.shutdown_async()
            return


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--idle-timeout", type=int, default=600)
    ap.add_argument("--state-dir", default=str(Path(os.environ.get("LOCALAPPDATA", ".")) / "Taemong"))
    args = ap.parse_args()

    state_dir = Path(args.state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    state_path = state_dir / "desktop_bridge.json"
    log_path = state_dir / "desktop_bridge.log"
    log_path.write_text("", encoding="utf-8")

    token = secrets.token_hex(32)
    state = BridgeState(token=token, idle_timeout=args.idle_timeout, state_path=state_path, log_path=log_path)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
    srv.daemon_threads = True
    state.server = srv
    port = srv.server_address[1]

    tmp_path = state_path.with_suffix(".tmp")
    payload = {
        "version": VERSION,
        "pid": os.getpid(),
        "port": port,
        "token": token,
        "started_at": time.time(),
        "idle_timeout": state.idle_timeout,
    }
    tmp_path.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp_path, state_path)
    state.log(f"Started on 127.0.0.1:{port} pid={os.getpid()} idle={state.idle_timeout}s")

    threading.Thread(target=_watchdog, args=(state,), daemon=True).start()
    try:
        srv.serve_forever(poll_interval=0.5)
    finally:
        srv.server_close()
        try:
            if state_path.exists():
                cur = json.loads(state_path.read_text(encoding="utf-8"))
                if cur.get("pid") == os.getpid():
                    state_path.unlink(missing_ok=True)
        except Exception:
            pass
        state.log("Stopped cleanly.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
