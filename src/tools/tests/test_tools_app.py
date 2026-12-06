import json
import os
import runpy
import threading
import time
import warnings
from dataclasses import asdict
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import QApplication, QDialog, QLineEdit, QMessageBox, QPushButton

import autofish.first_click_trigger.paths as fct_paths
import common.expire as expire
import common.license as lic
import common.permissions as perms
from autofish.events.bus import AutofishBus
from autofish.events.topics import CastSessionState
from autofish.first_click_trigger.audio_input import AudioInput
from autofish.locate import (
    BarMark,
    Roi,
    bar_ref_path,
    load_bar_mark,
    load_roi,
    load_roi_source,
    save_roi,
)
from tools import preview_app, shell_config
from tools.preview_app import PreviewApp, launch_ui
from tools.shell_config import ShellSettings, save_shell_settings

ALL_KEYS = set(asdict(ShellSettings()))


class FakeDecide:
    def __init__(self):
        self.ranges = None

    def set_ranges(self, plo, phi, rlo, rhi):
        self.ranges = (plo, phi, rlo, rhi)

    @property
    def current_thresholds(self):
        plo, phi, rlo, rhi = self.ranges or (70.0, 74.0, 76.0, 79.0)
        return (plo + phi) / 2.0, (rlo + rhi) / 2.0


class FakeAct:
    pressed = False
    yielding = False

    def poll(self):
        pass


class FakeAutoCast:
    def __init__(self):
        self.active = False
        self.remaining = 0
        self.batch_total = 0
        self._wait_lo = 3.0
        self._wait_hi = 3.0
        self._full_charge_s = 1.0
        self.cast_ready = None
        self.reel_busy = None

    def start_batch(self, count: int) -> bool:
        if self.active:
            return False
        self.active = True
        n = max(1, min(10, int(count)))
        self.remaining = n
        self.batch_total = n
        return True

    def cancel_batch(self) -> None:
        self.active = False
        self.remaining = 0
        self.batch_total = 0

    def set_full_charge_s(self, seconds: float) -> None:
        self._full_charge_s = float(max(0.05, min(5.0, seconds)))

    def set_cast_ready(self, ready) -> None:
        self.cast_ready = ready

    def set_reel_busy(self, busy) -> None:
        self.reel_busy = busy


class FakeCursorArm:
    """测试用：不截屏、不起线程。"""

    def __init__(
        self, *, interval_s=0.3, size=100, on_armed_changed=None, on_frame=None
    ):
        self._armed = False
        self._shape = "other"
        self._enabled = False
        self._on = on_armed_changed
        self._on_frame = on_frame
        self._last_frame = None
        self.started = False

    @property
    def armed(self) -> bool:
        return self._armed

    @property
    def shape(self) -> str:
        return self._shape

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def last_frame(self):
        return self._last_frame

    def start(self) -> None:
        self.started = True

    def stop(self, timeout: float = 2.0) -> None:
        self.started = False
        self._enabled = False
        was = self._armed
        self._armed = False
        self._shape = "other"
        self._last_frame = None
        if was and self._on is not None:
            self._on(False)

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)
        if not self._enabled:
            self._last_frame = None
            self._shape = "other"
            if self._armed:
                self._armed = False
                if self._on is not None:
                    self._on(False)

    def is_running(self) -> bool:
        return self.started

    def force_armed(self, armed: bool) -> None:
        armed = bool(armed)
        shape = "bobber" if armed else "other"
        if self._armed == armed and self._shape == shape:
            return
        self._armed = armed
        self._shape = shape
        if self._on is not None:
            self._on(armed)

    def force_shape(self, shape: str) -> None:
        shape = str(shape)
        armed = shape == "bobber"
        if self._shape == shape and self._armed == armed:
            return
        self._shape = shape
        self._armed = armed
        if self._on is not None:
            self._on(armed)


