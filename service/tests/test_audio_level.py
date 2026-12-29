"""Tests for the live microphone level reader used by the waveform."""

import math
import shutil
import struct
import subprocess
import time

import pytest

from gnome_speech2text_service import audio_level as al

RATE = 16000
SLICE = int(RATE * al.LEVEL_SLICE_SECONDS)  # samples per level


def pcm(samples):
    return struct.pack("<%dh" % len(samples), *samples)


def sine(amplitude, count, freq=440):
    return [int(amplitude * 32767 * math.sin(2 * math.pi * freq * i / RATE)) for i in range(count)]


def expected_level(amplitude):
    """dB-mapped level of a sine with this peak amplitude."""
    return al.level_from_rms(amplitude * 32767 / math.sqrt(2) / al.FULL_SCALE)


def wav_header(extra=b""):
    fmt = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, 1, RATE, RATE * 2, 2, 16)
    return b"RIFF" + struct.pack("<I", 0) + b"WAVE" + fmt + extra + b"data" + struct.pack("<I", 0)


# A LIST chunk like ffmpeg writes, with an odd payload size and its pad byte.
LIST_PAYLOAD = b"INFOISFT" + struct.pack("<I", 15) + b"Lavf61.7.100\x00\x00" + b"\x00"
LISTED_HEADER = wav_header(b"LIST" + struct.pack("<I", len(LIST_PAYLOAD)) + LIST_PAYLOAD + b"\x00")


@pytest.mark.parametrize(
    "rms, level",
    [(0.0, 0.0), (0.001, 0.0), (1.0, 1.0), (10 ** (-30 / 20), 0.5)],
)
def test_level_scale(rms, level):
    assert al.level_from_rms(rms) == pytest.approx(level, abs=1e-9)


def test_data_offset():
    assert al.find_data_offset(wav_header()) == 44
    assert al.find_data_offset(LISTED_HEADER) == len(LISTED_HEADER)
    assert al.find_data_offset(wav_header()[:30]) is None
    assert al.find_data_offset(b"") is None


def test_growing_file(tmp_path):
    path = tmp_path / "grow.wav"
    path.write_bytes(LISTED_HEADER[:20])
    reader = al.LiveLevelReader(str(path), RATE)
    assert reader.read_new_levels() == []  # header not finished

    with open(path, "ab") as f:
        f.write(LISTED_HEADER[20:])
    assert reader.read_new_levels() == []  # no audio yet

    loud = pcm(sine(0.5, SLICE * 3))
    split = SLICE * 2 * 2 + 7  # two whole slices plus a few stray bytes
    with open(path, "ab") as f:
        f.write(loud[:split])
    levels = reader.read_new_levels()
    assert len(levels) == 2
    assert levels == pytest.approx([expected_level(0.5)] * 2, abs=0.01)
    assert reader.read_new_levels() == []  # nothing new, nothing repeated

    with open(path, "ab") as f:
        f.write(loud[split:] + pcm([0] * SLICE))
    levels = reader.read_new_levels()
    assert levels[0] == pytest.approx(expected_level(0.5), abs=0.01)
    assert levels[1:] == [0.0]

    with open(path, "ab") as f:
        f.write(pcm(sine(0.1, SLICE * 25)))
    assert len(reader.read_new_levels()) == al.MAX_LEVELS_PER_READ


def test_missing_file(tmp_path):
    assert al.LiveLevelReader(str(tmp_path / "nope.wav"), RATE).read_new_levels() == []


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_real_ffmpeg_in_real_time(tmp_path):
    """Same output flags as the service: 1 s of silence, then a tone."""
    out = tmp_path / "ffmpeg.wav"
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-nostats", "-loglevel", "error", "-re",
        "-f", "lavfi", "-i", "aevalsrc=if(lt(t\\,1)\\,0\\,0.5*sin(2*PI*440*t)):s=48000:d=2",
        "-flush_packets", "1", "-bufsize", "32k", "-avioflags", "direct", "-fflags", "+flush_packets",
        "-ar", str(RATE), "-ac", "1", "-f", "wav", str(out),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE)
    reader = al.LiveLevelReader(str(out), RATE)
    levels, while_writing = [], 0
    while proc.poll() is None:
        new = reader.read_new_levels()
        while_writing += len(new)
        levels += new
        time.sleep(al.LEVEL_SLICE_SECONDS)
    levels += reader.read_new_levels()
    assert proc.returncode == 0, proc.stderr.read().decode()

    # A slow machine may skip some backlog (MAX_LEVELS_PER_READ), so check the
    # shape rather than exact counts: silence first, then the tone's level.
    assert while_writing > 0  # levels arrive during the recording, not at the end
    assert len(levels) >= 20
    assert levels[:5] == [0.0] * 5
    assert levels[-5:] == pytest.approx([expected_level(0.5)] * 5, abs=0.02)
