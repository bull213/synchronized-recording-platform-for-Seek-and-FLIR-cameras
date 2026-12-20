import os
import importlib
import time
import wave

import cv2
import numpy as np
import pytest

from ultramic_studio.recorder.cameras.demo import DemoCameraCore
from ultramic_studio.recorder.coordinator import RecordingCoordinator
from ultramic_studio.audio import DemoSource
from ultramic_studio.core import RecordingConfig
from ultramic_studio.export import export_mp3
from ultramic_studio.synchronized import SynchronizedAudioEngine
from audio_helpers import mp3_seconds


def wait_for(check, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(.01)
    assert check()


def shutdown(controller):
    controller.shutdown()
    wait_for(lambda: any(e[0] == 'shutdown_complete' for e in controller.core.ui_events.queue))


@pytest.mark.parametrize('flir_connected', [False, True])
@pytest.mark.parametrize('sample_mode', ['all', 'custom', 'after_shutter'])
def test_seek_only_records_without_flir_output(tmp_path, monkeypatch, flir_connected, sample_mode):
    core = DemoCameraCore()
    if not flir_connected:
        monkeypatch.setattr(core, 'start_blackfly', lambda: (None, None, []))
    controller = RecordingCoordinator(core)
    controller.configure(output=str(tmp_path), recording_mode='seek_only',
                         sample_mode=sample_mode, sample_hz=10)
    if sample_mode == 'after_shutter':
        controller.shutter_settings.update(automatic=False, hz=10)
    assert not controller.ready()
    controller.connect()
    try:
        wait_for(lambda: not controller.connecting)
        assert controller.ready()
        assert controller._selected_streams() == ['seek']
        assert not controller.options['microphone']
        for _ in range(2):
            assert controller.request('START')['ok']
            wait_for(lambda: controller.take['frame_counts'].get('seek', 0) >= 4)
            assert controller.request('STOP')['ok']
            assert controller.finished.wait(8)
            assert controller.take['status'] == 'complete', controller.take
            assert set(controller.take['written_frame_counts']) == {'seek'}
        videos = list(controller.run_dir.rglob('*.mp4'))
        assert videos
        assert not list(controller.run_dir.rglob('*flir*'))
        assert list(controller.run_dir.rglob('*thermal*.csv'))
        for path in videos:
            video = cv2.VideoCapture(str(path))
            try:
                assert video.read()[0]
            finally:
                video.release()
    finally:
        shutdown(controller)


def test_flir_only_without_seek_saves_only_playable_mp4s(tmp_path, monkeypatch):
    core = DemoCameraCore()
    def unavailable():
        raise RuntimeError('Seek is not installed')
    monkeypatch.setattr(core, 'start_seek', unavailable)
    controller = RecordingCoordinator(core)
    controller.configure(output=str(tmp_path), recording_mode='flir_mp4')
    controller.connect()
    try:
        wait_for(lambda: not controller.connecting)
        assert not controller.cameras_ready
        assert controller.ready()
        assert controller.request('ARM')['ok']
        for _ in range(2):
            assert controller.request('START', source='tcp')['ok']
            wait_for(lambda: controller.take['frame_counts'].get('flir_cam1', 0) >= 4)
            controller.request('STOP', source='tcp')
            assert controller.finished.wait(8)
            assert controller.take['status'] == 'complete', controller.take
        files = [p for p in controller.run_dir.rglob('*') if p.is_file()]
        assert len(files) == 4
        assert {p.suffix for p in files} == {'.mp4'}
        for path in files:
            video = cv2.VideoCapture(str(path))
            try:
                assert video.read()[0]
            finally:
                video.release()
    finally:
        shutdown(controller)



@pytest.mark.parametrize('microphone', [True, False])
def test_cameras_and_microphone_records_flir_and_microphone_without_seek(tmp_path, monkeypatch, microphone):
    """Cameras + microphone falls back to FLIR + microphone; Cameras only still waits for Seek."""
    core = DemoCameraCore()
    def unavailable(*args, **kwargs):
        raise RuntimeError('Seek camera was not found or did not start streaming.')
    monkeypatch.setattr(core, 'start_seek', unavailable)
    controller = RecordingCoordinator(core)
    controller.configure(output=str(tmp_path), recording_mode='combined', microphone=microphone,
                         audio_chunk_seconds=1)
    engine = SynchronizedAudioEngine(RecordingConfig(output=tmp_path, demo=True))
    source = DemoSource(engine)
    controller.audio = engine
    source.start()
    controller.connect()
    try:
        wait_for(lambda: not controller.connecting)
        assert not controller.seek_ready and controller.flir_cams
        if not microphone:
            assert not controller.ready()
            assert not controller.request('START')['ok']
            return
        wait_for(controller.ready)
        assert controller.flir_microphone_fallback()
        for take_number in (1, 2):
            assert controller.request('START')['ok']
            assert not controller.take_uses_seek
            assert 'seek' not in controller._selected_streams()
            wait_for(lambda: controller.take['frame_counts'].get('flir_cam1', 0) >= 4)
            wait_for(lambda: engine.snapshot()['recorded_samples'] > 220_000)
            assert controller.request('STOP')['ok']
            assert controller.finished.wait(10)
            take = controller.take
            assert take['status'] == 'complete', take
            assert take['seek_included'] is False and take['start_reference'] == 'flir'
            assert take['audio_status'] == 'complete'
            assert 'seek' not in take['written_frame_counts']
            assert take['written_frame_counts'].get('flir_cam1', 0) >= 4
            assert any(e['command'] == 'SEEK_SKIPPED' for e in take['events'])
            assert (controller.run_dir / f'take{take_number:02d}_sync.json').exists()
        assert list((controller.run_dir / 'microphone').rglob('*.wav'))
        assert not list(controller.run_dir.rglob('seek_*.mp4'))
        for path in controller.run_dir.rglob('flir_cam1_*.mp4'):
            video = cv2.VideoCapture(str(path))
            try:
                assert video.read()[0]
            finally:
                video.release()
    finally:
        shutdown(controller)
        source.stop()
        engine.close()

def test_audio_chunk_length_and_mp3_speed_are_validated():
    controller = RecordingCoordinator(DemoCameraCore())
    assert (controller.options['audio_chunk_seconds'], controller.options['audio_mp3_speed']) == (30, 10)
    for bad in (dict(audio_chunk_seconds=0), dict(audio_chunk_seconds=1801),
                dict(audio_chunk_seconds=float('nan')), dict(audio_mp3_speed=3)):
        with pytest.raises(ValueError):
            controller.configure(**bad)
    controller.configure(audio_chunk_seconds=10, audio_mp3_speed=1)
    assert (controller.options['audio_chunk_seconds'], controller.options['audio_mp3_speed']) == (10, 1)


@pytest.mark.parametrize('fail_repair,speed', [(False, 10), (False, 1), (True, 10)])
def test_microphone_only_saves_mp3_parts_and_keeps_wav_until_verified(tmp_path, monkeypatch, fail_repair, speed):
    from ultramic_studio.recorder import coordinator as recording_coordinator
    core = DemoCameraCore()
    controller = RecordingCoordinator(core)
    controller.configure(output=str(tmp_path), recording_mode='microphone_mp3',
                         audio_chunk_seconds=1, audio_mp3_speed=speed)
    engine = SynchronizedAudioEngine(RecordingConfig(output=tmp_path, demo=True))
    source = DemoSource(engine)
    controller.audio = engine
    source.start()
    if fail_repair:
        def broken(*args, **kwargs):
            raise OSError('Encoder failed')
        monkeypatch.setattr(recording_coordinator, 'repair_mp3_chunks', broken)
    try:
        wait_for(controller.ready)
        assert controller.request('ARM')['ok']
        assert controller.request('START', source='tcp')['ok']
        wait_for(lambda: engine.snapshot()['recorded_samples'] > 260_000)
        assert controller.request('STOP', source='tcp')['ok']
        assert controller.finished.wait(8)
        assert controller.writer is None
        files = [p for p in controller.run_dir.rglob('*') if p.is_file()]
        take = controller.take
        if fail_repair:
            assert take['status'] == 'error'
            assert any('WAV retained' in e for e in take['errors'])
            assert any(p.suffix == '.wav' for p in files)
        else:
            assert take['status'] == 'complete', take
            assert (take['audio_chunk_seconds'], take['mp3_time_expansion']) == (1, speed)
            assert take['mp3_parts'] >= 2
            # Parts sit in the run folder like FLIR-only MP4 parts; the WAV staging is gone.
            assert sorted(p.name for p in files) == [
                f'microphone_take01_part{i:04d}_{speed}x.mp3' for i in range(1, take['mp3_parts'] + 1)]
            assert take['mp3_first_part'] == files[0].name and files[0].parent == controller.run_dir
            assert files[0].stat().st_size > 1000
            assert not list(controller.run_dir.glob('.audio_*'))
    finally:
        shutdown(controller)
        source.stop()
        engine.close()


def test_normal_speed_mp3_duration_and_no_sidecar(tmp_path):
    wav = tmp_path / 'input.wav'
    with wave.open(str(wav), 'wb') as handle:
        handle.setparams((1, 2, 200_000, 0, 'NONE', 'not compressed'))
        tone = (np.sin(np.arange(200_000) * 2 * np.pi * 1000 / 200_000) * 12000).astype('<i2')
        handle.writeframes(tone.tobytes())
    output = export_mp3([wav], tmp_path / 'normal.mp3', time_expansion=1, write_metadata=False)
    # Count MPEG-1 layer III frames in the real encoded output, including padding.
    assert 1 <= mp3_seconds(output) < 1.15
    assert not output.with_suffix('.mp3.json').exists()


def test_camera_module_import_does_not_require_camera_sdks(monkeypatch):
    from ultramic_studio.recorder.cameras import runtime as camera_runtime
    def fail():
        raise AssertionError('Seek SDK must load only when connecting')
    monkeypatch.setattr(camera_runtime, 'find_seek_dll', fail)
    capture = importlib.import_module('ultramic_studio.recorder.cameras.capture')
    assert capture.seek is None
    assert capture.PySpin is None


def test_gui_modes_and_draggable_preview_panels(tmp_path, monkeypatch):
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    from PySide6 import QtCore, QtTest, QtWidgets
    from ultramic_studio import gui
    from ultramic_studio.recorder.ui.window import UnifiedWindow
    monkeypatch.setattr(gui, 'list_devices', lambda: [])
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    window = UnifiedWindow(DemoCameraCore())
    window.output.setText(str(tmp_path))
    window.resize(1420, 950)
    window.show()
    def pump(check):
        def tick():
            app.processEvents()
            return check()
        wait_for(tick)
    try:
        pump(lambda: len(window._preview_labels) == 3 and
             window._preview_rows and window._preview_rows[0].count() >= 2)
        row = window._preview_rows[0]
        before = row.sizes()
        handle = row.handle(1)
        point = handle.rect().center()
        QtTest.QTest.mousePress(handle, QtCore.Qt.MouseButton.LeftButton, pos=point)
        QtTest.QTest.mouseMove(handle, point + QtCore.QPoint(60, 0), delay=20)
        QtTest.QTest.mouseRelease(handle, QtCore.Qt.MouseButton.LeftButton,
                                 pos=point + QtCore.QPoint(60, 0))
        app.processEvents()
        assert row.sizes() != before
        window.record_mode.setCurrentIndex(4)
        assert window.record_mode.currentText() == 'Seek only'
        assert window.controller.options['recording_mode'] == 'seek_only'
        assert window.record.isEnabled()
        assert window.sample_mode.isEnabled()
        assert window.calibration.isEnabled()
        window.record_mode.setCurrentIndex(2)
        assert window.controller.options['recording_mode'] == 'flir_mp4'
        assert window.record.isEnabled()
        window.command('START')
        pump(lambda: window.controller.take['frame_counts'].get('flir_cam1', 0) > 2)
        window.command('STOP')
        pump(lambda: window.controller.state == 'idle')
        flir_folder = window.controller.run_dir
        window.record_mode.setCurrentIndex(3)
        assert not window.record.isEnabled()
        window.mode.setCurrentIndex(1)
        window.toggle_connection()
        pump(lambda: window.record.isEnabled())
        window.command('START')
        pump(lambda: window.engine.snapshot()['recorded_samples'] > 40_000)
        window.command('STOP')
        pump(lambda: window._last_mp3 is not None)
        assert window._last_mp3.exists()
        assert not window.exports
        assert window.controller.run_dir != flir_folder
        assert {p.suffix for p in flir_folder.iterdir()} == {'.mp4'}
        assert {p.suffix for p in window.controller.run_dir.iterdir()} == {'.mp3'}
    finally:
        window.close()
        pump(lambda: window._shutdown_complete)
