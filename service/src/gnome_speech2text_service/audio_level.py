"""Live microphone level for the recording waveform.

ffmpeg writes the recording to a WAV file as it captures. While it runs, the
service reads each new slice of samples from that file and turns it into a
0..1 level the extension can draw as-is. Stdlib only.
"""

import math
import os
import sys
from array import array
from typing import List, Optional

# The service records 16-bit mono PCM (see the ffmpeg command in service.py).
SAMPLE_WIDTH_BYTES = 2
FULL_SCALE = 32768.0

# One level per slice of audio, so the waveform scrolls in real time and
# stops if audio stops arriving.
LEVEL_SLICE_SECONDS = 0.05

# Levels use a dB scale so ordinary speech fills the waveform: this floor and
# below reads as 0, full scale reads as 1. Matches the service's silence check
# (RMS 0.001 is -60 dBFS).
SILENCE_FLOOR_DB = -60.0

# If the reader falls behind, send only the newest levels rather than a burst.
MAX_LEVELS_PER_READ = 10

# WAV layout: "RIFF" <size> "WAVE", then chunks of <id:4><size:4><payload>.
RIFF_HEADER_BYTES = 12
CHUNK_HEADER_BYTES = 8
HEADER_SCAN_BYTES = 4096


def sum_of_squares(samples: array) -> float:
    return sum(float(s) * float(s) for s in samples)


def rms_normalized(samples: array) -> float:
    """RMS of 16-bit samples, normalized to 0..1."""
    if not samples:
        return 0.0
    return math.sqrt(sum_of_squares(samples) / len(samples)) / FULL_SCALE


def level_from_rms(rms: float) -> float:
    """Map a normalized RMS onto 0..1 using a dB scale."""
    if rms <= 0.0:
        return 0.0
    db = 20.0 * math.log10(rms)
    return min(1.0, max(0.0, 1.0 - db / SILENCE_FLOOR_DB))


def find_data_offset(header: bytes) -> Optional[int]:
    """Byte offset of the PCM samples, or None if the header is not written yet."""
    if len(header) < RIFF_HEADER_BYTES or header[0:4] != b"RIFF" or header[8:12] != b"WAVE":
        return None
    pos = RIFF_HEADER_BYTES
    while pos + CHUNK_HEADER_BYTES <= len(header):
        chunk_id = header[pos : pos + 4]
        if chunk_id == b"data":
            return pos + CHUNK_HEADER_BYTES
        size = int.from_bytes(header[pos + 4 : pos + 8], "little")
        pos += CHUNK_HEADER_BYTES + size + (size & 1)  # chunks are padded to even sizes
    return None


class LiveLevelReader:
    """Levels for audio appended to a WAV file that ffmpeg is still writing."""

    def __init__(self, path: str, sample_rate: int):
        self._path = path
        self._slice_bytes = int(sample_rate * LEVEL_SLICE_SECONDS) * SAMPLE_WIDTH_BYTES
        self._next_pos: Optional[int] = None  # first byte not yet turned into a level

    def read_new_levels(self) -> List[float]:
        """One level per complete slice written since the last call."""
        try:
            with open(self._path, "rb") as f:
                if self._next_pos is None:
                    self._next_pos = find_data_offset(f.read(HEADER_SCAN_BYTES))
                    if self._next_pos is None:
                        return []
                end = os.fstat(f.fileno()).st_size
                slices = (end - self._next_pos) // self._slice_bytes
                if slices <= 0:
                    return []
                skipped = max(0, slices - MAX_LEVELS_PER_READ)
                self._next_pos += skipped * self._slice_bytes
                slices -= skipped
                f.seek(self._next_pos)
                data = f.read(slices * self._slice_bytes)
        except OSError:
            return []

        slices = len(data) // self._slice_bytes
        self._next_pos += slices * self._slice_bytes
        levels = []
        for i in range(slices):
            samples = array("h")
            samples.frombytes(data[i * self._slice_bytes : (i + 1) * self._slice_bytes])
            if sys.byteorder == "big":  # WAV samples are little-endian
                samples.byteswap()
            levels.append(level_from_rms(rms_normalized(samples)))
        return levels
