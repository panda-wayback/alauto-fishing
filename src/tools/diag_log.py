"""运行诊断日志：未捕获异常、原生崩溃堆栈、周期资源快照 → data_root()/diag.log。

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


def snapshot_text() -> str:
    parts = [f"threads={threading.active_count()}"]
    try:
        if sys.platform == "win32":
            parts.append(_win_stats())
        else:
            parts.append(_posix_stats())
    except Exception as exc:  # noqa: BLE001
        parts.append(f"stats_error={exc!r}")
    return f"[{_stamp()}] 快照 " + " ".join(p for p in parts if p)


def write_snapshot() -> None:
    """已启用时才写一行资源快照。"""
    if not _installed:
        return
    write_line(snapshot_text())
