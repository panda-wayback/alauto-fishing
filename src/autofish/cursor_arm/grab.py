"""读取系统当前光标位图（mss 截不到系统合成光标）。"""

from __future__ import annotations

import sys
import threading
from contextlib import nullcontext
from io import BytesIO
from types import SimpleNamespace

import numpy as np


def grab_system_cursor() -> np.ndarray | None:
    """当前系统光标 RGBA uint8 (H,W,4)；失败 None。

    游戏把鼠标换成漂形时，通常改的是系统光标；mss 画面截屏不含该层。
    """
    if sys.platform == "darwin":
        return _grab_macos()
    if sys.platform == "win32":
        return _grab_windows()
    return None


def grab_around_cursor(size: int = 100) -> np.ndarray | None:
    """兼容旧调用：改为返回系统光标 RGB（忽略 size）。

    新代码请用 grab_system_cursor。
    """
    rgba = grab_system_cursor()
    if rgba is None:
        return None
    return np.ascontiguousarray(rgba[..., :3])


def _autorelease_pool():
    """PyObjC 的 autorelease 池；后台线程不建池则 Cocoa 返回的对象永远不释放。"""
    try:
        import objc  # type: ignore[import-untyped]
    except ImportError:
        return nullcontext()
    return objc.autorelease_pool()


def _grab_macos() -> np.ndarray | None:
    try:
        from AppKit import NSCursor
        from PIL import Image
    except ImportError:
        return None
    try:
        with _autorelease_pool():
            cur = NSCursor.currentSystemCursor()
            if cur is None:
                return None
            img = cur.image()
            if img is None:
                return None
            tiff = img.TIFFRepresentation()
            if tiff is None:
                return None
            # bytes(NSData) 在 PyObjC 下每次泄漏整份数据；memoryview 复制一次即可释放
            with memoryview(tiff) as mv:
                raw = mv.tobytes()
        pil = Image.open(BytesIO(raw))
        arr = np.asarray(pil.convert("RGBA"), dtype=np.uint8)
        if arr.ndim != 3 or arr.shape[0] < 4 or arr.shape[1] < 4:
            return None
        return np.ascontiguousarray(arr)
    except Exception:
        return None


# ---- Windows ----

_WIN_SIDE = 64
_WIN_API: SimpleNamespace | None = None


def _win_api() -> SimpleNamespace:
    """加载并一次性声明 Win32 函数签名。

    64 位进程里，未声明 argtypes / restype 时句柄会被按 32 位有符号截断，
    GDI 句柄释放失败，高频调用下句柄数只增不减。
    """
    global _WIN_API
    if _WIN_API is not None:
        return _WIN_API

    import ctypes
    from ctypes import wintypes

    HANDLE = wintypes.HANDLE  # HDC / HBITMAP / HGDIOBJ / HICON 等都是指针宽度
    BOOL = wintypes.BOOL
    INT = ctypes.c_int
    UINT = wintypes.UINT

    class CURSORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("hCursor", HANDLE),
            ("ptScreenPos", wintypes.POINT),
        ]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", wintypes.LONG),
            ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    class BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", BITMAPINFOHEADER)]

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

    def fn(lib, name, restype, argtypes):
        f = getattr(lib, name)
        f.restype = restype
        f.argtypes = argtypes
        return f

    _WIN_API = SimpleNamespace(
        CURSORINFO=CURSORINFO,
        BITMAPINFO=BITMAPINFO,
        BITMAPINFOHEADER=BITMAPINFOHEADER,
        RECT=wintypes.RECT,
        GetCursorInfo=fn(user32, "GetCursorInfo", BOOL, [ctypes.POINTER(CURSORINFO)]),
        GetDC=fn(user32, "GetDC", HANDLE, [HANDLE]),
        ReleaseDC=fn(user32, "ReleaseDC", INT, [HANDLE, HANDLE]),
        FillRect=fn(user32, "FillRect", INT, [HANDLE, ctypes.POINTER(wintypes.RECT), HANDLE]),
        DrawIconEx=fn(
            user32,
            "DrawIconEx",
            BOOL,
            [HANDLE, INT, INT, HANDLE, INT, INT, UINT, HANDLE, UINT],
        ),
        CreateCompatibleDC=fn(gdi32, "CreateCompatibleDC", HANDLE, [HANDLE]),
        CreateCompatibleBitmap=fn(gdi32, "CreateCompatibleBitmap", HANDLE, [HANDLE, INT, INT]),
        SelectObject=fn(gdi32, "SelectObject", HANDLE, [HANDLE, HANDLE]),
        DeleteObject=fn(gdi32, "DeleteObject", BOOL, [HANDLE]),
        DeleteDC=fn(gdi32, "DeleteDC", BOOL, [HANDLE]),
        GetStockObject=fn(gdi32, "GetStockObject", HANDLE, [INT]),
        GetDIBits=fn(
            gdi32,
            "GetDIBits",
            INT,
            [HANDLE, HANDLE, UINT, UINT, ctypes.c_void_p, ctypes.POINTER(BITMAPINFO), UINT],
        ),
    )
    return _WIN_API


