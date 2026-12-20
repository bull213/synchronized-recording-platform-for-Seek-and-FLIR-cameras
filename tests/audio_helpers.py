"""Helpers shared by the audio tests: synthetic engine input, waiting, and MP3 frame checks."""
import time

from ultramic_studio.core import AudioBlock

RATE = 200_000
BITRATES = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)


def feed(engine, data, first, end):
    """Feed samples [first, end) of an int16 array as one block with consistent driver timestamps."""
    adc = 1 + first / RATE
    assert engine.feed(AudioBlock(data[first:end].tobytes(), first, adc, adc + .02,
                                  round((adc + .02) * 1e9)))


def wait_for(check, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(.01)
    assert check(), 'Condition did not complete.'


def mp3_seconds(path, *, allow_cut_end=False):
    """Duration of an MPEG-1 layer III file from its frame headers; every frame must be in sync."""
    data = path.read_bytes()
    offset = frames = 0
    rate = 44_100
    while offset + 4 <= len(data):
        header = int.from_bytes(data[offset:offset + 4], 'big')
        assert header >> 21 == 0x7ff, f'{path.name}: lost frame sync at byte {offset}'
        assert (header >> 19) & 3 == 3 and (header >> 17) & 3 == 1, f'{path.name}: not MPEG-1 layer III'
        rate = (44_100, 48_000, 32_000)[(header >> 10) & 3]
        size = 144 * BITRATES[(header >> 12) & 15] * 1000 // rate + ((header >> 9) & 1)
        if offset + size > len(data):
            assert allow_cut_end, f'{path.name}: truncated final frame'
            break
        offset += size
        frames += 1
    if not allow_cut_end:
        assert offset == len(data)
    return frames * 1152 / rate
