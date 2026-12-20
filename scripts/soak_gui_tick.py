"""Fast GUI soak: run the recorder window's timer tick far faster than real time while recording.

Opens the real recorder window with synthetic cameras and microphone, records one
Cameras + microphone take, and calls UnifiedWindow.tick() --ticks times
(300,000 = 6.7 h of the normal 80 ms ticks). Every --every ticks it logs private
memory and the Windows handle, GDI and USER object counts. A per-tick leak (for
example a style sheet or pixmap created on every tick) shows as steady growth after
warm-up; a flat line clears the GUI timer path.

Per-frame work (new camera frames, new audio) still arrives at real-time rates, so
leaks per frame need a long real-time run (the overnight lab soaks) instead.

    .venv\\Scripts\\python scripts\\soak_gui_tick.py --ticks 300000

A window opens for the duration. Recorded files go to a temporary folder that is
deleted afterwards unless --keep is given. Your saved recorder settings are not used
or changed.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# Allowed growth from the first post-warm-up sample to the last one.
LIMITS = dict(gdi_objects=50, user_objects=50, handles=300, private_mb=150.0)


def run(ticks, every, warmup, root, offscreen):
    if offscreen:
        os.environ['QT_QPA_PLATFORM'] = 'offscreen'
    from ultramic_studio.settings import redirect_settings
    redirect_settings(root / 'preferences')
    from PySide6 import QtWidgets
    from ultramic_studio.recorder.cameras.demo import DemoCameraCore
    from ultramic_studio.recorder.reliability import process_resources
    from ultramic_studio.recorder.ui.window import UnifiedWindow

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    window = UnifiedWindow(DemoCameraCore(), demo_audio=True)
    window.timer.stop()          # this script drives tick() itself
    window.output.setText(str(root))
    window.show()

    def pump(check, timeout, what):
        deadline = time.monotonic() + timeout
        while not check():
            if time.monotonic() > deadline:
                raise TimeoutError(what)
            window.tick()
            app.processEvents()
            time.sleep(.01)

    samples = []
    try:
        pump(lambda: window.controller.cameras_ready and window.engine is not None and window.record.isEnabled(),
             60, 'Synthetic cameras and microphone did not become ready.')
        window.command('START')
        pump(lambda: window.controller.state == 'recording', 30, 'Recording did not start.')
        started = time.perf_counter()
        for tick in range(ticks + 1):
            window.tick()
            app.processEvents()
            if tick % every == 0:
                sample = dict(tick=tick, wall_s=round(time.perf_counter() - started, 1),
                              state=window.controller.state, **process_resources())
                samples.append(sample)
                print(json.dumps(sample), flush=True)
        window.command('STOP')
        pump(lambda: window.controller.state == 'idle', 120, 'The take did not finish saving.')
        take = window.controller.take
        status = take['status']
    finally:
        window.close()
        try:
            pump(lambda: window._shutdown_complete, 60, 'The window did not shut down.')
        except TimeoutError as exc:
            print(exc, file=sys.stderr)
    baseline = next((s for s in samples if s['tick'] >= warmup), samples[0])
    growth = {key: round(samples[-1][key] - baseline[key], 1) for key in LIMITS if key in baseline}
    checks = {f'{key}_flat': growth[key] <= LIMITS[key] for key in growth}
    checks['take_saved'] = status in ('complete', 'complete_with_gaps')
    # Samples taken after the take ended (window closed, recording stopped) prove nothing.
    checks['recording_throughout'] = all(sample['state'] == 'recording' for sample in samples)
    report = dict(ticks=ticks, simulated_hours=round(ticks * .08 / 3600, 2), offscreen=offscreen,
                  take_status=status, take_errors=take['errors'], warmup_tick=baseline['tick'],
                  growth_after_warmup=growth, limits=LIMITS, checks=checks, passed=all(checks.values()),
                  samples=samples)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--ticks', type=int, default=300_000, help='Timer ticks to run (default 300000)')
    parser.add_argument('--every', type=int, default=10_000, help='Sample resources every N ticks')
    parser.add_argument('--warmup', type=int, default=20_000, help='Ticks before growth is measured')
    parser.add_argument('--offscreen', action='store_true',
                        help='No visible window (Windows GDI/USER counts then do not apply)')
    parser.add_argument('--output', type=Path, default=None, help='Folder for the temporary take (default: TEMP)')
    parser.add_argument('--keep', action='store_true', help='Keep the recorded files')
    parser.add_argument('--report', type=Path, help='Also write the JSON report to this file')
    args = parser.parse_args(argv)
    root = Path(tempfile.mkdtemp(prefix='ultramic_gui_soak_', dir=args.output))
    try:
        report = run(args.ticks, args.every, args.warmup, root, args.offscreen)
    finally:
        if not args.keep:
            shutil.rmtree(root, ignore_errors=True)
    summary = {key: value for key, value in report.items() if key != 'samples'}
    print(json.dumps(summary, indent=2))
    if args.report:
        args.report.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print('PASS' if report['passed'] else 'FAIL: ' + ', '.join(k for k, ok in report['checks'].items() if not ok))
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    sys.exit(main())
