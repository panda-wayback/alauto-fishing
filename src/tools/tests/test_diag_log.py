"""diag_log 黑盒：启用条件、启动行、资源快照、未捕获异常写入 diag.log。"""

from __future__ import annotations

import faulthandler
import sys
import threading
import time

import pytest

from tools import diag_log


@pytest.fixture
def diag_env(tmp_path, monkeypatch):
    monkeypatch.setattr(diag_log, "data_root", lambda: tmp_path)
    monkeypatch.setattr(diag_log, "_installed", False)
    monkeypatch.setattr(diag_log, "_fault_file", None)
    monkeypatch.setenv("ALBN_DIAG", "1")
    prev_exc = sys.excepthook
    prev_thread = threading.excepthook
    yield tmp_path
    diag_log.stop_ui_watchdog()
    sys.excepthook = prev_exc
    threading.excepthook = prev_thread
    if diag_log._fault_file is not None:
        faulthandler.disable()
        diag_log._fault_file.close()
        diag_log._fault_file = None


def test_disabled_by_env_writes_nothing(diag_env, monkeypatch):
    monkeypatch.setenv("ALBN_DIAG", "0")
    assert diag_log.install() is None
    diag_log.write_snapshot()
    assert not (diag_env / diag_log.LOG_NAME).exists()


def test_install_writes_start_line_and_snapshot(diag_env):
    path = diag_log.install()
    assert path == diag_env / diag_log.LOG_NAME
    diag_log.write_snapshot()
    text = path.read_text(encoding="utf-8")
    assert "启动" in text
    assert "快照" in text
    assert "threads=" in text


def test_install_is_idempotent(diag_env):
    diag_log.install()
    hook = sys.excepthook
    assert diag_log.install() is None
    assert sys.excepthook is hook


def test_uncaught_exception_is_appended_and_forwarded(diag_env, monkeypatch):
    forwarded: list = []
    monkeypatch.setattr(sys, "excepthook", lambda *a: forwarded.append(a))
    diag_log.install()
    try:
        raise ValueError("boom-main")
    except ValueError:
        sys.excepthook(*sys.exc_info())
    text = (diag_env / diag_log.LOG_NAME).read_text(encoding="utf-8")
    assert "未捕获异常" in text
    assert "ValueError: boom-main" in text
    assert len(forwarded) == 1


def test_thread_exception_is_appended(diag_env, monkeypatch):
    forwarded: list = []
    monkeypatch.setattr(threading, "excepthook", lambda args: forwarded.append(args))
    diag_log.install()

    def _boom() -> None:
        raise RuntimeError("boom-thread")

    t = threading.Thread(target=_boom, name="capture-x")
    t.start()
    t.join()
    text = (diag_env / diag_log.LOG_NAME).read_text(encoding="utf-8")
    assert "线程异常" in text
    assert "capture-x" in text
    assert "RuntimeError: boom-thread" in text
    assert len(forwarded) == 1


def test_write_line_swallows_io_errors(monkeypatch, tmp_path):
    blocked = tmp_path / "file-not-dir"
    blocked.write_text("x", encoding="utf-8")
    monkeypatch.setattr(diag_log, "data_root", lambda: blocked)
    diag_log.write_line("should not raise")


def _wait_for(path, needle: str, timeout_s: float = 3.0) -> str:
    deadline = time.time() + timeout_s
    text = ""
    while time.time() < deadline:
        if path.exists():
            text = path.read_text(encoding="utf-8", errors="replace")
            if needle in text:
                return text
        time.sleep(0.02)
    raise AssertionError(f"日志里没有出现 {needle!r}:\n{text}")


def _ui_busy_marker(seconds: float) -> None:
    time.sleep(seconds)


def test_watchdog_not_started_when_disabled(diag_env, monkeypatch):
    monkeypatch.setenv("ALBN_DIAG", "0")
    diag_log.install()
    assert diag_log.start_ui_watchdog() is False


def test_watchdog_dumps_stacks_on_stall_and_logs_recovery(diag_env):
    path = diag_log.install()
    assert diag_log.start_ui_watchdog(stall_s=0.2, poll_s=0.05, repeat_s=60.0)
    assert diag_log.start_ui_watchdog() is False  # 已在运行
    _ui_busy_marker(0.6)  # 主线程「卡住」，期间不发心跳
    text = _wait_for(path, "界面无响应")
    assert "threads=" in text
    assert "diag-ui-watchdog" in text
    # 卡住时主线程的调用栈指向卡住的函数
    assert "_ui_busy_marker" in text
    # faulthandler 兜底转储（不依赖 GIL）也写进同一个文件
    assert "Timeout" in text
    diag_log.ui_heartbeat()
    text = _wait_for(path, "界面恢复")
    # 同一次卡顿只报一次（repeat_s 很长）
    assert text.count("界面无响应") == 1


def test_watchdog_silent_while_heartbeat_continues(diag_env):
    path = diag_log.install()
    diag_log.start_ui_watchdog(stall_s=0.3, poll_s=0.05, repeat_s=60.0)
    for _ in range(10):
        diag_log.ui_heartbeat()
        time.sleep(0.05)
    diag_log.stop_ui_watchdog()
    text = path.read_text(encoding="utf-8")
    assert "界面无响应" not in text
    assert "Timeout" not in text

