"""Crash-safe MP3 parts written while recording.

Every WAV part (audio_0001.wav, audio_0002.wav, ...) gets an MP3 part holding
exactly the same samples. Parts are encoded live on their own thread, flushed
every second, and renamed from *.partial.mp3 to *.mp3 only once complete, so a
crash damages at most the part being written. repair_mp3_chunks() rebuilds any
missing, partial or stale part from its WAV after Stop or after a crash.

10x parts play the 200 kHz recording ten times slower, so ultrasound up to
100 kHz becomes audible (up to 10 kHz). Normal-speed (1x) parts keep only the
audible band below about 20 kHz.
"""
from __future__ import annotations

import json
import os
import queue
import re
import threading
import time
import wave
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .core import utc_now
from .export import export_mp3, make_encoder, publish

# Live encoding at quality 5 costs about half the CPU of quality 2 (measured:
# ~3% of one desktop core for continuous 10x), with no audible difference.
LIVE_QUALITY = 5
PARTS_FOLDER = 'mp3_parts'
PARTS_LOG = 'mp3_parts.jsonl'
# MP3 speed (time expansion) -> how it plays, and what it keeps.
SPEEDS = {10: ('10× slower', 'keeps ultrasound'), 1: ('normal speed', '<20 kHz only')}
# lameenc releases the GIL, so rebuilding several parts at once uses several cores.
REPAIR_WORKERS = 4


def part_name(stem: str, index: int, time_expansion: int, *, partial: bool = False) -> str:
    return f'{stem}_part{index:04d}_{time_expansion}x' + ('.partial.mp3' if partial else '.mp3')


def take_stem(take_id: int) -> str:
    return f'microphone_take{take_id:02d}'


def rebuilt_count(parts) -> int:
    return sum(entry.get('source') != 'live' for entry in parts)


def _entry(index, file, wav, first_file_sample, samples, time_expansion, status, source, size=None):
    """One line of the parts log; live encoding and repair must write identical fields."""
    entry = dict(part=index, file=file, wav=wav, first_file_sample=first_file_sample, samples=samples,
                 time_expansion=time_expansion, status=status, source=source, written_utc=utc_now())
    if size is not None:
        entry['bytes'] = size
    return entry


def _append(log, entry):
    log.write(json.dumps(entry) + '\n')
    log.flush()


