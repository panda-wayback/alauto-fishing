"""运行诊断日志：未捕获异常、原生崩溃堆栈、周期资源快照、界面卡死堆栈 → data_root()/diag.log。

默认只在冻结运行（打包 exe / .app）或设置 ALBN_DIAG=1 时启用，开发与测试不改全局钩子。
"""

from __future__ import annotations

import faulthandler
import os
import sys
import threading
import time
import traceback
from pathlib import Path

from common.paths import data_root

LOG_NAME = "diag.log"

_lock = threading.Lock()
_installed = False
_fault_file = None


def log_path() -> Path:
    return data_root() / LOG_NAME


def is_enabled() -> bool:
    env = os.environ.get("ALBN_DIAG", "").strip().lower()
    if env in ("1", "true", "yes", "on"):
        return True
    if env in ("0", "false", "no", "off"):
        return False
    return bool(getattr(sys, "frozen", False))


def _stamp() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def write_line(text: str) -> None:
    """追加一段文本；任何 IO 错误都吞掉，日志不能反过来拖垮程序。"""
    try:
        path = log_path()
        with _lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as f:
                f.write(text if text.endswith("\n") else text + "\n")
    except Exception:  # noqa: BLE001
        pass


def install() -> Path | None:
    """启用诊断：faulthandler + 未捕获异常钩子。重复调用无副作用。"""
    global _installed, _fault_file
    if _installed or not is_enabled():
        return None
    _installed = True
    path = log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # faulthandler 直接写 fd，文件对象必须保持存活
        _fault_file = path.open("a", encoding="utf-8", buffering=1)
        faulthandler.enable(file=_fault_file, all_threads=True)
    except Exception:  # noqa: BLE001
        _fault_file = None
    write_line(
        f"\n===== 启动 {_stamp()} pid={os.getpid()} "
        f"python={sys.version.split()[0]} platform={sys.platform} ====="
    )

    prev_hook = sys.excepthook

    def _excepthook(exc_type, exc, tb) -> None:
        write_line(
            f"\n[{_stamp()}] 未捕获异常\n"
            + "".join(traceback.format_exception(exc_type, exc, tb))
        )
        prev_hook(exc_type, exc, tb)

    sys.excepthook = _excepthook

    prev_thread_hook = threading.excepthook

    def _thread_hook(args) -> None:
        if args.exc_type is SystemExit:
            return prev_thread_hook(args)
        name = args.thread.name if args.thread is not None else "?"
        write_line(
            f"\n[{_stamp()}] 线程异常 thread={name}\n"
            + "".join(
                traceback.format_exception(
                    args.exc_type, args.exc_value, args.exc_traceback
                )
            )
        )
        prev_thread_hook(args)

    threading.excepthook = _thread_hook
    return path


def _win_stats() -> str:
    import ctypes
    from ctypes import wintypes

    class _PMC(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    k32 = ctypes.WinDLL("kernel32")
    u32 = ctypes.WinDLL("user32")
    psapi = ctypes.WinDLL("psapi")
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.GetCurrentProcess.argtypes = []
    u32.GetGuiResources.restype = wintypes.DWORD
    u32.GetGuiResources.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
    psapi.GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_PMC),
        wintypes.DWORD,
    ]
    proc = k32.GetCurrentProcess()
    gdi = u32.GetGuiResources(proc, 0)  # GR_GDIOBJECTS
    user = u32.GetGuiResources(proc, 1)  # GR_USEROBJECTS
    pmc = _PMC()
    pmc.cb = ctypes.sizeof(_PMC)
    ws_mb = pe_mb = 0.0
    if psapi.GetProcessMemoryInfo(proc, ctypes.byref(pmc), pmc.cb):
        ws_mb = pmc.WorkingSetSize / 1048576.0
        pe_mb = pmc.PagefileUsage / 1048576.0
    return f"gdi={gdi} user={user} ws={ws_mb:.0f}MB commit={pe_mb:.0f}MB"


