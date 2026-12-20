"""Always-on diagnostics: a heartbeat that makes slow leaks visible and stall stack dumps."""
import json
import logging
import sys

import pytest

from ultramic_studio.recorder.reliability import RecorderWatchdog, process_resources


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def records(caplog):
    caplog.set_level(logging.INFO, logger='test.recording.watchdog')
    return logging.getLogger('test.recording.watchdog'), caplog


def heartbeats(caplog):
    return [json.loads(r.getMessage().split(' ', 1)[1]) for r in caplog.records
            if r.getMessage().startswith('Heartbeat ')]


def make(records, dumps, stall_seconds=20):
    logger, _ = records
    clock = Clock()
    watchdog = RecorderWatchdog(logger, lambda seconds: dumps.append(seconds), interval=60,
                                stall_seconds=stall_seconds, clock=clock,
                                resources=lambda: {'private_mb': 123.0, 'gdi_objects': 45})
    return watchdog, clock


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows process counters')
def test_process_resources_reports_real_private_memory_growth():
    before = process_resources()
    ballast = bytearray(64 * 1024 * 1024)
    ballast[::4096] = b'\x01' * len(ballast[::4096])
    after = process_resources()
    assert after['private_mb'] - before['private_mb'] >= 50
    assert after['handles'] > 0 and after['threads'] >= 1
    assert after['gdi_objects'] >= 0 and after['user_objects'] >= 0
    del ballast


def test_heartbeat_is_logged_once_per_interval_with_stats_and_longest_gui_gap(records):
    dumps = []
    watchdog, clock = make(records, dumps, stall_seconds=1000)
    watchdog.stats = lambda: {'audio_inbox': 7}
    watchdog.tick()
    clock.now += 30
    watchdog.check()
    assert heartbeats(records[1]) == []
    clock.now += 4
    watchdog.tick()            # 4 s after the previous tick
    clock.now += 0.5
    watchdog.tick()
    clock.now += 26
    watchdog.check()
    beats = heartbeats(records[1])
    assert len(beats) == 1
    assert beats[0]['private_mb'] == 123.0 and beats[0]['gdi_objects'] == 45
    assert beats[0]['audio_inbox'] == 7
    assert beats[0]['max_gui_gap_s'] == pytest.approx(34.0)
    clock.now += 1
    watchdog.tick()
    clock.now += 60
    watchdog.check()
    beats = heartbeats(records[1])
    assert len(beats) == 2
    # The gap statistic restarts with each heartbeat window.
    assert beats[1]['max_gui_gap_s'] == pytest.approx(60.0)
    assert dumps == []


def test_a_stalled_gui_dumps_stacks_once_per_stall(records):
    dumps = []
    watchdog, clock = make(records, dumps)
    watchdog.tick()
    clock.now += 19
    watchdog.check()
    assert dumps == []
    clock.now += 2
    watchdog.check()
    clock.now += 30
    watchdog.check()
    assert dumps == [pytest.approx(21.0)]
    watchdog.tick()
    clock.now += 25
    watchdog.check()
    assert dumps == [pytest.approx(21.0), pytest.approx(25.0)]


def test_a_failing_stats_provider_does_not_stop_the_heartbeat(records):
    dumps = []
    watchdog, clock = make(records, dumps)

    def broken():
        raise RuntimeError('engine gone')

    watchdog.stats = broken
    watchdog.tick()
    clock.now += 61
    watchdog.check()
    beats = heartbeats(records[1])
    assert len(beats) == 1
    assert beats[0]['private_mb'] == 123.0
    assert 'engine gone' in beats[0]['stats_error']


def test_window_heartbeat_stats_include_audio_pipeline_from_a_worker_thread(tmp_path, monkeypatch):
    import threading
    import time
    from PySide6 import QtWidgets
    from ultramic_studio import gui
    from ultramic_studio.recorder.cameras.demo import DemoCameraCore
    from ultramic_studio.recorder.ui.window import UnifiedWindow
    monkeypatch.setattr(gui, 'list_devices', lambda: [])
    application = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    window = UnifiedWindow(DemoCameraCore())
    window.output.setText(str(tmp_path))
    window.controller.configure(output=str(tmp_path))
    try:
        idle = {}
        worker = threading.Thread(target=lambda: idle.update(window._diagnostic_stats()))
        worker.start()
        worker.join(5)
        assert idle['state'] == 'idle' and idle['frame_buffer_mb'] == 0
        assert 'audio_inbox' not in idle and idle['disk_free_gb'] > 0
        window.mode.setCurrentIndex(1)
        window.toggle_connection()
        deadline = time.monotonic() + 10
        while not (window.engine and window.engine.snapshot()['samples'] > 10_000):
            assert time.monotonic() < deadline
            application.processEvents()
            time.sleep(.01)
        live = {}
        worker = threading.Thread(target=lambda: live.update(window._diagnostic_stats()))
        worker.start()
        worker.join(5)
        assert live['audio_inbox'] >= 0 and live['audio_recording'] is False
        assert live['audio_error'] is None
    finally:
        window.close()
        deadline = time.monotonic() + 15
        while not window._shutdown_complete and time.monotonic() < deadline:
            application.processEvents()
            time.sleep(.01)
        assert window._shutdown_complete


def test_watchdog_thread_starts_and_stops(records):
    watchdog = RecorderWatchdog(records[0], lambda seconds: None, interval=60, stall_seconds=20)
    watchdog.start()
    assert watchdog.thread.is_alive()
    watchdog.stop()
    assert not watchdog.thread.is_alive()