class LiveMp3Chunks:
    """Encode MP3 parts on a worker thread without ever blocking audio capture.

    begin/write/truncate/end/close are called only by the WAV writer thread.
    The newest `holdback_seconds` of a part wait before encoding so that a Stop,
    which can cut a few blocks already written, trims them exactly. If the
    encoder falls more than `queue_seconds` of audio behind, the current part
    is abandoned and marked for repair instead of delaying capture.
    """

    def __init__(self, folder, stem, *, rate=200_000, time_expansion=10, log_path=None,
                 queue_seconds=30.0, holdback_seconds=1.0, encoder_factory=None):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.stem, self.rate, self.time_expansion = stem, rate, time_expansion
        self.encoder_factory = encoder_factory or (lambda: make_encoder(rate, time_expansion, LIVE_QUALITY))
        self.limit_bytes = max(1, round(queue_seconds * rate)) * 2
        self.holdback_bytes = round(holdback_seconds * rate) * 2
        # Producer side (WAV writer thread only): the open part, or None once ended or dropped.
        self._index = None
        self._held = deque()     # newest PCM of the open part, not yet queued
        self._held_bytes = 0
        self._sent = 0           # samples of the open part already queued for encoding
        self.queue = queue.SimpleQueue()
        self.lock = threading.Lock()
        self.queued_bytes = 0
        self.complete = 0
        self.needs_repair = []   # parts to rebuild from WAV; the worker skips their queued audio
        self.error = None
        self._part = None        # worker side: the part being encoded
        self._stopped = False
        self.log = Path(log_path or self.folder / f'{stem}_parts.jsonl').open('a', encoding='utf-8')
        self.thread = threading.Thread(target=self._run, name='MP3 parts', daemon=True)
        self.thread.start()

    # -- producer side ---------------------------------------------------------
    def _reset(self, index=None):
        self._index, self._sent = index, 0
        self._held.clear()
        self._held_bytes = 0

    def begin(self, index, first_file_sample, wav_name):
        self._reset(index)
        self.queue.put(('begin', index, first_file_sample, wav_name))

    def write(self, pcm):
        if self._index is None or not pcm:
            return
        self._held.append(pcm)
        self._held_bytes += len(pcm)
        while self._held and self._held_bytes - len(self._held[0]) >= self.holdback_bytes:
            self._push(self._held.popleft())

    def truncate(self, keep_samples):
        """Keep only the first `keep_samples` of the open part (a Stop cut).

        Exact while the cut lies in the held-back audio; otherwise the part is
        left for repair_mp3_chunks to rebuild from its WAV.
        """
        if self._index is None:
            return
        if keep_samples < self._sent:
            self._drop()
            return
        excess = self._sent + self._held_bytes // 2 - keep_samples
        while excess > 0 and self._held:
            last = self._held.pop()
            self._held_bytes -= len(last)
            n = len(last) // 2
            if n > excess:
                self._held.append(last[:2 * (n - excess)])
                self._held_bytes += 2 * (n - excess)
            excess -= n

    def end(self, index):
        if self._index == index:
            while self._held:
                self._push(self._held.popleft())
            self._reset()
        self.queue.put(('end', index))

    def close(self):
        """Finish queued work, leave an unfinished part as *.partial.mp3, and stop."""
        self._reset()
        self.queue.put(('close',))

    def _push(self, pcm):
        self._held_bytes -= len(pcm)
        with self.lock:
            fits = self.queued_bytes + len(pcm) <= self.limit_bytes
            if fits:
                self.queued_bytes += len(pcm)
        if fits:
            self._sent += len(pcm) // 2
            self.queue.put(('pcm', pcm))
        else:
            self._drop()

    def _drop(self):
        self._mark_repair(self._index)
        self.queue.put(('drop', self._index))
        self._reset()

    def join(self, timeout=None):
        self.thread.join(timeout)
        return not self.thread.is_alive()

    def snapshot(self):
        with self.lock:
            return dict(queued_bytes=self.queued_bytes, queued_mb=round(self.queued_bytes / 2 ** 20, 2),
                        parts_complete=self.complete, needs_repair=list(self.needs_repair),
                        error=self.error)

    # -- worker side -----------------------------------------------------------
    def _run(self):
        handlers = dict(pcm=self._on_pcm, begin=self._on_begin, drop=self._on_drop,
                        end=self._on_end, close=self._on_close)
        try:
            while not self._stopped:
                kind, *args = self.queue.get()
                try:
                    handlers[kind](*args)
                except Exception as exc:
                    self.error = f'{type(exc).__name__}: {exc}'
                    part, self._part = self._part, None
                    if part is not None:
                        self._mark_repair(part['index'])
                        try:
                            self._abandon(part, 'needs_repair')
                        except Exception:
                            pass
        finally:
            self.log.close()

    def _on_pcm(self, pcm):
        try:
            part = self._part
            if part is None:
                return
            with self.lock:
                abandoned = part['index'] in self.needs_repair
            if abandoned:
                # Rebuilt from WAV later; catching up would only delay the next part.
                self._part = None
                self._abandon(part, 'needs_repair')
                return
            part['handle'].write(part['encoder'].encode(pcm))
            part['samples'] += len(pcm) // 2
            now = time.monotonic()
            if now - part['flushed'] >= 1:
                part['handle'].flush()
                part['flushed'] = now
        finally:
            with self.lock:
                self.queued_bytes -= len(pcm)

    def _on_begin(self, index, first_file_sample, wav_name):
        if self._part is not None:
            self._abandon(self._part, 'partial')
            self._part = None
        try:
            self._part = self._open(index, first_file_sample, wav_name)
        except Exception:
            self._mark_repair(index)
            raise

    def _on_drop(self, index):
        if self._part is not None and self._part['index'] == index:
            part, self._part = self._part, None
            self._abandon(part, 'needs_repair')

    def _on_end(self, index):
        if self._part is not None and self._part['index'] == index:
            self._finish(self._part)
            self._part = None

    def _on_close(self):
        self._stopped = True
        if self._part is not None:
            self._abandon(self._part, 'partial')
            self._part = None

    def _open(self, index, first_file_sample, wav_name):
        final = self.folder / part_name(self.stem, index, self.time_expansion)
        if final.exists():
            raise FileExistsError(f'Refusing to overwrite {final.name}.')
        partial = self.folder / part_name(self.stem, index, self.time_expansion, partial=True)
        encoder = self.encoder_factory()
        return dict(index=index, first=first_file_sample, wav=wav_name, final=final, partial=partial,
                    handle=partial.open('wb'), encoder=encoder, samples=0, flushed=time.monotonic())

    def _finish(self, part):
        handle = part['handle']
        handle.write(part['encoder'].flush())
        handle.flush()
        os.fsync(handle.fileno())
        handle.close()
        publish(part['partial'], part['final'])
        self._log(part, 'complete', part['final'].stat().st_size)
        with self.lock:
            self.complete += 1

    def _abandon(self, part, status):
        handle = part['handle']
        if not handle.closed:
            handle.flush()
            handle.close()
        self._log(part, status)

    def _mark_repair(self, index):
        with self.lock:
            if index not in self.needs_repair:
                self.needs_repair.append(index)

    def _log(self, part, status, size=None):
        file = (part['final'] if status == 'complete' else part['partial']).name
        _append(self.log, _entry(part['index'], file, part['wav'], part['first'], part['samples'],
                                 self.time_expansion, status, 'live', size))