class FakePipeline:
    """替代 autofish.AutofishPipeline：只记录调用，不起截屏/控鼠线程。"""

    instances: list["FakePipeline"] = []

    def __init__(self, *, capture_fps=45.0, **_kw):
        self.bus = AutofishBus()
        self.decide = FakeDecide()
        self.act = FakeAct()
        self.auto_cast = FakeAutoCast()
        self.rois = []
        self.monitor_on = False
        self.decide_on = False
        self.act_on = False
        self.auto_cast_on = False
        self.stopped = False
        FakePipeline.instances.append(self)

    def subscribe(self, topic, cb):
        self.bus.subscribe(topic, cb)

    def unsubscribe(self, topic, cb):
        self.bus.unsubscribe(topic, cb)

    def snapshot(self):
        return self.bus.snapshot()

    def set_roi_manual(self, roi):
        self.rois.append(roi)

    def set_decide_ranges(self, plo, phi, rlo, rhi):
        self.decide.set_ranges(plo, phi, rlo, rhi)

    def start_monitor(self):
        self.monitor_on = True

    def stop_monitor(self):
        self.monitor_on = False

    def start_decide(self):
        self.decide_on = True

    def stop_decide(self):
        self.decide_on = False

    def start_act(self):
        self.act_on = True

    def stop_act(self):
        self.act_on = False

    def start_auto_cast(self):
        self.auto_cast_on = True

    def stop_auto_cast(self):
        self.auto_cast_on = False
        self.auto_cast.cancel_batch()

    def start_cast_batch(self, count):
        return self.auto_cast.start_batch(count)

    def cancel_cast_batch(self):
        self.auto_cast.cancel_batch()

    def set_cast_wait_range(self, lo_s, hi_s):
        self.auto_cast._wait_lo = float(lo_s)
        self.auto_cast._wait_hi = float(hi_s)

    def set_cast_full_charge_s(self, seconds: float) -> None:
        self.auto_cast.set_full_charge_s(seconds)

    def stop(self):
        self.monitor_on = self.decide_on = self.act_on = self.auto_cast_on = False
        self.auto_cast.cancel_batch()
        self.stopped = True


@pytest.fixture(scope="module")
def app():
    app = QApplication.instance() or QApplication([])
    # offscreen 缺省字体族 "Sans Serif" 不存在时 Qt 会花数秒枚举别名
    families = set(QFontDatabase.families())
    for fam in ("Helvetica", "Arial", "DejaVu Sans"):
        if fam in families:
            app.setFont(QFont(fam))
            break
    return app


@pytest.fixture
def env(tmp_path, monkeypatch, app):
    data = tmp_path / "data"
    assets = tmp_path / "assets"
    state = tmp_path / "state"
    for d in (data, assets, state):
        d.mkdir()
    # 默认按客户端壳测；需要开发壳时单测自行 setenv
    monkeypatch.delenv("ALBN_DEV_SHELL", raising=False)
    monkeypatch.setattr(shell_config, "data_root", lambda: data)
    monkeypatch.setattr(shell_config, "assets_dir", lambda: assets)
    monkeypatch.setattr(lic, "user_state_root", lambda: state)
    monkeypatch.setattr(lic, "data_root", lambda: data)
    monkeypatch.setattr(expire, "assets_dir", lambda: assets)
    monkeypatch.setattr(fct_paths, "data_root", lambda: data)
    monkeypatch.setattr(fct_paths, "assets_dir", lambda: assets)
    monkeypatch.setattr(fct_paths, "bundle_root", lambda: tmp_path / "bundle")
    monkeypatch.setattr(AudioInput, "list_devices", staticmethod(lambda: []))
    monkeypatch.setattr(
        perms,
        "current_status",
        lambda: perms.PermissionStatus(
            platform="test",
            screen_ok=None,
            screen_label="-",
            input_ok=None,
            input_label="-",
            is_admin=None,
        ),
    )
    monkeypatch.setattr(preview_app, "AutofishPipeline", FakePipeline)
    monkeypatch.setattr(preview_app, "CursorArmWatcher", FakeCursorArm)
    monkeypatch.setattr(preview_app, "os_left_down", lambda: False)
    monkeypatch.setattr(preview_app, "primary_screen_size", lambda: (1600, 1200))
    monkeypatch.setattr(preview_app.CastHotkeyListener, "start", lambda self: None)
    monkeypatch.setattr(preview_app.CastHotkeyListener, "stop", lambda self: None)
    monkeypatch.setattr(preview_app.CastRightClickListener, "start", lambda self: None)
    monkeypatch.setattr(preview_app.CastRightClickListener, "stop", lambda self: None)

    boxes = []
    for kind in ("warning", "information", "critical"):
        monkeypatch.setattr(
            QMessageBox,
            kind,
            staticmethod(lambda *a, _k=kind, **kw: boxes.append((_k, a))),
        )

    FakePipeline.instances.clear()
    ns = SimpleNamespace(
        app=app,
        data=data,
        assets=assets,
        state=state,
        roi=data / "roi.json",
        settings_file=data / "shell_settings.json",
        boxes=boxes,
    )
    yield ns
    for w in app.topLevelWidgets():
        if isinstance(w, (PreviewApp, QDialog)):
            if w.isVisible():
                w.close()
            w.deleteLater()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()
    FakePipeline.instances.clear()


