"""Fast soak: push hours of synthetic 200 kHz audio through the recording engine, then Stop.

Reproduces in minutes what a long take does to the audio writer: memory growth,
the Stop path (which once read every timing row of the take into memory), and
output integrity. Blocks are 10 ms, like the microphone callback, so an 8 h
soak writes about 2.9 million rows to each timing CSV and 11.5 GB of WAV.

    .venv\\Scripts\\python scripts\\soak_audio_engine.py --hours 8
    .venv\\Scripts\\python scripts\\soak_audio_engine.py --hours 0.25 --mp3

Output goes to a temporary folder that is deleted afterwards unless --keep is given.
With --mp3 the live encoder cannot keep up with faster-than-real-time input, so
some parts are rebuilt from WAV at Stop; use it with short soaks.
"""
from __future__ import annotations

import argparse
import csv
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

from ultramic_studio.core import AudioBlock, RecordingConfig  # noqa: E402
from ultramic_studio.mp3_chunks import rebuilt_count, repair_mp3_chunks, verify_mp3_parts, wav_frames  # noqa: E402
from ultramic_studio.recorder.reliability import process_resources  # noqa: E402
from ultramic_studio.synchronized import SynchronizedAudioEngine, _reverse_lines  # noqa: E402

RATE = 200_000
T0_NS = 1_000_000_000
STOP_BUDGET_S = 3.0          # the coordinator waits this long for the audio Stop
MEMORY_BUDGET_MB = 200.0


def _last_row(path):
    with path.open('rb') as handle:
        _, line = next(_reverse_lines(handle))
    return next(csv.reader([line.decode('utf-8').rstrip('\r')]))


def _wait(check, timeout, what):
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() > deadline:
            raise TimeoutError(what)
        time.sleep(.01)


