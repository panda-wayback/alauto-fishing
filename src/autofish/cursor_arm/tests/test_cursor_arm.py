"""cursor_arm 黑盒：光标位图认漂 + grab mock + Watcher。"""

from __future__ import annotations

import time

import numpy as np
import pytest

from autofish.cursor_arm import (
    CursorArmWatcher,
    classify_cursor_shape,
    grab_around_cursor,
    grab_system_cursor,
    see_fishing_hook,
    see_surface_bobber,
)
from common.paths import assets_dir


def _blob(h: int, w: int, cy: int, cx: int, r: int) -> np.ndarray:
    yy, xx = np.ogrid[:h, :w]
    return (yy - cy) ** 2 + (xx - cx) ** 2 <= r * r


def _bobber_rgba() -> np.ndarray:
    img = np.zeros((80, 80, 4), dtype=np.uint8)
    # 蓝底半透明不算漂
    img[..., 2] = 160
    img[..., 3] = 0
    m = _blob(80, 80, 55, 40, 14)
    img[m] = (230, 220, 200, 255)
    m = _blob(80, 80, 42, 40, 8)
    img[m] = (200, 40, 40, 255)
    m = _blob(80, 80, 28, 40, 10)
    img[m] = (240, 180, 40, 255)
    return img


def test_see_surface_bobber_yellow_red_white():
    assert see_surface_bobber(_bobber_rgba()) is True


def _golden_icon_wrong_order_rgba() -> np.ndarray:
    """同样凑够黄/红/白三色占比，但纵向顺序与漂形相反（模拟系统光标主题图标误判）。"""
    img = np.zeros((80, 80, 4), dtype=np.uint8)
    img[..., 2] = 160
    img[..., 3] = 0
    # 白肚在最上、红带居中、黄羽在最下：与真漂（黄→红→白）顺序相反
    m = _blob(80, 80, 25, 40, 14)
    img[m] = (230, 220, 200, 255)
    m = _blob(80, 80, 42, 40, 8)
    img[m] = (200, 40, 40, 255)
    m = _blob(80, 80, 55, 40, 10)
    img[m] = (240, 180, 40, 255)
    return img


def test_see_surface_bobber_golden_icon_wrong_order_false():
    assert see_surface_bobber(_golden_icon_wrong_order_rgba()) is False


def _decorative_icon_low_coverage_rgba() -> np.ndarray:
    """顺序对、三色占比也各自达标，但整图大片是三色之外的不透明装饰色
    （模拟游戏里的篝火 / 可互动提示类图标：火焰顶 + 杯身，外围还有大片
    深色描边与水纹涟漪），合计三色占比明显偏低。
    """
    img = np.zeros((80, 80, 4), dtype=np.uint8)
    # 大片不透明深灰背景/涟漪装饰（非黄/红/肚三色），占满整图
    img[..., 0] = 60
    img[..., 1] = 65
    img[..., 2] = 75
    img[..., 3] = 255
    # 顺序正确的小块黄羽 / 红带 / 乳白肚，但面积相对整图很小
    m = _blob(80, 80, 55, 40, 6)
    img[m] = (230, 220, 200, 255)
    m = _blob(80, 80, 46, 40, 4)
    img[m] = (200, 40, 40, 255)
    m = _blob(80, 80, 32, 40, 9)
    img[m] = (240, 180, 40, 255)
    return img


def test_see_surface_bobber_low_color_coverage_false():
    img = _decorative_icon_low_coverage_rgba()
    # 三色各自占比与顺序都满足，只差「三色合计占比」这一道门槛
    assert see_surface_bobber(img) is False


def test_see_surface_bobber_plain_blue_false():
    img = np.zeros((80, 80, 4), dtype=np.uint8)
    img[..., 0:3] = (40, 90, 160)
    img[..., 3] = 255
    assert see_surface_bobber(img) is False


def test_see_surface_bobber_empty_false():
    assert see_surface_bobber(np.zeros((2, 2, 4), dtype=np.uint8)) is False