def _make(env):
    win = PreviewApp(roi_path=env.roi)
    env.app.processEvents()
    return win


def _settings(env):
    return json.loads(env.settings_file.read_text(encoding="utf-8"))


def _pipe():
    assert FakePipeline.instances
    return FakePipeline.instances[-1]


def _expand_button(win):
    return next(b for b in win.findChildren(QPushButton) if b.text() == "主界面")


def _close(win, env):
    win.close()
    env.app.processEvents()


def test_bar_ref_roundtrip_non_ascii_path(env, tmp_path):
    folder = tmp_path / "中文目录"
    folder.mkdir()
    win = PreviewApp(roi_path=folder / "roi.json")
    env.app.processEvents()
    rgb = np.zeros((20, 30, 3), np.uint8)
    rgb[5, 5] = (10, 20, 30)
    win.roi = None
    win._save_bar_ref(rgb)
    assert bar_ref_path(win.roi_path).is_file()
    win._bar_ref_saved = False
    win.bar_canvas.set_rgb(None)
    win._load_bar_ref_image()
    assert win._bar_ref_saved
    loaded = win.bar_canvas._rgb
    assert loaded.shape == rgb.shape
    assert loaded[5, 5].tolist() == [10, 20, 30]
    _close(win, env)


def test_default_roi_written_and_monitor_on(env):
    win = _make(env)
    assert env.roi.is_file()
    assert load_roi_source(env.roi) == "default"
    roi = load_roi(env.roi)
    assert roi == Roi(left=600, top=450, width=400, height=300)
    pipe = _pipe()
    assert pipe.rois[-1] == roi
    assert pipe.monitor_on
    assert win.chk_b.isChecked()
    assert pipe.decide_on and pipe.act_on
    assert pipe.decide.ranges == pytest.approx((70.6, 74.4, 76.6, 79.2))
    _close(win, env)


def test_existing_roi_loaded_and_monitored(env):
    roi = Roi(left=10, top=20, width=300, height=80)
    save_roi(roi, env.roi, source="manual")
    win = _make(env)
    pipe = _pipe()
    assert pipe.rois[-1] == roi
    assert pipe.monitor_on
    assert load_roi_source(env.roi) == "manual"
    _close(win, env)


def test_cast_hotkey_batch_and_wait_persist(env):
    win = _make(env)
    pipe = _pipe()
    win.bar_cast_count.setRange(5.0, 5.0)  # 固定抽样，便于断言 remaining
    assert not pipe.auto_cast.active
    assert not win.chk_c.isChecked()
    win._on_cast_hotkey_start()
    assert not pipe.auto_cast.active
    win.chk_c.setChecked(True)
    assert pipe.auto_cast_on
    win._on_cast_hotkey_start()
    assert pipe.auto_cast.active and pipe.auto_cast_on
    assert pipe.auto_cast.remaining == 5
    win._on_cast_hotkey_start()
    assert pipe.auto_cast.remaining == 5
    win.bar_cast_count.setRange(2.0, 4.0)
    win.bar_cast_wait.setRange(1.0, 4.0)
    assert (pipe.auto_cast._wait_lo, pipe.auto_cast._wait_hi) == (1.0, 4.0)
    win._persist_timer.stop()
    win._persist_settings()
    raw = _settings(env)
    assert raw["cast_count_lo"] == 2
    assert raw["cast_count_hi"] == 4
    assert raw["cast_wait_lo_s"] == pytest.approx(1.0)
    assert raw["cast_wait_hi_s"] == pytest.approx(4.0)
    assert raw["auto_cast_enabled"] is True
    win._on_cast_hotkey_stop()
    assert not pipe.auto_cast.active and pipe.auto_cast.remaining == 0
    _close(win, env)


def _nav_btn(win, text: str) -> QPushButton:
    return next(b for b in win._nav_btns if b.text() == text)


def test_client_shell_hides_dev_only_ui(env):
    win = _make(env)
    assert win._dev_shell is False
    # 用 isHidden：父窗未 show 时 isVisible 也会是 False
    assert _nav_btn(win, "回测").isHidden()
    assert win._grp_cast_wait.isHidden()
    assert win._sound_panel._grp_first_click.isHidden()
    # 隐藏控件仍可读写，便于恢复默认与落盘
    win.bar_cast_wait.setRange(2.0, 5.0)
    win.bar_delay.setRange(0.4, 0.9)
    assert win.bar_cast_wait.range() == pytest.approx((2.0, 5.0))
    assert win.bar_delay.range() == pytest.approx((0.4, 0.9))
    _close(win, env)