def wav_frames(path):
    with wave.open(str(path), 'rb') as handle:
        return handle.getnframes()


def _manifest(session_dir):
    return json.loads((session_dir / 'session.json').read_text(encoding='utf-8'))


def _settings(session_dir, meta):
    """Where a take's MP3 parts and their log live; takes recorded before live parts get defaults."""
    stem = meta.get('mp3_stem')
    if not stem:
        stem = take_stem(int(meta['take_id'])) if 'take_id' in meta else 'microphone'
    return (session_dir / meta.get('mp3_dir', PARTS_FOLDER), stem, int(meta.get('mp3_time_expansion', 10)),
            session_dir / meta.get('mp3_log', PARTS_LOG))


def _latest_entries(log_path):
    latest = {}
    if log_path.exists():
        for line in log_path.read_text(encoding='utf-8').splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue  # A crash can cut the final line short.
            latest[entry['part']] = entry
    return latest


def _part_index(name):
    # Only names this writer creates: never a path that could leave the take folder.
    match = re.fullmatch(r'audio_(\d{4})\.wav', name)
    if not match:
        raise ValueError(f'Invalid audio part in manifest: {name}')
    return int(match.group(1))


def _size(path):
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return None


def repair_mp3_chunks(session_dir, *, encode=export_mp3):
    """Make every WAV part of a take have a complete, matching MP3 part.

    Parts whose live encoding finished with the WAV's exact sample count are
    kept. Missing, partial, stale (e.g. shortened by Stop) or abandoned parts
    are re-encoded from their WAV. Parts with no WAV left are removed. The
    take's live encoder must have finished (LiveMp3Chunks.join) first.
    Returns one entry per WAV part, in order.
    """
    session_dir = Path(session_dir)
    meta = _manifest(session_dir)
    folder, stem, expansion, log_path = _settings(session_dir, meta)
    folder.mkdir(parents=True, exist_ok=True)
    latest = _latest_entries(log_path)
    plan, rebuild, kept = [], {}, set()
    for segment in meta['segments']:
        index = _part_index(segment['file'])
        kept.add(index)
        wav = session_dir / segment['file']
        final = folder / part_name(stem, index, expansion)
        frames = wav_frames(wav) if wav.exists() else 0
        entry = latest.get(index)
        valid = (entry is not None and entry.get('status') == 'complete' and entry.get('samples') == frames
                 and entry.get('first_file_sample') == segment['first_file_sample']
                 and entry.get('bytes') is not None and _size(final) == entry['bytes'])
        if not valid:
            final.unlink(missing_ok=True)
            if frames == 0:
                (folder / part_name(stem, index, expansion, partial=True)).unlink(missing_ok=True)
                continue
            rebuild[index] = (wav, final)
            entry = None
        plan.append((index, segment, frames, entry))
    parts = []
    with ThreadPoolExecutor(max(1, min(REPAIR_WORKERS, len(rebuild)))) as pool, \
            log_path.open('a', encoding='utf-8') as log:
        jobs = {index: pool.submit(encode, [wav], final, time_expansion=expansion, write_metadata=False)
                for index, (wav, final) in rebuild.items()}
        for index, segment, frames, entry in plan:
            if entry is None:
                jobs[index].result()
                final = rebuild[index][1]
                entry = _entry(index, final.name, segment['file'], segment['first_file_sample'], frames,
                               expansion, 'complete', 'rebuilt_from_wav', final.stat().st_size)
                _append(log, entry)
            (folder / part_name(stem, index, expansion, partial=True)).unlink(missing_ok=True)
            parts.append(entry)
    pattern = re.compile(re.escape(stem) + r'_part(\d{4})_' + str(expansion) + r'x(?:\.partial)?\.mp3')
    for path in folder.iterdir():
        found = pattern.fullmatch(path.name)
        if found and int(found.group(1)) not in kept:
            path.unlink()
    return parts