def run(hours, block, chunk, mp3, output):
    root = Path(tempfile.mkdtemp(prefix='ultramic_soak_', dir=output))
    engine = SynchronizedAudioEngine(RecordingConfig(output=root, pre_seconds=0, auto_mp3=False))
    engine.set_clock_mapping(0, 500, 1)
    folder = root / 'take01'
    total = round(hours * 3600 * RATE) // block * block
    noise = np.random.default_rng(1).normal(0, 3000, RATE + block).astype('<i2').tobytes()
    options = dict(segment_seconds=chunk)
    if mp3:
        options.update(mp3_dir=folder / 'mp3_parts', mp3_stem='microphone_take01', mp3_time_expansion=10)
    report = dict(hours=hours, block_samples=block, chunk_seconds=chunk, mp3=mp3, folder=str(folder))
    samples = [dict(simulated_h=0.0, wall_s=0.0, **process_resources())]
    try:
        if not engine.start_at(1, T0_NS, folder, **options).result(10)['ok']:
            raise RuntimeError(engine.snapshot()['error'])
        started = time.perf_counter()
        report_every = 1800 * RATE // block * block   # every 30 simulated minutes
        for first in range(0, total, block):
            offset = 2 * (first % RATE)
            adc = 1 + first / RATE
            while engine.inbox.qsize() > 448:
                time.sleep(.0002)
            if not engine.feed(AudioBlock(noise[offset:offset + 2 * block], first, adc, adc + .02,
                                          round((adc + .02) * 1e9))):
                raise RuntimeError(engine.snapshot()['error'] or 'The engine refused a block.')
            if first and first % report_every == 0:
                sample = dict(simulated_h=round(first / RATE / 3600, 2),
                              wall_s=round(time.perf_counter() - started, 1), **process_resources())
                samples.append(sample)
                print(json.dumps(sample), flush=True)
        _wait(lambda: engine.snapshot()['recorded_samples'] == total, 600, 'The writer did not catch up.')
        report['feed_wall_s'] = round(time.perf_counter() - started, 1)
        samples.append(dict(simulated_h=round(total / RATE / 3600, 2), wall_s=report['feed_wall_s'],
                            **process_resources()))

        # A Stop that arrives after its last blocks were written cuts them off (truncate_to).
        cut = total - RATE // 10
        clock = time.perf_counter()
        result = engine.stop_at(1, T0_NS + cut * 5000).result(300)
        report['stop_command_s'] = round(time.perf_counter() - clock, 3)
        if not result['ok']:
            raise RuntimeError(result['error'])
        _wait(lambda: not engine.snapshot()['recording'], 300, 'The take did not close.')
        report['stop_total_s'] = round(time.perf_counter() - clock, 3)
        samples.append(dict(simulated_h=samples[-1]['simulated_h'], wall_s=round(time.perf_counter() - started, 1),
                            after='stop', **process_resources()))

        meta = json.loads((folder / 'session.json').read_text(encoding='utf-8'))
        frames = [wav_frames(folder / segment['file']) for segment in meta['segments']]
        report.update(status=meta['status'], recorded_samples=meta['recorded_samples'], expected_samples=cut,
                      wav_parts=len(frames), wav_samples=sum(frames),
                      expected_wav_parts=-(-cut // (chunk * RATE)))
        last_block, last_timing = _last_row(folder / 'audio_blocks.csv'), _last_row(folder / 'audio_timing.csv')
        report['csv_last_rows_end_at_cut'] = (int(last_block[1]) + int(last_block[2]) == cut and
                                              int(last_timing[1]) + int(last_timing[2]) == cut)
        if mp3:
            clock = time.perf_counter()
            if not engine.stopped_mp3_parts(1).join(600):
                raise TimeoutError('The live MP3 encoder did not finish.')
            parts = repair_mp3_chunks(folder)
            verify_mp3_parts(folder, parts)
            report.update(mp3_parts=len(parts), mp3_rebuilt=rebuilt_count(parts),
                          mp3_repair_s=round(time.perf_counter() - clock, 1))
    finally:
        engine.close()
    report['resources'] = samples
    if 'private_mb' in samples[0]:
        report['private_mb_growth_peak'] = round(max(s['private_mb'] for s in samples) - samples[0]['private_mb'], 1)
    checks = dict(
        stop_within_budget=report['stop_command_s'] <= STOP_BUDGET_S,
        memory_within_budget=report.get('private_mb_growth_peak', 0) <= MEMORY_BUDGET_MB,
        session_complete=report['status'] == 'complete',
        samples_match=report['recorded_samples'] == report['wav_samples'] == cut,
        wav_parts_match=report['wav_parts'] == report['expected_wav_parts'],
        csv_trimmed=report['csv_last_rows_end_at_cut'],
    )
    report['checks'] = checks
    report['passed'] = all(checks.values())
    return root, report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--hours', type=float, default=8.0, help='Simulated recording length (default 8)')
    parser.add_argument('--block', type=int, default=2000, help='Samples per block (default 2000 = 10 ms)')
    parser.add_argument('--chunk', type=int, default=30, help='WAV/MP3 part length in seconds (default 30)')
    parser.add_argument('--mp3', action='store_true', help='Also write live 10x MP3 parts (use short soaks)')
    parser.add_argument('--output', type=Path, default=None, help='Folder for the temporary take (default: TEMP)')
    parser.add_argument('--keep', action='store_true', help='Keep the recorded files')
    parser.add_argument('--report', type=Path, help='Also write the JSON report to this file')
    args = parser.parse_args(argv)
    if RATE % args.block:
        parser.error('--block must divide 200000')
    root, report = run(args.hours, args.block, args.chunk, args.mp3, args.output)
    text = json.dumps(report, indent=2)
    print(text)
    if args.report:
        args.report.write_text(text, encoding='utf-8')
    if not args.keep:
        shutil.rmtree(root, ignore_errors=True)
    print('PASS' if report['passed'] else 'FAIL: ' + ', '.join(k for k, ok in report['checks'].items() if not ok))
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    sys.exit(main())