def test_dev_shell_shows_dev_only_ui(env, monkeypatch):
    monkeypatch.setenv("ALBN_DEV_SHELL", "1")
    win = _make(env)
    assert win._dev_shell is True
    assert not _nav_btn(win, "回测").isHidden()
    assert not win._grp_cast_wait.isHidden()
    assert not win._sound_panel._grp_first_click.isHidden()
    _close(win, env)


def test_toggle_c_gates_cast_and_right_click(env):
    win = _make(env)
    pipe = _pipe()
    win.bar_cast_count.setRange(5.0, 5.0)  # 固定抽样，便于断言剩余次数文案
    assert not win.chk_c.isChecked()
    assert not pipe.auto_cast_on
    win.chk_c.setChecked(True)
    assert pipe.auto_cast_on
    assert win._cursor_arm is not None and win._cursor_arm.enabled
    assert pipe.auto_cast.cast_ready is not None
    assert pipe.auto_cast.reel_busy is not None
    assert not win.cursor_arm_bar.isHidden()
    assert not win.lbl_arm_preview.isHidden()
    win._cursor_arm.force_armed(True)
    win._refresh_arm_public()
    assert win.lbl_cast.text() == "待命"
    assert win.lbl_arm_shape.text() == "鱼漂"
    win._cursor_arm.force_shape("hook")
    win._refresh_arm_public()
    assert win.lbl_arm_shape.text() == "鱼钩"
    win._cursor_arm.force_shape("other")
    win._refresh_arm_public()
    assert win.lbl_arm_shape.text() == "其它"
    win._cursor_arm.force_armed(True)
    win._refresh_arm_public()
    assert win.lbl_arm_shape.text() == "鱼漂"
    assert win.lbl_cast_remain.text() == "5"
    assert "抛杆认漂" not in win.log.toPlainText()
    win._on_cast_right_click()
    assert pipe.auto_cast.active
    assert win.lbl_cast_remain.text() == "5/5"
    win._on_cast_right_click()
    assert not pipe.auto_cast.active
    win.chk_c.setChecked(False)
    assert not pipe.auto_cast_on
    assert win.cursor_arm_bar.isHidden()
    assert win.lbl_cast_remain.text() == "—"
    assert _settings(env)["auto_cast_enabled"] is False
    _close(win, env)


def test_a_shows_shared_cursor_arm_bar(env):
    """仅 A 开时也显示公共光标条；关 A 后隐藏。"""
    win = _make(env)
    assert win._cursor_arm is None or not win._cursor_arm.enabled
    win.chk_a.setChecked(True)
    assert win._cursor_arm is not None and win._cursor_arm.enabled
    assert not win.cursor_arm_bar.isHidden()
    win.chk_c.setChecked(True)
    assert not win.cursor_arm_bar.isHidden()
    win.chk_c.setChecked(False)
    assert win._cursor_arm.enabled
    assert not win.cursor_arm_bar.isHidden()
    win.chk_a.setChecked(False)
    assert not win._cursor_arm.enabled
    assert win.cursor_arm_bar.isHidden()
    _close(win, env)


def test_cast_start_and_end_are_shown_on_card_and_hud(env):
    win = _make(env)
    pipe = _pipe()
    win.bar_cast_count.setRange(3.0, 3.0)
    win.chk_c.setChecked(True)
    assert win.lbl_cast_badge.text() == "待命"
    assert win.lbl_cast_badge.property("live") == "false"
    assert win._hud.lbl_cast_badge.isHidden()
    win._cursor_arm.force_armed(True)
    win._on_cast_right_click()
    win._refresh_cast_label()
    assert pipe.auto_cast.active
    assert win.lbl_cast_badge.text() == "抛竿中"
    assert win.card_cast.property("live") == "true"
    assert win.card_cast.property("flash") == "true"
    assert win.lbl_cast_note.text() == "已开始 · 共 3 次"
    assert not win._hud.lbl_cast_badge.isHidden()
    assert win._hud.lbl_phase.toolTip() == "开始抛竿"
    win._on_cast_right_click()
    win._refresh_cast_label()
    assert win.lbl_cast_badge.text() == "待命"
    assert win.card_cast.property("live") == "false"
    assert win.lbl_cast_note.text().startswith("已结束")
    assert win._hud.lbl_cast_badge.isHidden()
    assert win._hud.lbl_phase.toolTip() == "结束抛竿"
    _close(win, env)


