"""Crash-safe 10x MP3 parts that match the WAV parts sample for sample."""
import json
import threading
import time

import numpy as np
import pytest

from audio_helpers import RATE, feed, mp3_seconds, wait_for
from ultramic_studio.core import AudioBlock, RecordingConfig, SessionWriter
from ultramic_studio.export import make_encoder
from ultramic_studio.mp3_chunks import LiveMp3Chunks, rebuild_mp3, repair_mp3_chunks, wav_frames
from ultramic_studio.synchronized import SynchronizedAudioEngine


def assert_part_duration(path, samples, expansion=10):
    expected = samples / RATE * expansion
    assert expected <= mp3_seconds(path) < expected + 0.15, path.name


def tone(first, count):
    t = np.arange(first, first + count) / RATE
    return (np.sin(2 * np.pi * 45_000 * t) * 8000).astype('<i2').tobytes()


def writer_with_parts(tmp_path, folder='take01', mp3_dir=None, segment_seconds=1):
    session = tmp_path / folder
    config = RecordingConfig(output=tmp_path, pre_seconds=0, segment_seconds=segment_seconds, auto_mp3=False,
                             mp3_dir=mp3_dir or session / 'mp3_parts', mp3_stem='microphone_take01',
                             mp3_time_expansion=10)
    return SessionWriter(config, 0, [], {'source': 'manual'}, destination=session)


def write_seconds(writer, seconds):
    total = round(seconds * RATE)
    for first in range(0, total, 2048):
        count = min(2048, total - first)
        writer.write(AudioBlock(tone(first, count), first))


def parts_log(path):
    lines = path.read_text(encoding='utf-8').splitlines()
    return [json.loads(line) for line in lines]


def test_live_parts_rotate_with_the_wav_parts_and_complete_parts_are_final(tmp_path):
    writer = writer_with_parts(tmp_path)
    write_seconds(writer, 3.5)
    writer.close()
    assert writer.mp3.join(20)
    folder = tmp_path / 'take01' / 'mp3_parts'
    names = sorted(p.name for p in folder.glob('*.mp3'))
    assert names == [f'microphone_take01_part000{i}_10x.mp3' for i in (1, 2, 3, 4)]
    for index, samples in zip((1, 2, 3, 4), (200_000, 200_000, 200_000, 100_000)):
        assert wav_frames(tmp_path / 'take01' / f'audio_000{index}.wav') == samples
        assert_part_duration(folder / f'microphone_take01_part000{index}_10x.mp3', samples)
    entries = parts_log(tmp_path / 'take01' / 'mp3_parts.jsonl')
    assert [(e['part'], e['samples'], e['status'], e['source']) for e in entries] == [
        (1, 200_000, 'complete', 'live'), (2, 200_000, 'complete', 'live'),
        (3, 200_000, 'complete', 'live'), (4, 100_000, 'complete', 'live')]
    assert [e['first_file_sample'] for e in entries] == [0, 200_000, 400_000, 600_000]
    meta = json.loads((tmp_path / 'take01' / 'session.json').read_text(encoding='utf-8'))
    assert (meta['mp3_dir'], meta['mp3_stem'], meta['mp3_time_expansion'], meta['mp3_log']) == (
        'mp3_parts', 'microphone_take01', 10, 'mp3_parts.jsonl')


def test_a_crash_leaves_only_the_open_part_partial_and_repair_rebuilds_it(tmp_path):
    session = tmp_path / 'take01'
    writer = writer_with_parts(tmp_path, segment_seconds=3)
    write_seconds(writer, 8.5)
    wait_for(lambda: writer.mp3.snapshot()['queued_bytes'] == 0 and writer.mp3.snapshot()['parts_complete'] == 2,
             timeout=20)
    # A crash stops the encoder without finishing the open part.
    writer.mp3.close()
    assert writer.mp3.join(20)
    folder = session / 'mp3_parts'
    partial = folder / 'microphone_take01_part0003_10x.partial.mp3'
    assert (folder / 'microphone_take01_part0001_10x.mp3').is_file()
    assert (folder / 'microphone_take01_part0002_10x.mp3').is_file()
    assert not (folder / 'microphone_take01_part0003_10x.mp3').exists()
    # Part 3 holds 2.5 s; all but the held-back last second was encoded and flushed.
    assert 10 < mp3_seconds(partial, allow_cut_end=True) <= 25
    parts = repair_mp3_chunks(session)
    assert [(p['part'], p['samples']) for p in parts] == [(1, 600_000), (2, 600_000), (3, 500_000)]
    assert [p['source'] for p in parts] == ['live', 'live', 'rebuilt_from_wav']
    assert not partial.exists()
    assert_part_duration(folder / 'microphone_take01_part0003_10x.mp3', 500_000)
    writer.close()


class GatedEncoder:
    """A real encoder whose encoding waits until the test opens the gate."""

    def __init__(self, gate):
        self.gate = gate
        self.real = make_encoder(RATE, 10, 5)

    def encode(self, pcm):
        assert self.gate.wait(10)
        return self.real.encode(pcm)

    def flush(self):
        return self.real.flush()