# 进程内只建一次的内存 DC 与位图；之后每次抓取不再新增任何 GDI 对象。
_WIN_CACHE: SimpleNamespace | None = None
_WIN_LOCK = threading.Lock()


def _create_win_cache(api: SimpleNamespace) -> SimpleNamespace | None:
    """建内存 DC 并选入 64×64 位图；任一步失败则清理已建对象并返回 None。"""
    side = _WIN_SIDE
    hdc = api.GetDC(None)
    if not hdc:
        return None
    mem = None
    bmp = None
    try:
        mem = api.CreateCompatibleDC(hdc)
        bmp = api.CreateCompatibleBitmap(hdc, side, side)
        if not mem or not bmp:
            raise OSError("CreateCompatibleDC / CreateCompatibleBitmap 失败")
        if not api.SelectObject(mem, bmp):
            raise OSError("SelectObject 失败")
    except Exception:
        # 先删 DC 再删位图：位图此时未被任何 DC 选中
        if mem:
            api.DeleteDC(mem)
        if bmp:
            api.DeleteObject(bmp)
        return None
    finally:
        api.ReleaseDC(None, hdc)
    return SimpleNamespace(mem=mem, bmp=bmp)


def _win_cache(api: SimpleNamespace) -> SimpleNamespace | None:
    global _WIN_CACHE
    if _WIN_CACHE is None:
        _WIN_CACHE = _create_win_cache(api)
    return _WIN_CACHE


def _release_win_cache() -> None:
    """释放缓存的 DC 与位图（测试与进程退出前使用）。"""
    global _WIN_CACHE
    cache, _WIN_CACHE = _WIN_CACHE, None
    if cache is None or _WIN_API is None:
        return
    _WIN_API.DeleteDC(cache.mem)
    _WIN_API.DeleteObject(cache.bmp)


def _grab_windows() -> np.ndarray | None:
    """在缓存的内存 DC 里画系统光标并读回像素。

    每次调用不创建、不删除 GDI 对象；失败只丢这一帧，缓存保留。
    """
    import ctypes

    try:
        api = _win_api()
    except Exception:
        return None

    ci = api.CURSORINFO()
    ci.cbSize = ctypes.sizeof(api.CURSORINFO)
    if not api.GetCursorInfo(ctypes.pointer(ci)) or not ci.hCursor:
        return None

    side = _WIN_SIDE
    with _WIN_LOCK:
        cache = _win_cache(api)
        if cache is None:
            return None
        try:
            # 白底再画光标，便于看清
            rect = api.RECT(0, 0, side, side)
            api.FillRect(cache.mem, ctypes.pointer(rect), api.GetStockObject(0))  # WHITE_BRUSH
            api.DrawIconEx(cache.mem, 0, 0, ci.hCursor, side, side, 0, None, 0x0003)  # DI_NORMAL

            bmi = api.BITMAPINFO()
            bmi.bmiHeader.biSize = ctypes.sizeof(api.BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = side
            bmi.bmiHeader.biHeight = -side  # top-down
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32
            bmi.bmiHeader.biCompression = 0
            buf = (ctypes.c_ubyte * (side * side * 4))()
            api.GetDIBits(
                cache.mem,
                cache.bmp,
                0,
                side,
                ctypes.cast(buf, ctypes.c_void_p),
                ctypes.pointer(bmi),
                0,
            )
            bgra = np.frombuffer(bytes(buf), dtype=np.uint8).reshape(side, side, 4)
        except Exception:
            return None
    rgba = np.empty_like(bgra)
    rgba[..., 0] = bgra[..., 2]
    rgba[..., 1] = bgra[..., 1]
    rgba[..., 2] = bgra[..., 0]
    rgba[..., 3] = bgra[..., 3]
    return np.ascontiguousarray(rgba)
