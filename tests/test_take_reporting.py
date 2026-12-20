"""Characterize the externally saved take and audio-output contracts."""
import json
import wave

import pytest

from ultramic_studio.recorder.audio_output import finish_mp3
from ultramic_studio.recorder.take_reporting import collect_audio_report, new_take_report


def make_report(microphone=True):
    return new_take_report(
        take_number=2,
        options={'label': 'session', 'recording_mode': 'combined', 'sample_mode': 'custom',
                 'microphone': microphone},
        info={'label': 'trial'}, request_ns=1000, seek_fps=2.5,
        calibration={'name': 'none', 'scale': 1.0, 'offset_c': 0.0,
                     'input_units': 'C', 'output_units': 'C'},
        shutter_settings={'automatic': True, 'hz': 1.0}, requested_utc='2026-01-01T00:00:00Z',
        audio_demo=False, camera_demo=True, flir_cams=[{'index': 0, 'serial': 'DEMO'}],
    )


def test_initial_report_preserves_public_fields_and_independent_collections():
    report = make_report()
    assert set(report) == {
        'schema_version', 'take_id', 'label', 'recording_mode', 'sample_mode', 'seek_video_fps',
        'seek_calibration', 'shutter_settings', 'status', 'requested_utc', 'request_monotonic_ns',
        'shared_start_monotonic_ns', 'shared_stop_monotonic_ns', 'microphone_enabled', 'audio_status',
        'audio_demo', 'camera_demo', 'first_streams', 'frame_counts', 'frame_id_gaps', 'events', 'errors',
        'event_count', 'events_truncated', 'event_log', 'received_frame_counts', 'written_frame_counts',
        'dropped_frame_counts', 'recovery_counts', 'has_gaps', 'gaps', 'gap_count', 'segments',
        'camera_serials', 'timing_note',
    }
    assert (report['schema_version'], report['take_id'], report['label'], report['status']) == (2, 2, 'trial', 'starting')
    assert report['request_monotonic_ns'] == 1000
    assert report['audio_status'] == 'pending' and report['camera_serials'] == {'0': 'DEMO'}
    assert report['event_log'] == 'take02_events.jsonl'
    report['errors'].append('one')
    assert make_report()['errors'] == []
    assert make_report(microphone=False)['audio_status'] == 'disabled'


def test_audio_report_preserves_sample_offset_and_missing_session_error(tmp_path):
    take = make_report()
    take.update(audio_path='microphone/take02', shared_start_monotonic_ns=1000)
    collect_audio_report(take, tmp_path)
    assert take['audio_status'] == 'error'
    assert take['errors'] == ['Audio session manifest is missing.']

    take['errors'].clear()
    session = tmp_path / take['audio_path']
    session.mkdir(parents=True)
    (session / 'session.json').write_text(json.dumps({
        'status': 'complete', 'recorded_samples': 500, 'separate_pretrigger_samples': 20,
        'first_saved_monotonic_ns': 1003, 'timestamp_source': 'synthetic',
    }), encoding='utf-8')
    collect_audio_report(take, tmp_path)
    assert (take['audio_status'], take['audio_samples'], take['separate_pretrigger_samples']) == ('complete', 500, 20)
    assert take['first_streams']['microphone'] == {
        'host_monotonic_ns': 1003, 'offset_from_seek_ns': 3,
        'timestamp_source': 'synthetic', 'file_sample': 0,
    }


def test_mp3_parts_failure_retains_wav_and_only_verified_parts_remove_staging(tmp_path):
    staging = tmp_path / '.audio_fixture'
    session = staging / 'capture'
    session.mkdir(parents=True)
    (session / 'session.json').write_text(json.dumps({
        'recorded_samples': 300, 'mp3_dir': '../..', 'mp3_stem': 'microphone_take02', 'mp3_time_expansion': 10,
        'segments': [{'file': 'audio_0001.wav', 'first_file_sample': 0, 'samples': 200},
                     {'file': 'audio_0002.wav', 'first_file_sample': 200, 'samples': 100}]}), encoding='utf-8')
    for name, frames in (('audio_0001.wav', 200), ('audio_0002.wav', 100)):
        with wave.open(str(session / name), 'wb') as handle:
            handle.setparams((1, 2, 200_000, 0, 'NONE', 'not compressed'))
            handle.writeframes(bytes(2 * frames))
    take = {'audio_path': '.audio_fixture/capture'}
    names = ['microphone_take02_part0001_10x.mp3', 'microphone_take02_part0002_10x.mp3']

    def parts(written=2, samples=(200, 100)):
        def repair(session_dir):
            assert session_dir == session
            entries = []
            for index, (name, count) in enumerate(zip(names, samples)):
                if index < written:
                    (tmp_path / name).write_bytes(b'mp3' * (index + 1))
                entries.append(dict(part=index + 1, file=name, first_file_sample=200 * index, samples=count,
                                    bytes=3 * (index + 1), status='complete', source='live'))
            return entries
        return repair

    def fail(session_dir):
        raise OSError('encoder unavailable')

    # Encoder failure, a part missing on disk, and parts that do not cover every sample all keep the WAV.
    for repair in (fail, parts(written=1), parts(samples=(200, 99))):
        with pytest.raises(RuntimeError, match='recoverable WAV retained'):
            finish_mp3(take, tmp_path, staging, repair=repair)
        assert (session / 'audio_0002.wav').is_file()
        assert 'mp3_parts' not in take

    assert finish_mp3(take, tmp_path, staging, repair=parts())
    assert (take['mp3_parts'], take['mp3_dir'], take['mp3_first_part']) == (2, '.', names[0])
    assert sorted(p.name for p in tmp_path.iterdir()) == names
    assert not staging.exists()