def test_a_slow_encoder_never_blocks_capture_and_drops_only_that_part(tmp_path):
    gate = threading.Event()
    chunks = LiveMp3Chunks(tmp_path / 'mp3', 'microphone_take01', queue_seconds=.5, holdback_seconds=0,
                           encoder_factory=lambda: GatedEncoder(gate))
    chunks.begin(1, 0, 'audio_0001.wav')
    started = time.perf_counter()
    for first in range(0, 160_000, 2048):    # 0.8 s of audio against a 0.5 s budget
        chunks.write(tone(first, 2048))
    assert time.perf_counter() - started < .5
    assert chunks.snapshot()['needs_repair'] == [1]
    gate.set()
    # The abandoned part's queued audio is skipped, so the encoder recovers at once.
    wait_for(lambda: chunks.snapshot()['queued_bytes'] == 0, timeout=2)
    chunks.end(1)
    chunks.begin(2, 100_352, 'audio_0002.wav')
    chunks.write(tone(0, 40_000))
    chunks.end(2)
    chunks.close()
    assert chunks.join(20)
    folder = tmp_path / 'mp3'
    assert not (folder / 'microphone_take01_part0001_10x.mp3').exists()
    assert_part_duration(folder / 'microphone_take01_part0002_10x.mp3', 40_000)
    assert [(e['part'], e['status']) for e in parts_log(folder / 'microphone_take01_parts.jsonl')] == [(1, 'needs_repair'), (2, 'complete')]


@pytest.mark.parametrize('cut, expected, sources', [
    # Inside the open part: the held-back last second is trimmed, so nothing is re-encoded.
    (440_000, [(1, 200_000), (2, 200_000), (3, 40_000)], ['live', 'live', 'live']),
    # Back across a part boundary: the closed part is rebuilt and the cut part removed.
    (340_000, [(1, 200_000), (2, 140_000)], ['live', 'rebuilt_from_wav']),
])
def test_a_retroactive_stop_leaves_mp3_parts_matching_the_cut(tmp_path, cut, expected, sources):
    engine = SynchronizedAudioEngine(RecordingConfig(output=tmp_path, pre_seconds=0, auto_mp3=False))
    engine.set_clock_mapping(0, 500, 1)
    data = (np.sin(np.arange(500_000) / 7) * 9000).astype(np.int16)
    folder = tmp_path / 'take01'
    try:
        assert engine.start_at(1, 1_000_000_000, folder, segment_seconds=1, mp3_dir=folder / 'mp3_parts',
                               mp3_stem='microphone_take01', mp3_time_expansion=10).result(2)['ok']
        for first in range(0, len(data), 2048):
            feed(engine, data, first, min(first + 2048, len(data)))
        wait_for(lambda: engine.snapshot()['recorded_samples'] == 500_000, timeout=20)
        assert engine.stop_at(1, 1_000_000_000 + cut * 5000).result(5)['ok']
        # Repair starts only once the take's live encoder has finished its queued parts.
        assert engine.stopped_mp3_parts(2) is None
        assert engine.stopped_mp3_parts(1).join(20)
        parts = repair_mp3_chunks(folder)
    finally:
        engine.close()
    assert [(p['part'], p['samples']) for p in parts] == expected
    assert [p['source'] for p in parts] == sources
    mp3s = sorted(p.name for p in (folder / 'mp3_parts').glob('*.mp3'))
    assert mp3s == [f'microphone_take01_part000{part}_10x.mp3' for part, _ in expected]
    for part, samples in expected:
        assert wav_frames(folder / f'audio_000{part}.wav') == samples
        assert_part_duration(folder / 'mp3_parts' / f'microphone_take01_part000{part}_10x.mp3', samples)


def test_rebuild_finds_a_crashed_microphone_only_staging_folder(tmp_path):
    run = tmp_path / 'mouse_20261209_101010'
    run.mkdir()
    writer = writer_with_parts(run, '.audio_x1y2/capture', mp3_dir=run / 'mp3_parts')
    write_seconds(writer, 1.5)
    writer.mp3.close()
    assert writer.mp3.join(20)
    results = rebuild_mp3(run)
    writer.close()
    assert len(results) == 1
    session, parts = results[0]
    assert session == run / '.audio_x1y2' / 'capture'
    assert [(p['part'], p['samples']) for p in parts] == [(1, 200_000), (2, 100_000)]
    assert sorted(p.name for p in (run / 'mp3_parts').iterdir() if p.suffix == '.mp3') == [
        'microphone_take01_part0001_10x.mp3', 'microphone_take01_part0002_10x.mp3']
    assert_part_duration(run / 'mp3_parts' / 'microphone_take01_part0002_10x.mp3', 100_000)


def test_repair_refuses_a_manifest_that_points_outside_its_folder(tmp_path):
    session = tmp_path / 'take01'
    session.mkdir()
    (session / 'session.json').write_text(json.dumps({
        'segments': [{'file': '../elsewhere.wav', 'first_file_sample': 0, 'samples': 1}],
        'mp3_dir': 'mp3_parts', 'mp3_stem': 'microphone_take01', 'mp3_time_expansion': 10}), encoding='utf-8')
    with pytest.raises(ValueError, match='Invalid audio part'):
        repair_mp3_chunks(session)