def test_see_fishing_hook_template_true_bobber_and_blue_false():
    from PIL import Image

    path = assets_dir() / "cursor_arm" / "fishing_hook.png"
    assert path.is_file()
    hook = np.asarray(Image.open(path).convert("RGBA"), dtype=np.uint8)
    assert see_fishing_hook(hook) is True
    assert classify_cursor_shape(hook) == "hook"
    assert classify_cursor_shape(_bobber_rgba()) == "bobber"
    assert see_fishing_hook(_bobber_rgba()) is False
    blue = np.zeros((80, 80, 4), dtype=np.uint8)
    blue[..., 0:3] = (40, 90, 160)
    blue[..., 3] = 255
    assert see_fishing_hook(blue) is False
    assert classify_cursor_shape(blue) == "other"


def test_grab_system_cursor_mocked(monkeypatch):
    from autofish.cursor_arm import grab as grab_mod

    fake = np.zeros((32, 32, 4), dtype=np.uint8)
    fake[..., 3] = 255
    monkeypatch.setattr(grab_mod, "_grab_macos", lambda: fake)
    monkeypatch.setattr(grab_mod, "_grab_windows", lambda: None)
    out = grab_system_cursor()
    assert out is fake
    rgb = grab_around_cursor(100)
    assert rgb is not None and rgb.shape == (32, 32, 3)


def test_grab_system_cursor_none(monkeypatch):
    from autofish.cursor_arm import grab as grab_mod

    monkeypatch.setattr(grab_mod, "_grab_macos", lambda: None)
    monkeypatch.setattr(grab_mod, "_grab_windows", lambda: None)
    assert grab_system_cursor() is None


def test_watcher_armed_follows_detect(monkeypatch):
    from autofish.cursor_arm import watcher as wmod

    flips: list[bool] = []
    frames: list[tuple[np.ndarray, bool, str]] = []
    frame = _bobber_rgba()
    monkeypatch.setattr(wmod, "grab_system_cursor", lambda: frame)
    w = CursorArmWatcher(
        interval_s=0.05,
        on_armed_changed=flips.append,
        on_frame=lambda rgb, armed, shape: frames.append((rgb, armed, shape)),
    )
    w.start()
    try:
        assert w.armed is False and w.shape == "other"
        w.set_enabled(True)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not w.armed:
            time.sleep(0.05)
        assert w.armed is True and w.shape == "bobber"
        assert True in flips
        assert frames and frames[-1][1] is True and frames[-1][2] == "bobber"
        assert w.last_frame is not None
        w.set_enabled(False)
        assert w.armed is False and w.shape == "other"
        assert w.last_frame is None
        assert flips[-1] is False
    finally:
        w.stop()
    assert not w.is_running()
    assert w.armed is False


class _FakeWinFn:
    """假的 Win32 函数：记录调用，可按名字定制返回值或抛错。"""

    def __init__(self, dll, name):
        self._dll = dll
        self._name = name
        self.restype = None
        self.argtypes = None

    def __call__(self, *args):
        self._dll.calls.append((self._name, args))
        handler = self._dll.handlers.get(self._name)
        if handler is None:
            return 1
        return handler(*args)


class _FakeWinDLL:
    def __init__(self, handlers, calls, functions):
        self.handlers = handlers
        self.calls = calls
        self._functions = functions

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        fn = _FakeWinFn(self, name)
        self._functions[name] = fn
        return fn


def _install_fake_win32(monkeypatch, handlers):
    import ctypes

    from autofish.cursor_arm import grab as grab_mod

    calls: list = []
    functions: dict = {}

    def fake_windll(name, **_kw):
        return _FakeWinDLL(handlers, calls, functions)

    monkeypatch.setattr(ctypes, "WinDLL", fake_windll, raising=False)
    monkeypatch.setattr(grab_mod, "_WIN_API", None)
    monkeypatch.setattr(grab_mod, "_WIN_CACHE", None)
    return calls, functions


def _win_ok_handlers():
    import ctypes

    def get_cursor_info(ptr):
        ptr.contents.hCursor = 1234  # 有光标
        return 1

    def get_dib(hdc, hbmp, start, lines, buf_ptr, bmi, usage):
        # BGRA 红色（B=0,G=0,R=255,A=255），整幅 64×64
        pattern = bytes([0, 0, 255, 255]) * (64 * 64)
        ctypes.memmove(buf_ptr.value, pattern, len(pattern))
        return 64

    return {
        "GetCursorInfo": get_cursor_info,
        "CreateCompatibleDC": lambda dc: 701,
        "CreateCompatibleBitmap": lambda dc, w, h: 702,
        "SelectObject": lambda dc, obj: 703,  # 返回旧对象
        "GetDC": lambda hwnd: 555,
        "GetDIBits": get_dib,
    }