def test_restore_c_on_from_settings(env):
    save_shell_settings(ShellSettings(auto_cast_enabled=True))
    win = _make(env)
    pipe = _pipe()
    assert win.chk_c.isChecked()
    assert pipe.auto_cast_on
    _close(win, env)


def test_persist_cast_batch_settings_restore_on_start(env):
    save_shell_settings(
        ShellSettings(
            cast_count_lo=3,
            cast_count_hi=7,
            cast_start_hotkey="F7",
            cast_stop_hotkey="F10",
            cast_wait_lo_s=3.0,
            cast_wait_hi_s=6.0,
        )
    )
    win = _make(env)
    pipe = _pipe()
    assert win.bar_cast_count.range() == pytest.approx((3.0, 7.0))
    assert win._settings.cast_start_hotkey == "F7"
    assert win._settings.cast_stop_hotkey == "F10"
    assert not pipe.auto_cast.active
    assert (pipe.auto_cast._wait_lo, pipe.auto_cast._wait_hi) == (3.0, 6.0)
    _close(win, env)


def test_toggle_b_controls_decide_act_and_persists(env):
    win = _make(env)
    pipe = _pipe()
    win.chk_b.setChecked(False)
    assert not pipe.decide_on and not pipe.act_on
    assert pipe.monitor_on
    assert _settings(env)["auto_bobber_enabled"] is False
    win.chk_b.setChecked(True)
    assert pipe.decide_on and pipe.act_on
    assert _settings(env)["auto_bobber_enabled"] is True
    _close(win, env)


def test_toggle_a_without_device_keeps_preference(env):
    win = _make(env)
    win.chk_a.setChecked(True)
    env.app.processEvents()
    assert win.chk_a.isChecked()
    assert _settings(env)["sound_enabled"] is True
    assert _pipe().snapshot().cast_session == CastSessionState.DISABLED
    win.chk_a.setChecked(False)
    assert _settings(env)["sound_enabled"] is False
    _close(win, env)


def test_restore_b_off_from_settings(env):
    save_shell_settings(ShellSettings(auto_bobber_enabled=False))
    win = _make(env)
    pipe = _pipe()
    assert not win.chk_b.isChecked()
    assert not pipe.decide_on and not pipe.act_on
    assert pipe.monitor_on
    _close(win, env)


def test_compact_hud_shows_cast_remain(env):
    win = _make(env)
    pipe = _pipe()
    win.bar_cast_count.setRange(5.0, 5.0)
    win.chk_c.setChecked(True)
    win._cursor_arm.force_armed(True)
    win._on_cast_hotkey_start()
    assert pipe.auto_cast.active
    win._set_compact_mode(True)
    assert win._compact
    assert "5/5" in win._hud.lbl_cast.text()
    win._hud.sld_opacity.setValue(70)
    assert win.windowOpacity() == pytest.approx(0.70, abs=0.02)
    assert _settings(env)["hud_opacity"] == pytest.approx(0.70, abs=0.02)
    win._set_compact_mode(False)
    assert win.windowOpacity() == pytest.approx(1.0)
    _close(win, env)


def test_float_button_toggles_compact_and_persists(env):
    win = _make(env)
    win.show()
    env.app.processEvents()
    full_w = win.width()
    assert full_w >= 360
    win.btn_float.click()
    env.app.processEvents()
    expand = _expand_button(win)
    assert expand.isVisible()
    assert not win.btn_float.isVisible()
    assert win.width() < 360
    assert win.windowFlags() & Qt.WindowType.WindowStaysOnTopHint
    assert _settings(env)["compact_mode"] is True

    expand.click()
    env.app.processEvents()
    assert win.btn_float.isVisible()
    assert not expand.isVisible()
    assert win.width() == full_w
    assert _settings(env)["compact_mode"] is False
    _close(win, env)


def test_startup_compact_from_settings(env):
    save_shell_settings(ShellSettings(compact_mode=True))
    win = _make(env)
    assert win.isVisible()
    assert _expand_button(win).isVisible()
    assert not win.btn_float.isVisible()
    assert _settings(env)["compact_mode"] is True
    _close(win, env)


