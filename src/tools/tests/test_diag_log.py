"""diag_log 黑盒：启用条件、启动行、资源快照、未捕获异常写入 diag.log。"""

from __future__ import annotations

import faulthandler
import sys
import threading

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
