"""Recorder workflows survive layout changes; status explains backend gates."""
from concurrent.futures import Future
from types import SimpleNamespace
import threading

import pytest

from ultramic_studio.recorder.ui.presentation import readiness
from test_laptop_layout import window, pump


def state(**changes):
    values = dict(lock=threading.RLock(), state='idle', _writer_unhealthy=False,
                  _recovery_busy=lambda: False, prepare_done=threading.Event(),
                  options={'recording_mode': 'seek_only', 'microphone': False},
                  seek_ready=True, flir_cams=[], _audio_ready=lambda: True,
                  shutter_settings={'automatic': True}, ready=lambda: True)
    values.update(changes)
    result = SimpleNamespace(**values)
    result.prepare_done.set()
    return result


@pytest.mark.parametrize('changes,sample,expected,target', [
    ({}, 'custom', True, ''),
    ({'seek_ready': False}, 'custom', False, 'devices'),
    ({'options': {'recording_mode': 'flir_mp4', 'microphone': False}}, 'custom', False, 'devices'),
    ({'options': {'recording_mode': 'microphone_mp3', 'microphone': True}, '_audio_ready': lambda: False}, 'custom', False, 'microphone'),
    ({}, 'after_shutter', False, 'seek'),
    ({'shutter_settings': {'automatic': False}}, 'after_shutter', True, ''),
    ({'state': 'finalizing'}, 'custom', False, ''),
    ({'state': 'starting'}, 'custom', False, ''),
    ({'_writer_unhealthy': True}, 'custom', False, 'log'),
    ({'_recovery_busy': lambda: True}, 'custom', False, 'log'),
    ({'roi_export_active': True}, 'custom', False, ''),
])
def test_readiness_explains_selected_mode(changes, sample, expected, target):
    controller = state(**changes)
    before = controller.options.copy()
    ready, message, action = readiness(controller, sample)
    assert ready is expected and action == target and message
    assert controller.options == before


def test_advanced_controls_and_mode_values_are_preserved(window):
    app, win = window
    win.record_mode.setCurrentIndex(4)
    win.seek_section.toggle.setChecked(True)
    win.sample_hz.setValue(2.5)
    win.calibration.setCurrentIndex(1)
    calibration = win.calibration.currentData()
    assert win.sample_mode.isVisible() and win.shutter_mode.isVisible()
    assert all(widget.isVisible() for widget in win.preview_actions)
    win.record_mode.setCurrentIndex(3)
    assert not win.seek_section.isVisible()
    assert win.mic_controls.isVisible()
    assert 'microphone' in win.readiness_label.text().lower()
    win.record_mode.setCurrentIndex(4)
    assert win.sample_hz.value() == 2.5
    assert win.calibration.currentData() == calibration
    win.sample_mode.setCurrentIndex(2)
    assert not win.record.isEnabled()
    assert 'Custom shutter' in win.readiness_label.text()
    win._toggle_settings()
    win.readiness_action.click()
    assert win.settings_scroll.isVisible() and win.shutter_mode.isVisible()
    from PySide6 import QtCore
    pump(app, lambda: win.settings_scroll.viewport().rect().contains(
        win.shutter_mode.mapTo(win.settings_scroll.viewport(), win.shutter_mode.rect().center())))
    win.shutter_mode.setCurrentIndex(1)
    win._apply_shutter()
    pump(app, lambda: win.record.isEnabled())
    win._reset_layout()
    assert win.sample_hz.value() == 2.5 and win.calibration.currentData() == calibration
    assert not win.seek_section.toggle.isChecked()


def test_live_audio_reuses_widget_during_recording_and_reports_saved(window):
    app, win = window
    win.record_mode.setCurrentIndex(1)
    win.mode.setCurrentIndex(1)
    win.auto_mp3.setChecked(False)
    win.toggle_connection()
    pump(app, lambda: win.engine is not None and win.record.isEnabled())
    live, engine, source = win.live, win.engine, win.source
    win.command('START')
    pump(app, lambda: win.controller.state == 'recording')
    win.audio_toggle.setChecked(True)
    assert win.audio_dock.widget() is live.plot
    win.tabs.setCurrentIndex(1)
    assert live.plot.parentWidget() is live
    win.tabs.setCurrentIndex(0)
    assert win.audio_dock.widget() is live.plot
    win._toggle_preview_mode()
    assert not win.audio_dock.isVisible() and win.stop.isVisible()
    win._escape_view()
    assert win.audio_dock.isVisible()
    assert (win.live, win.engine, win.source) == (live, engine, source)
    assert win.controller.is_recording
    pump(app, lambda: all(win.controller.take['frame_counts'].get(name, 0) >= 2
                         for name in ('seek', 'flir_cam0', 'flir_cam1'))
         and win.engine.snapshot()['recorded_samples'] > 40000)
    win.command('STOP')
    pump(app, lambda: win.controller.finished.is_set() and 'Saved' in win.result_label.text())
    assert win.controller.take['status'] == 'complete'
    assert win.open_recording.isEnabled()
    assert 'fixed for this run' in win.lock_note.text()
    win._toggle_preview_mode()
    assert win.result_widget.isVisible() and 'Saved' in win.result_label.text()