def test_close_persists_all_keys_and_stops_pipeline(env):
    win = _make(env)
    pipe = _pipe()
    _close(win, env)
    assert set(_settings(env)) == ALL_KEYS
    assert pipe.stopped
    assert not (pipe.monitor_on or pipe.decide_on or pipe.act_on)


def _write_expired(env):
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    (env.assets / "expire.json").write_text(
        json.dumps({"expire_on": yesterday}), encoding="utf-8"
    )


def _close_windows_soon(app, seen):
    def closer():
        for w in app.topLevelWidgets():
            if isinstance(w, PreviewApp) and w.isVisible():
                seen.append(w.roi_path)
                w.close()
        app.quit()

    QTimer.singleShot(0, closer)


def test_launch_refused_when_package_expired(env):
    _write_expired(env)
    assert launch_ui(roi_path=env.roi) == 1
    assert [k for k, _ in env.boxes] == ["critical"]
    assert FakePipeline.instances == []
    assert not env.roi.exists()


def _yes(monkeypatch):
    monkeypatch.setattr(
        preview_app.QMessageBox,
        "question",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes),
    )


def _no(monkeypatch):
    monkeypatch.setattr(
        preview_app.QMessageBox,
        "question",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.No),
    )


def test_refresh_bar_ref_clears_marks_and_old_ref(env, monkeypatch):
    """刷新参考图：旧图 + 手动黄线清掉，保留程序锁，再进入等有条帧。"""
    save_roi(
        Roi(11, 22, 200, 100),
        env.roi,
        bar=BarMark(10, 80, 0, 12, frame_width=200),
        source="manual",
    )
    ref = bar_ref_path(env.roi)
    ref.write_bytes(b"png")
    cleared = {"manual": 0, "lock": 0}

    class _Det:
        program_bar = (1.0, 2.0, 3.0, 4.0)
        manual_bar = (1.0, 2.0, 3.0, 4.0)

        def clear_bar_lock(self) -> None:
            cleared["lock"] += 1
            self.program_bar = None

    det = _Det()

    def _apply(box) -> None:
        cleared["manual"] += 1
        det.manual_bar = box

    monkeypatch.setattr(preview_app, "get_detector", lambda: det)
    monkeypatch.setattr(preview_app, "apply_manual_bar", _apply)
    win = _make(env)
    assert load_bar_mark(env.roi) is not None
    win._refresh_bar_ref()
    assert load_bar_mark(env.roi) is None
    assert not ref.exists()
    assert win._bar_ref_wait_bobber is True
    assert win.btn_bar_refresh.text() == "等待鱼漂…"
    assert cleared["manual"] >= 1
    assert cleared["lock"] == 0  # 刷新不再清程序锁，避免全图定界失败后永远无 pos
    assert det.program_bar == (1.0, 2.0, 3.0, 4.0)
    assert det.manual_bar is None
    assert win.bar_canvas.manual_bar is None
    _close(win, env)


def test_restore_defaults_resets_settings_and_roi(env, monkeypatch):
    save_shell_settings(
        ShellSettings(
            sound_threshold=0.55,
            sound_enabled=True,
            auto_bobber_enabled=False,
            compact_mode=True,
            audio_device_name="BlackHole 2ch",
            window_x=10,
            window_y=20,
            window_w=500,
            window_h=800,
            press_lo=62.0,
            press_interval_s=0.2,
            click_delay_lo_s=1.0,
            click_delay_hi_s=2.0,
        )
    )
    (env.assets / "shell_settings.json").write_text(
        json.dumps({"sound_threshold": 0.81, "sound_enabled": False, "press_lo": 71.2}),
        encoding="utf-8",
    )
    save_roi(
        Roi(11, 22, 200, 100),
        env.roi,
        bar=BarMark(10, 80, 0, 12, frame_width=200),
        source="manual",
    )
    ref = bar_ref_path(env.roi)
    ref.write_bytes(b"png")
    _yes(monkeypatch)
    win = _make(env)
    assert win._compact
    assert win.chk_b.isChecked() is False
    win.btn_restore_defaults.click()
    env.app.processEvents()
    raw = _settings(env)
    assert raw["sound_threshold"] == pytest.approx(0.81)
    assert raw["press_lo"] == pytest.approx(71.2)
    assert raw["sound_enabled"] is False
    assert raw["auto_bobber_enabled"] is True
    assert raw["compact_mode"] is False
    assert raw["audio_device_name"] == ""
    assert (raw["window_x"], raw["window_y"], raw["window_w"], raw["window_h"]) == (
        -1,
        -1,
        0,
        0,
    )
    assert (raw["hud_x"], raw["hud_y"]) == (-1, -1)
    assert raw["press_interval_s"] == pytest.approx(0.0)
    assert (raw["click_delay_lo_s"], raw["click_delay_hi_s"]) == (0.3, 1.5)
    assert load_roi(env.roi) == Roi(left=600, top=450, width=400, height=300)
    assert load_roi_source(env.roi) == "default"
    assert load_bar_mark(env.roi) is None
    assert not ref.exists()
    assert win.chk_a.isChecked() is False
    assert win.chk_b.isChecked() is True
    assert win.chk_c.isChecked() is False
    assert win.range_axis.ranges()[0] == pytest.approx(71.2)
    assert win.sld_press_interval.value() == 0
    assert win.bar_delay.range() == pytest.approx((0.3, 1.5))
    assert win._sound_panel.current_threshold() == pytest.approx(0.81)
    assert not win._compact
    assert (win.width(), win.height()) == (420, 560)
    assert _pipe().decide_on and _pipe().act_on
    assert _pipe().monitor_on
    assert _pipe().rois[-1] == load_roi(env.roi)
    _close(win, env)