def _names(calls):
    return [c[0] for c in calls]


def test_grab_windows_returns_rgba(monkeypatch):
    from autofish.cursor_arm import grab as grab_mod

    calls, _ = _install_fake_win32(monkeypatch, _win_ok_handlers())
    out = grab_mod._grab_windows()
    grab_mod._release_win_cache()
    assert out is not None and out.shape == (64, 64, 4)
    assert tuple(out[0, 0]) == (255, 0, 0, 255)  # BGRA → RGBA
    # 不再调用 GetIconInfo：它会白白创建两张位图
    assert "GetIconInfo" not in _names(calls)


def test_grab_windows_reuses_gdi_objects_across_calls(monkeypatch):
    """回归：每次抓取不新增 GDI 对象（DC / 位图只建一次）。"""
    from autofish.cursor_arm import grab as grab_mod

    calls, _ = _install_fake_win32(monkeypatch, _win_ok_handlers())
    for _ in range(50):
        assert grab_mod._grab_windows() is not None
    names = _names(calls)
    assert names.count("CreateCompatibleDC") == 1
    assert names.count("CreateCompatibleBitmap") == 1
    assert names.count("GetDC") == 1
    assert names.count("DeleteDC") == 0
    assert names.count("DeleteObject") == 0
    assert names.count("GetDIBits") == 50
    grab_mod._release_win_cache()


def test_grab_windows_failed_draw_keeps_cache_and_recovers(monkeypatch):
    from autofish.cursor_arm import grab as grab_mod

    handlers = _win_ok_handlers()
    state = {"fail": True}

    def draw(*_args):
        if state["fail"]:
            raise OSError("draw failed")
        return 1

    handlers["DrawIconEx"] = draw
    calls, _ = _install_fake_win32(monkeypatch, handlers)
    assert grab_mod._grab_windows() is None
    assert grab_mod._grab_windows() is None
    state["fail"] = False
    assert grab_mod._grab_windows() is not None
    names = _names(calls)
    # 失败不会新建对象，也不会删掉缓存对象
    assert names.count("CreateCompatibleDC") == 1
    assert names.count("DeleteDC") == 0
    grab_mod._release_win_cache()


def test_grab_windows_cache_creation_failure_cleans_up(monkeypatch):
    from autofish.cursor_arm import grab as grab_mod

    handlers = _win_ok_handlers()
    handlers["CreateCompatibleBitmap"] = lambda dc, w, h: 0  # 位图失败
    calls, _ = _install_fake_win32(monkeypatch, handlers)
    assert grab_mod._grab_windows() is None
    names = _names(calls)
    # 已建的内存 DC 必须删掉，且每个 GetDC 都配 ReleaseDC
    assert ("DeleteDC", (701,)) in calls
    assert names.count("GetDC") == names.count("ReleaseDC") == 1
    assert grab_mod._WIN_CACHE is None


def test_grab_windows_no_cursor_creates_nothing(monkeypatch):
    from autofish.cursor_arm import grab as grab_mod

    handlers = _win_ok_handlers()
    handlers["GetCursorInfo"] = lambda ptr: (setattr(ptr.contents, "hCursor", 0), 1)[1]
    calls, _ = _install_fake_win32(monkeypatch, handlers)
    assert grab_mod._grab_windows() is None
    assert "CreateCompatibleDC" not in _names(calls)


def test_grab_windows_declares_handle_types(monkeypatch):
    """回归：句柄函数必须声明指针宽度的 restype，否则 64 位下句柄被截断。"""
    from ctypes import wintypes

    from autofish.cursor_arm import grab as grab_mod

    _, functions = _install_fake_win32(monkeypatch, _win_ok_handlers())
    grab_mod._grab_windows()
    for name in ("GetDC", "CreateCompatibleDC", "CreateCompatibleBitmap", "SelectObject"):
        assert functions[name].restype is wintypes.HANDLE, name
    for name in ("DeleteObject", "DeleteDC"):
        assert functions[name].restype is wintypes.BOOL, name
    assert functions["SelectObject"].argtypes is not None