def test_warning_and_export_failure_remain_visible_in_preview_mode(window):
    app, win = window
    win.core.ui_events.put(('writer_warning', 'Synthetic low disk space warning'))
    pump(app, lambda: 'low disk' in win.readiness_label.text())
    win._toggle_preview_mode()
    assert win.readiness_label.isVisible() and win.dismiss_notice.isVisible()
    win.dismiss_notice.click()
    assert 'low disk' not in win.readiness_label.text()
    future = Future()
    future.set_exception(OSError('Synthetic disk failure'))
    win.exports['synthetic'] = future
    win.tick()
    assert 'MP3 export failed' in win.readiness_label.text()
    win.readiness_action.click()
    assert win.log_box.isVisible()
    assert 'WAV retained' in win.result_label.text()


def test_audio_chunk_length_and_mp3_speed_are_saved_and_sent_to_the_recorder(window):
    app, win = window
    assert (win.audio_chunk.value(), win.mp3_speed.currentData()) == (30, 10)
    win.record_mode.setCurrentIndex(3)
    assert '30 s' in win.audio_output_note.text() and '10×' in win.audio_output_note.text()
    win.audio_chunk.setValue(45)
    win.mp3_speed.setCurrentIndex(win.mp3_speed.findData(1))
    assert '45 s' in win.audio_output_note.text() and 'normal speed' in win.audio_output_note.text()
    win._sync_options()
    assert (win.controller.options['audio_chunk_seconds'], win.controller.options['audio_mp3_speed']) == (45, 1)
    assert (win.settings.value('audio/chunk_seconds', type=int), win.settings.value('audio/mp3_speed', type=int)) == (45, 1)
    # Cameras + microphone: the speed applies only when MP3 parts are saved; the WAV split always applies.
    win.record_mode.setCurrentIndex(1)
    win.auto_mp3.setChecked(False)
    assert win.audio_chunk.isEnabled() and not win.mp3_speed.isEnabled()
    win.auto_mp3.setChecked(True)
    assert win.mp3_speed.isEnabled()


def test_rebuild_mp3_parts_repairs_a_crashed_take_in_the_background(window, tmp_path, monkeypatch):
    from ultramic_studio.core import AudioBlock, RecordingConfig, SessionWriter
    app, win = window
    messages = []
    monkeypatch.setattr(win, 'log', messages.append)
    run = tmp_path / 'crashed_run'
    session = run / 'microphone' / 'take01'
    config = RecordingConfig(output=tmp_path, pre_seconds=0, segment_seconds=1, auto_mp3=False,
                             mp3_dir=session / 'mp3_parts', mp3_stem='microphone_take01')
    writer = SessionWriter(config, 0, [], {'source': 'manual'}, destination=session)
    silence = bytes(2 * 2000)
    for first in range(0, 300_000, 2000):
        writer.write(AudioBlock(silence, first))
    writer.mp3.close()  # The process "crashes": the open part is never finished.
    assert writer.mp3.join(20)
    win.rebuild_mp3_parts(run)
    pump(app, lambda: not win.exports)
    writer.close()
    assert (session / 'mp3_parts' / 'microphone_take01_part0002_10x.mp3').is_file()
    assert not list((session / 'mp3_parts').glob('*.partial.mp3'))
    assert any('2 MP3 parts' in message and '1 rebuilt' in message for message in messages), messages