def test_restore_defaults_cancel_keeps_settings_and_roi(env, monkeypatch):
    save_shell_settings(ShellSettings(sound_threshold=0.55, press_lo=62.0))
    save_roi(Roi(11, 22, 200, 100), env.roi, source="manual")
    _no(monkeypatch)
    win = _make(env)
    before = env.settings_file.read_text(encoding="utf-8")
    win.btn_restore_defaults.click()
    env.app.processEvents()
    assert env.settings_file.read_text(encoding="utf-8") == before
    assert load_roi(env.roi) == Roi(11, 22, 200, 100)
    assert load_roi_source(env.roi) == "manual"
    assert win.range_axis.ranges()[0] == pytest.approx(62.0)
    _close(win, env)


def test_launch_refused_when_activation_cancelled(env, monkeypatch):
    shown = []

    def fake_exec(self):
        shown.append(self)
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(QDialog, "exec", fake_exec)
    assert launch_ui(roi_path=env.roi) == 1
    assert len(shown) == 1
    assert FakePipeline.instances == []
    assert not lic.is_licensed()


def test_launch_activates_key_in_dialog_then_opens(env, monkeypatch):
    key = lic.issue_key(30)

    def fake_exec(self):
        self.findChild(QLineEdit).setText(key)
        next(b for b in self.findChildren(QPushButton) if b.text() == "激活").click()
        return QDialog.DialogCode(self.result())

    monkeypatch.setattr(QDialog, "exec", fake_exec)
    seen = []
    _close_windows_soon(env.app, seen)
    assert launch_ui(roi_path=env.roi) == 0
    assert lic.is_licensed()
    assert (env.state / "license.json").is_file()
    assert seen == [env.roi]
    assert _pipe().stopped


def test_launch_licensed_skips_dialog_and_uses_roi_path(env, monkeypatch):
    lic.activate_key(lic.issue_key(30))

    def no_dialog(self):
        raise AssertionError("激活框不应弹出")

    monkeypatch.setattr(QDialog, "exec", no_dialog)
    seen = []
    _close_windows_soon(env.app, seen)
    assert launch_ui(roi_path=env.roi) == 0
    assert seen == [env.roi]
    assert env.roi.is_file()
    assert set(_settings(env)) == ALL_KEYS


def test_python_m_exits_1_when_expired(env):
    _write_expired(env)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        with pytest.raises(SystemExit) as exc:
            runpy.run_module("tools.preview_app", run_name="__main__")
    assert exc.value.code == 1
    assert FakePipeline.instances == []