def verify_mp3_parts(session_dir, parts):
    """Check that complete MP3 parts on disk cover every WAV sample in order; return their folder.

    WAV headers are the truth: after a crash, session.json's sample counts can be seconds old.
    This re-reads them on purpose: it is the independent check before a staging WAV is deleted.
    """
    session_dir = Path(session_dir)
    meta = _manifest(session_dir)
    folder = _settings(session_dir, meta)[0]
    recorded = sum(wav_frames(session_dir / segment['file']) for segment in meta['segments']
                   if (session_dir / segment['file']).exists())
    covered = 0
    for entry in parts:
        if entry.get('status') != 'complete' or entry.get('first_file_sample') != covered:
            raise ValueError(f'MP3 part {entry.get("part")} does not continue the previous part.')
        if not entry.get('bytes') or _size(folder / entry['file']) != entry['bytes']:
            raise ValueError(f'MP3 part {entry["file"]} is missing or incomplete.')
        covered += entry['samples']
    if covered != recorded:
        raise ValueError(f'MP3 parts cover {covered:,} of {recorded:,} recorded samples.')
    return folder


def rebuild_report(folder):
    """Rebuild and verify the MP3 parts of every take under `folder`; WAV files are kept.

    Returns a one-line summary. Raises FileNotFoundError when no take is found.
    """
    results = rebuild_mp3(folder)
    if not results:
        raise FileNotFoundError(f'No audio take (session.json) found under {folder}.')
    total = rebuilt = 0
    for session, parts in results:
        verify_mp3_parts(session, parts)
        total += len(parts)
        rebuilt += rebuilt_count(parts)
    return (f"{total} MP3 part{'' if total == 1 else 's'} complete for {len(results)} "
            f"take{'' if len(results) == 1 else 's'} in {folder} ({rebuilt} rebuilt from WAV; WAV files kept).")


def rebuild_mp3(folder):
    """Repair MP3 parts for every take under `folder`: a take, a run folder or a crashed staging folder."""
    folder = Path(folder)
    if (folder / 'session.json').is_file():
        sessions = [folder]
    else:
        sessions = sorted(path.parent for path in folder.rglob('session.json'))
    return [(session, repair_mp3_chunks(session)) for session in sessions]