def test_cage_export_guard_and_keyboard_labels_are_visible(window):
    app, win = window
    assert win.record_mode.accessibleName() == 'Recording mode'
    assert win.readiness_label.accessibleName()
    assert win.result_label.accessibleName()
    win.controller.begin_roi_export()
    try:
        win.update_controls()
        assert not win.record.isEnabled()
        assert 'Cage export is running' in win.readiness_label.text()
        assert 'Cage export is running' in win.readiness_label.accessibleName()
    finally:
        win.controller.end_roi_export()
        win.update_controls()
    assert win.record.isEnabled()
    assert win.record.accessibleName() == 'Record'
    assert win.stop.accessibleName() == 'Stop recording'
    assert win.trigger_status.accessibleName() == win.trigger_status.text()
    assert win._enlarge_buttons['seek'].accessibleName() == 'Enlarge Seek camera preview'


def test_cohort_reset_and_hardening_controls(window):
    app, win = window
    assert hasattr(win, 'new_cohort_button')
    assert hasattr(win, '_start_shortcut_f5')
    assert hasattr(win, '_stop_shortcut')

    # Initial state: no run dir, new cohort button hidden, inputs enabled
    assert not win.new_cohort_button.isVisible()
    assert win.session_label.isEnabled()
    assert win.output.isEnabled()

    # Simulate completed run
    win.controller.run_dir = win.controller.options['output']
    win.update_controls()
    assert win.new_cohort_button.isVisible()
    assert win.new_cohort_button.isEnabled()
    assert not win.session_label.isEnabled()
    assert 'fixed for this run' in win.lock_note.text()

    # Click new cohort button to reset
    win.new_cohort_button.click()
    win.update_controls()
    assert win.controller.run_dir is None
    assert not win.new_cohort_button.isVisible()
    assert win.session_label.isEnabled()
    assert win.output.isEnabled()
    assert 'Session finalized' in win.result_label.text()

    # Test status bar updates across mode switches
    win.record_mode.setCurrentIndex(0)
    assert 'Cameras only' in win.statusBar().currentMessage()
    win.record_mode.setCurrentIndex(1)
    assert 'bioacoustics' in win.statusBar().currentMessage()


def test_readiness_defensive_controller_states():
    # Null controller
    ready, msg, target = readiness(None, 'custom')
    assert not ready and 'controller initialization' in msg

    # Controller whose ready() raises unexpected driver exception
    controller = state(ready=lambda: (_ for _ in ()).throw(RuntimeError('USB driver bus error')))
    ready, msg, target = readiness(controller, 'custom')
    assert not ready and 'USB driver bus error' in msg and target == 'devices'

    # Controller with empty options dictionary
    controller = state(options={})
    ready, msg, target = readiness(controller, 'custom')
    assert not ready

    # Controller with missing shutter_settings
    controller = state(shutter_settings=None)
    ready, msg, target = readiness(controller, 'custom')
    assert ready


def test_presentation_hardening_edge_cases(window):
    from ultramic_studio.recorder.ui.presentation import Section
    app, win = window

    # Section resilience without settings
    section = Section('Diagnostic Section', None, 'diag_test', False)
    assert 'collapsed' in section.toggle.accessibleName()
    assert section.content.isHidden()
    section.set_expanded(True)
    assert 'expanded' in section.toggle.accessibleName()
    assert not section.content.isHidden()

    # Extreme length and multi-line notice
    huge_notice = 'Line 1: Hardware error occurred\nLine 2: ' + ('data_overflow_' * 30)
    win._show_notice(huge_notice, 'error')
    win.update_controls()
    # Clamped preview in label
    assert '…' in win.readiness_label.text()
    assert '\n' not in win.readiness_label.text()
    # Full multi-line text retained in tooltip
    assert win.readiness_label.toolTip() == huge_notice
    assert win.dismiss_notice.isVisible()
    win.dismiss_notice.click()
    assert win.readiness_label.text() != huge_notice

    # Unicode, emoji, RTL text in session label and notice
    win.session_label.setText('🦇 Cohort Alpha (جلسة تجريبية)')
    win._show_notice('🎙️ USB Audio Interface (كارت الصوت) disconnected')
    win.update_controls()
    assert '🦇 Cohort Alpha' in win.session_section.summary.text()
    assert 'كارت الصوت' in win.readiness_label.text()
    win.dismiss_notice.click()

    # Status navigation with empty target
    win._status_target = ''
    win._show_status_target()  # Must not raise or crash

    # Status navigation with 'session' target
    win.session_section.toggle.setChecked(False)
    win._status_target = 'session'
    win._show_status_target()
    assert win.session_section.toggle.isChecked()

    # New cohort focuses session label
    win.controller.run_dir = win.controller.options['output']
    win.update_controls()
    win.new_cohort_button.click()
    assert win.focusWidget() is win.session_label