def _posix_stats() -> str:
    try:
        import resource

        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # macOS 单位为字节，Linux 为 KB
        mb = rss / 1048576.0 if sys.platform == "darwin" else rss / 1024.0
        return f"peak_rss={mb:.0f}MB"
    except Exception:  # noqa: BLE001
        return ""


def _stats_text() -> str:
    parts = [f"threads={threading.active_count()}"]
    try:
        if sys.platform == "win32":
            parts.append(_win_stats())
        else:
            parts.append(_posix_stats())
    except Exception as exc:  # noqa: BLE001
        parts.append(f"stats_error={exc!r}")
    return " ".join(p for p in parts if p)


def snapshot_text() -> str:
    return f"[{_stamp()}] 快照 " + _stats_text()


def write_snapshot() -> None:
    """已启用时才写一行资源快照。"""
    if not _installed:
        return
    write_line(snapshot_text())


# ---- 界面卡死看门狗 ----

_ui_beat = 0.0
_stall_s = 5.0
_watchdog: threading.Thread | None = None
_watchdog_stop = threading.Event()


def thread_stacks_text() -> str:
    """所有线程当前的 Python 调用栈（带线程名）。"""
    names = {t.ident: t.name for t in threading.enumerate()}
    parts = []
    for ident, frame in sys._current_frames().items():
        parts.append(
            f"--- 线程 {names.get(ident, '?')} ({ident}) ---\n"
            + "".join(traceback.format_stack(frame))
        )
    return "\n".join(parts)


def ui_heartbeat() -> None:
    """界面线程定时调用；超过 stall_s 未调用即视为界面无响应。"""
    global _ui_beat
    _ui_beat = time.monotonic()
    if _watchdog is not None and _fault_file is not None:
        # 兜底：界面线程卡在 C 调用里且占着 GIL 时，Python 看门狗跑不起来，
        # faulthandler 的计时线程不需要 GIL，仍能把各线程堆栈写进日志
        try:
            faulthandler.dump_traceback_later(
                _stall_s, repeat=False, file=_fault_file
            )
        except Exception:  # noqa: BLE001
            pass


def start_ui_watchdog(
    *, stall_s: float = 5.0, poll_s: float = 1.0, repeat_s: float = 30.0
) -> bool:
    """已启用诊断时启动看门狗线程；返回是否启动。"""
    global _watchdog, _stall_s
    if not _installed or (_watchdog is not None and _watchdog.is_alive()):
        return False
    _stall_s = float(stall_s)
    _watchdog_stop.clear()
    _watchdog = threading.Thread(
        target=_watch_loop,
        args=(float(stall_s), float(poll_s), float(repeat_s)),
        name="diag-ui-watchdog",
        daemon=True,
    )
    ui_heartbeat()
    _watchdog.start()
    return True


def stop_ui_watchdog() -> None:
    global _watchdog
    _watchdog_stop.set()
    t, _watchdog = _watchdog, None
    try:
        faulthandler.cancel_dump_traceback_later()
    except Exception:  # noqa: BLE001
        pass
    if t is not None and t is not threading.current_thread():
        t.join(timeout=2.0)


def _watch_loop(stall_s: float, poll_s: float, repeat_s: float) -> None:
    stall_start: float | None = None
    last_dump = 0.0
    while not _watchdog_stop.wait(poll_s):
        now = time.monotonic()
        beat = _ui_beat
        lag = now - beat
        if lag >= stall_s:
            if stall_start is None:
                stall_start = beat
            if last_dump < stall_start or now - last_dump >= repeat_s:
                last_dump = now
                write_line(
                    f"\n[{_stamp()}] 界面无响应 {lag:.1f}s · {_stats_text()}\n"
                    + thread_stacks_text()
                )
        elif stall_start is not None:
            write_line(f"[{_stamp()}] 界面恢复 · 卡顿约 {beat - stall_start:.1f}s")
            stall_start = None
