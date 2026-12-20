"""Finalize a take's MP3 parts without owning recording state or threads."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

from ultramic_studio.mp3_chunks import rebuilt_count, repair_mp3_chunks, verify_mp3_parts

# The live encoder may still hold up to 30 s of audio when Stop arrives.
ENCODER_WAIT_SECONDS = 120


def complete_mp3_parts(take, run_dir, *, encoder=None, repair=repair_mp3_chunks):
    """Rebuild any missing or stale MP3 part from its WAV, verify all parts, and report them in the take.

    `encoder` is the take's live LiveMp3Chunks: repair starts only once it has finished.
    """
    if encoder is not None and not encoder.join(ENCODER_WAIT_SECONDS):
        raise RuntimeError('The live MP3 encoder is still writing these parts.')
    session = run_dir / take['audio_path']
    parts = repair(session)
    folder = verify_mp3_parts(session, parts)
    mp3_dir = Path(os.path.relpath(folder, run_dir)).as_posix()
    take.update(mp3_dir=mp3_dir, mp3_parts=len(parts), mp3_parts_rebuilt=rebuilt_count(parts),
                mp3_first_part=(Path(mp3_dir) / parts[0]['file']).as_posix() if parts else None)
    return folder


def finish_mp3(take, run_dir, audio_staging, *, encoder=None, repair=repair_mp3_chunks):
    """Complete a microphone-only take's MP3 parts and remove its private WAV staging folder.

    The WAV is deleted only after every part is verified against it; any failure
    keeps it for "Rebuild MP3 parts from WAV". Return whether a session was finalized.
    """
    if 'audio_path' not in take:
        return False
    try:
        complete_mp3_parts(take, run_dir, encoder=encoder, repair=repair)
    except Exception as exc:
        raise RuntimeError('MP3 parts could not be completed; recoverable WAV retained at '
                           f'{run_dir / take["audio_path"]}: {exc}') from exc
    staging = audio_staging.resolve()
    if staging.parent != run_dir.resolve() or not staging.name.startswith('.audio_'):
        raise RuntimeError('Unexpected temporary audio directory; retained for recovery.')
    shutil.rmtree(staging)
    return True