def test_restart_listen_restores_session_when_a_wanted(env, monkeypatch):
    """停监听后 session=disabled；若 A 偏好仍开，再开监听须恢复 WAIT（否则相似再高不触发）。"""
    from autofish.events.topics import CastSessionState
    from tools.sound_panel import FirstClickTriggerPanel

    class _FakeTrig:
        def __init__(self, *a, **k):
            self._running = False
            self._session = CastSessionState.DISABLED
            self._session_enabled = False
            self.template_wave = None
            self.has_template = True

        def is_running(self) -> bool:
            return self._running

        def start(self) -> None:
            self._running = True

        def stop(self) -> None:
            self._running = False

        def set_session_enabled(self, enabled: bool) -> None:
            self._session_enabled = bool(enabled)
            self._session = (
                CastSessionState.WAIT if enabled else CastSessionState.DISABLED
            )

        @property
        def session_state(self) -> CastSessionState:
            return self._session

        def set_click_timing(self, *a, **k) -> None:
            pass

        def set_template(self, wave) -> None:
            self.template_wave = wave

        def load_template(self, path) -> None:
            pass

        def drain_logs(self, channel=None):
            return []

        @property
        def level_db(self) -> float:
            return -60.0

        @property
        def last_score(self) -> float:
            return 0.0

        @property
        def last_trigger_at(self) -> float:
            return 0.0

        @property
        def trigger_count(self) -> int:
            return 0

    import tools.sound_panel as sound_panel

    monkeypatch.setattr(sound_panel, "FirstClickTrigger", _FakeTrig)

    panel = FirstClickTriggerPanel()
    monkeypatch.setattr(panel, "_selected_device", lambda: (0, False))
    monkeypatch.setattr(
        sound_panel, "resolve_template_path", lambda: Path("/tmp/fake.npy")
    )

    panel.set_session_enabled(True)
    assert panel._session_wanted is True
    assert panel.trigger is not None
    assert panel.trigger.session_state == CastSessionState.WAIT

    panel._stop_listen()
    assert panel._session_wanted is True  # A 偏好保留
    assert panel.trigger.session_state == CastSessionState.DISABLED

    panel._start_listen(0, loopback=False)
    assert panel.trigger.session_state == CastSessionState.WAIT
    assert panel.trigger.is_running()
    panel.shutdown()


def _wait_perm_idle(win, env, timeout_s: float = 5.0) -> None:
    deadline = time.time() + timeout_s
    while win._perm_busy and time.time() < deadline:
        env.app.processEvents()
        time.sleep(0.005)
    env.app.processEvents()
    assert not win._perm_busy


def test_hidden_monitor_skips_refresh_then_catches_up_on_page_switch(env):
    win = _make(env)
    win.show()
    env.app.processEvents()
    win._goto_page(0)  # 主控：MONITOR 不在屏上
    env.app.processEvents()
    assert not win.monitor.isVisible()
    calls: list = []
    win.monitor.set_rgb = lambda rgb: calls.append(rgb)
    win.frame = np.zeros((10, 10, 3), np.uint8)
    win._refresh_monitor()
    assert calls == []
    win._goto_page(1)  # 自动拉线：切入即补刷一次
    env.app.processEvents()
    assert win.monitor.isVisible()
    assert len(calls) >= 1
    _close(win, env)


def test_bus_frame_and_pos_coalesce_to_latest(env):
    win = _make(env)
    seen: list = []
    frames: list = []
    win._on_pos_ui = lambda ev: seen.append(ev.pos)
    win._on_frame_ui = lambda ev: frames.append(ev.frame)
    env.app.processEvents()

    def _burst() -> None:
        for i in range(50):
            win._on_pos_bus(SimpleNamespace(pos=float(i), frame=None))
            win._on_frame_bus(SimpleNamespace(frame=i))

    # 主线程阻塞在 join 期间不处理事件，等价于 UI 忙碌时的积压
    t = threading.Thread(target=_burst)
    t.start()
    t.join()
    env.app.processEvents()
    assert seen == [49.0]
    assert frames == [49]
    _close(win, env)


def test_permission_probe_runs_off_ui_thread(env, monkeypatch):
    probe_threads: list = []

    def _status():
        probe_threads.append(threading.current_thread() is threading.main_thread())
        return perms.PermissionStatus(
            platform="win32",
            screen_ok=False,
            screen_label="截屏异常",
            input_ok=True,
            input_label="正常",
            is_admin=True,
        )

    monkeypatch.setattr(perms, "current_status", _status)
    win = _make(env)
    _wait_perm_idle(win, env)
    win._refresh_permissions()
    _wait_perm_idle(win, env)
    assert win.lbl_perm_screen.text() == "截屏异常"
    assert probe_threads and probe_threads[-1] is False
    _close(win, env)


def test_permission_probe_failure_keeps_labels_and_unlocks(env, monkeypatch):
    win = _make(env)
    _wait_perm_idle(win, env)
    before = win.lbl_perm_screen.text()

    def _boom():
        raise OSError("probe down")

    monkeypatch.setattr(perms, "current_status", _boom)
    win._refresh_permissions()
    _wait_perm_idle(win, env)
    assert win.lbl_perm_screen.text() == before
    _close(win, env)

