"""A Stop after many hours must not load the whole timing logs into memory."""
import csv
import tracemalloc

from ultramic_studio.core import AudioBlock, RecordingConfig
from ultramic_studio.synchronized import AlignedSessionWriter, TimedBlock

ROWS = 60_000
FRAMES = 4


def long_writer(tmp_path):
    config = RecordingConfig(output=tmp_path, pre_seconds=0, auto_mp3=False)
    writer = AlignedSessionWriter(config, 0, {'take_id': 1, 'target_ns': 0, 'source': 'manual'},
                                  tmp_path / 'take01')
    pcm = b'\x01\x00' * FRAMES
    for index in range(ROWS):
        start = index * FRAMES
        block = AudioBlock(pcm, start, None, None, 1_000 + start)
        writer.write_timed(TimedBlock(block, start * 5000, 'host_receipt_estimate_latency_unknown', None))
    return writer


def read_rows(path):
    with path.open(newline='', encoding='utf-8') as handle:
        return list(csv.reader(handle))


def test_stop_truncation_memory_does_not_grow_with_take_length(tmp_path):
    writer = long_writer(tmp_path)
    keep = ROWS * FRAMES - 10          # cut inside the third-from-last block
    tracemalloc.start()
    try:
        writer.truncate_to(keep)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    writer.close()
    assert peak < 2 * 1024 * 1024, f'truncate_to used {peak / 2**20:.1f} MiB'
    for name in ('audio_blocks.csv', 'audio_timing.csv'):
        rows = read_rows(tmp_path / 'take01' / name)
        # Header + every block that starts before the cut; the last one is clipped to 2 frames.
        assert len(rows) == 1 + ROWS - 2, name
        assert rows[-1][1] == str(keep - 2) and rows[-1][2] == '2', name
        assert rows[-2][1] == str(keep - 6) and rows[-2][2] == '4', name
    assert writer.total == keep


def test_a_cut_many_read_chunks_back_keeps_every_earlier_row_intact(tmp_path):
    writer = long_writer(tmp_path)
    before = read_rows(tmp_path / 'take01' / 'audio_blocks.csv')
    keep = 1_000 * FRAMES + 1          # ~59k rows (MBs) behind the end of the file
    writer.truncate_to(keep)
    writer.close()
    rows = read_rows(tmp_path / 'take01' / 'audio_blocks.csv')
    assert rows[:1001] == before[:1001]
    assert rows[1001] == before[1001][:2] + ['1'] + before[1001][3:]
    assert len(rows) == 1002


def test_manifest_lists_every_wav_part_without_rewriting_every_second(tmp_path, monkeypatch):
    import json
    import time
    from ultramic_studio import core
    writes = []
    real = core.atomic_json
    monkeypatch.setattr(core, 'atomic_json', lambda path, data: (writes.append(path.name), real(path, data)))
    writer = core.SessionWriter(RecordingConfig(output=tmp_path, pre_seconds=0, segment_seconds=1,
                                                auto_mp3=False), 0, [], {'source': 'manual'},
                                destination=tmp_path / 'take')
    clock = [time.monotonic()]
    writer._clock = lambda: clock[0]
    initial = len(writes)
    for index in range(20):                      # 20 s of wall time, 5 s of 200 kHz audio
        clock[0] += 1
        writer.write(AudioBlock(b'\x00\x00' * 50_000, index * 50_000))
        manifest = json.loads((tmp_path / 'take' / 'session.json').read_text())
        # A crash at any moment must leave a manifest naming every WAV part on disk.
        assert len(manifest['segments']) == len(list((tmp_path / 'take').glob('audio_*.wav')))
    writer.close()
    assert len(manifest['segments']) == 5
    assert len(writes) - initial <= 8, writes


def test_stop_truncation_exactly_on_a_block_boundary_keeps_whole_blocks(tmp_path):
    writer = long_writer(tmp_path)
    keep = (ROWS - 3) * FRAMES
    writer.truncate_to(keep)
    writer.close()
    rows = read_rows(tmp_path / 'take01' / 'audio_timing.csv')
    assert len(rows) == 1 + ROWS - 3
    assert rows[-1][1] == str(keep - FRAMES) and rows[-1][2] == str(FRAMES)
