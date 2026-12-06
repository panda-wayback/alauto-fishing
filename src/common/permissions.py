"""运行权限：截屏 / 控鼠状态查询与授权引导（macOS + Windows）。"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from dataclasses import dataclass


@dataclass(frozen=True)
class PermissionStatus:
    """跨平台权限快照。"""

    platform: str  # "darwin" | "win32" | other
    screen_ok: bool | None
    """截屏是否可用；None=未知。"""
    screen_label: str
    input_ok: bool | None
    """控鼠相关是否就绪；None=未知。"""
    input_label: str
    is_admin: bool | None
    """Windows 是否管理员；其它平台 None。"""


# Windows 权限栏探测：曾经成功后，连续失败才改判异常（弱机瞬时 BitBlt 不误报）；
# 从未成功过则一次失败即异常（缺 mss / 真挂了）。
_PROBE_FAIL_NEED = 3
_probe_fail_streak = 0
_probe_sticky_ok = False
_probe_ever_ok = False


def current_status() -> PermissionStatus:
    if sys.platform == "darwin":
        return _status_macos()
    if sys.platform == "win32":
        return _status_windows()
    return PermissionStatus(
        platform=sys.platform,
        screen_ok=None,
        screen_label="本平台未做权限检测",
        input_ok=None,
        input_label="本平台未做权限检测",
        is_admin=None,
    )


def request_screen_access() -> str:
    """引导屏幕/截屏授权。返回给用户看的短句。"""
    if sys.platform == "darwin":
        _macos_request_screen()
        _macos_open_screen_settings()
        return "已请求屏幕录制授权，并打开系统设置；勾选本程序后返回。"
    if sys.platform == "win32":
        ok = _probe_screen_grab_raw()
        _set_probe_sticky(ok)
        return "截屏测试成功。" if ok else "截屏测试失败：检查杀软或显示驱动。"
    return "当前系统无需专门的屏幕隐私授权。"


def request_input_access() -> str:
    """引导控鼠/辅助功能授权。返回短句。"""
    if sys.platform == "darwin":
        _macos_request_accessibility(prompt=True)
        _macos_open_accessibility_settings()
        return "已弹出辅助功能授权，并打开系统设置；勾选本程序后返回。"
    if sys.platform == "win32":
        if _windows_is_admin():
            return "已是管理员，可直接控鼠；若仍无效，检查杀软。"
        if restart_as_admin():
            return "已请求以管理员重新启动，请在 UAC 中确认。"
        return "提权重启失败；请右键本程序「以管理员身份运行」。"
    return "当前系统无辅助功能开关。"


def reset_macos_tcc(
    bundle_ids: tuple[str, ...] | None = None,
) -> str:
    """
    尝试清除本应用 TCC 记录并打开系统设置。
    仅 macOS；从 App 内调用可能部分失败，仍会打开设置页。
    """
    if sys.platform != "darwin":
        return "仅 macOS 支持清理授权。"
    ids = bundle_ids or (
        "com.albn.autofish",
        "com.albn.autofish.dev",
    )
    ok_n = 0
    fail_n = 0
    for bid in ids:
        for svc in ("Accessibility", "ScreenCapture"):
            try:
                r = subprocess.run(
                    ["tccutil", "reset", svc, bid],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if r.returncode == 0:
                    ok_n += 1
                else:
                    fail_n += 1
            except Exception:
                fail_n += 1
    _macos_open_screen_settings()
    _macos_open_accessibility_settings()
    return (
        f"已尝试清理 TCC（成功 {ok_n}，跳过/失败 {fail_n}），并打开系统设置。"
        "请删掉旧的 Albn Autofish 条目 → 完全退出本程序 → 再打开 → 重新授权。"
    )


def restart_as_admin() -> bool:
    """
    Windows：以管理员重新启动当前进程。
    成功拉起新进程返回 True（调用方应退出旧进程）；其它平台 False。
    """
    if sys.platform != "win32":
        return False
    if _windows_is_admin():
        return True
    try:
        import ctypes

        exe = sys.executable
        if getattr(sys, "frozen", False):
            params = " ".join(f'"{a}"' for a in sys.argv[1:])
            rc = ctypes.windll.shell32.ShellExecuteW(
                None, "runas", exe, params or None, None, 1
            )
        else:
            script = os.path.abspath(sys.argv[0])
            args = " ".join([f'"{script}"', *[f'"{a}"' for a in sys.argv[1:]]])
            rc = ctypes.windll.shell32.ShellExecuteW(
                None, "runas", exe, args, None, 1
            )
        return int(rc) > 32
    except Exception:
        return False


# ---- macOS ----


def _status_macos() -> PermissionStatus:
    screen = _macos_screen_trusted()
    access = _macos_accessibility_trusted()
    return PermissionStatus(
        platform="darwin",
        screen_ok=screen,
        screen_label="屏幕录制已授权" if screen else "屏幕录制未授权",
        input_ok=access,
        input_label="辅助功能已授权" if access else "辅助功能未授权",
        is_admin=None,
    )


def _macos_screen_trusted() -> bool:
    try:
        from Quartz import (  # type: ignore[import-untyped]
            CGPreflightScreenCaptureAccess,
        )

        return bool(CGPreflightScreenCaptureAccess())
    except Exception:
        return _probe_screen_grab()


def _macos_request_screen() -> None:
    try:
        from Quartz import (  # type: ignore[import-untyped]
            CGRequestScreenCaptureAccess,
        )

        CGRequestScreenCaptureAccess()
    except Exception:
        _probe_screen_grab()


def _macos_accessibility_trusted() -> bool:
    try:
        from ApplicationServices import (  # type: ignore[import-untyped]
            AXIsProcessTrusted,
        )

        return bool(AXIsProcessTrusted())
    except Exception:
        try:
            from Quartz import AXIsProcessTrusted  # type: ignore[import-untyped]

            return bool(AXIsProcessTrusted())
        except Exception:
            return False


def _macos_request_accessibility(*, prompt: bool) -> bool:
    try:
        from ApplicationServices import (  # type: ignore[import-untyped]
            AXIsProcessTrustedWithOptions,
            kAXTrustedCheckOptionPrompt,
        )
        from Foundation import NSDictionary  # type: ignore[import-untyped]

        opts = NSDictionary.dictionaryWithDictionary_(
            {kAXTrustedCheckOptionPrompt: bool(prompt)}
        )
        return bool(AXIsProcessTrustedWithOptions(opts))
    except Exception:
        return _macos_accessibility_trusted()


def _macos_open_screen_settings() -> None:
    urls = (
        "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
        "x-apple.systempreferences:com.apple.settings.PrivacySecurity.extension",
    )
    for url in urls:
        try:
            subprocess.run(["open", url], check=False)
            return
        except Exception:
            continue


def _macos_open_accessibility_settings() -> None:
    urls = (
        "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
        "x-apple.systempreferences:com.apple.settings.PrivacySecurity.extension",
    )
    for url in urls:
        try:
            subprocess.run(["open", url], check=False)
            return
        except Exception:
            continue


# ---- Windows ----


def _status_windows() -> PermissionStatus:
    admin = _windows_is_admin()
    screen = _probe_screen_grab()
    return PermissionStatus(
        platform="win32",
        screen_ok=screen,
        screen_label="截屏可用" if screen else "截屏异常",
        input_ok=True,
        input_label=(
            "已是管理员（利于控鼠）"
            if admin
            else "正常使用功能需要管理员权限(鼠标操作权限)"
        ),
        is_admin=admin,
    )


def _windows_is_admin() -> bool:
    try:
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


_probe_lock = threading.Lock()
_probe_sct = None  # 复用的 mss 会话；每次探测新建会反复申请 GDI 对象


def _drop_probe_session() -> None:
    """丢弃并关闭复用的 mss 会话；下次探测会重建。"""
    global _probe_sct
    sct, _probe_sct = _probe_sct, None
    if sct is None:
        return
    try:
        sct.close()
    except Exception:  # noqa: BLE001
        pass


def _reset_probe_sticky_for_tests() -> None:
    """测试用：清探测迟滞状态。"""
    global _probe_fail_streak, _probe_sticky_ok, _probe_ever_ok
    _probe_fail_streak = 0
    _probe_sticky_ok = False
    _probe_ever_ok = False
    _drop_probe_session()


def _set_probe_sticky(ok: bool) -> None:
    global _probe_fail_streak, _probe_sticky_ok, _probe_ever_ok
    if ok:
        _probe_fail_streak = 0
        _probe_sticky_ok = True
        _probe_ever_ok = True
        return
    _probe_fail_streak += 1
    if not _probe_ever_ok or _probe_fail_streak >= _PROBE_FAIL_NEED:
        _probe_sticky_ok = False


def _probe_screen_grab() -> bool:
    """带迟滞的探测结果：供权限栏；曾成功后的瞬时失败不立刻判异常。"""
    ok = _probe_screen_grab_raw()
    _set_probe_sticky(ok)
    return _probe_sticky_ok


def _probe_screen_grab_raw() -> bool:
    """在主屏内截一小块。虚拟桌面左上角可能落在显示器之间的空隙，不能用来判断。

    复用同一个 mss 会话（带锁）；出错时丢弃会话，单次探测内最多试两次。
    """
    global _probe_sct
    try:
        import mss
    except Exception:
        return False
    with _probe_lock:
        for _ in range(2):
            try:
                if _probe_sct is None:
                    _probe_sct = mss.mss()
                sct = _probe_sct
                mons = list(sct.monitors)
                mon = mons[1] if len(mons) > 1 else mons[0]
                width = min(16, int(mon["width"]))
                height = min(16, int(mon["height"]))
                if width <= 0 or height <= 0:
                    continue
                shot = sct.grab(
                    {
                        "left": int(mon["left"]),
                        "top": int(mon["top"]),
                        "width": width,
                        "height": height,
                    }
                )
                if shot is not None and int(shot.width) > 0:
                    return True
            except Exception:
                _drop_probe_session()
                continue
    return False
    for _ in range(2):
        try:
            with mss.mss() as sct:
                mons = list(sct.monitors)
                mon = mons[1] if len(mons) > 1 else mons[0]
                width = min(16, int(mon["width"]))
                height = min(16, int(mon["height"]))
                if width <= 0 or height <= 0:
                    continue
                shot = sct.grab(
                    {
                        "left": int(mon["left"]),
                        "top": int(mon["top"]),
                        "width": width,
                        "height": height,
                    }
                )
                if shot is not None and int(shot.width) > 0:
                    return True
        except Exception:
            continue
    return False
