"""Tests for service logic that runs without a bus, a microphone or Whisper."""

import pathlib
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest

import dbus_fast
from dbus_fast.service import ServiceInterface
from gnome_speech2text_service import service as svc_module
from gnome_speech2text_service.service import (
    INTERFACE_NAME,
    Speech2TextService,
    _get_cpu_thread_count,
)

SERVICE_XML = (
    pathlib.Path(__file__).resolve().parents[1]
    / "data"
    / "org.gnome.Shell.Extensions.Speech2Text.xml"
)


def bare_service():
    """A service object without running __init__, which opens syslog."""
    service = Speech2TextService.__new__(Speech2TextService)
    ServiceInterface.__init__(service, INTERFACE_NAME)
    service._loop = None
    service.active_recordings = {}
    service.emitted = []
    return service


@pytest.mark.parametrize(
    "configured, available, expected",
    [
        (None, 16, 4),  # default
        ("12", 16, 12),
        ("64", 8, 8),  # clamped to the CPUs present
        ("0", 8, 1),  # never below one
        ("junk", 8, 4),  # invalid falls back to the default
    ],
)
def test_get_cpu_thread_count(monkeypatch, configured, available, expected):
    if configured is None:
        monkeypatch.delenv(svc_module.CPU_THREADS_ENV, raising=False)
    else:
        monkeypatch.setenv(svc_module.CPU_THREADS_ENV, configured)
    monkeypatch.setattr(svc_module.os, "cpu_count", lambda: available)
    assert _get_cpu_thread_count() == expected


@pytest.mark.parametrize(
    "model, device, expected",
    [("small", "GPU", ("small", "gpu")), ("", "", ("base", "cpu")), ("tiny", "tpu", ("tiny", "cpu"))],
)
def test_validate_whisper_config_accepts_known_values(model, device, expected):
    assert bare_service()._validate_whisper_config(model, device) == expected


def test_validate_whisper_config_rejects_unknown_model():
    with pytest.raises(ValueError):
        bare_service()._validate_whisper_config("huge", "cpu")


@pytest.mark.parametrize(
    "info, expected",
    [(None, False), ({}, False), ({"status": "recording"}, False), ({"status": "cancelled"}, True)],
)
def test_is_cancelled(info, expected):
    assert Speech2TextService._is_cancelled(info) is expected


def _stubborn_child():
    """A child that ignores ffmpeg's 'q' on stdin, like a wedged ffmpeg."""
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.PIPE,
        text=True,
    )


def test_terminate_ffmpeg_kills_and_reaps():
    child = _stubborn_child()
    Speech2TextService._terminate_ffmpeg(child, graceful=False)
    assert child.poll() is not None  # exited and reaped, so no zombie is left


def test_terminate_ffmpeg_escalates_when_quit_is_ignored(monkeypatch):
    monkeypatch.setattr(svc_module, "FFMPEG_GRACEFUL_QUIT_TIMEOUT", 0.2)
    child = _stubborn_child()
    Speech2TextService._terminate_ffmpeg(child, graceful=True)
    assert child.poll() is not None


class _FakeThread:
    started = []

    def __init__(self, target=None, args=()):
        self.args = args

    def start(self):
        _FakeThread.started.append(self.args)


@pytest.fixture
def recorder(monkeypatch):
    """A service whose StartRecording skips dependency checks and real capture."""
    service = bare_service()
    monkeypatch.setattr(service, "_check_dependencies", lambda: (True, []))
    monkeypatch.setattr(svc_module.threading, "Thread", _FakeThread)
    _FakeThread.started = []
    monkeypatch.setattr(
        service, "RecordingError", lambda rid, msg: service.emitted.append(("error", rid, msg))
    )
    return service


def test_start_recording_refuses_a_second_capture(recorder):
    recorder.active_recordings["busy"] = {"status": "recording"}
    recorder.StartRecording(10, False, False)
    assert _FakeThread.started == []
    assert recorder.emitted and "already in progress" in recorder.emitted[0][2]


def test_start_recording_allowed_while_previous_transcribes(recorder):
    # Called directly, dbus-fast's @method wrapper discards the return value,
    # so check the effects rather than the returned id.
    recorder.active_recordings["old"] = {"status": "transcribing"}
    recorder.StartRecording(10, False, False)
    assert recorder.emitted == []
    new = [rid for rid in recorder.active_recordings if rid != "old"]
    assert len(new) == 1
    assert recorder.active_recordings[new[0]]["status"] == "starting"
    assert len(_FakeThread.started) == 1


@pytest.mark.skipif(
    getattr(dbus_fast, "IS_TEST_STUB", False), reason="needs the real dbus-fast (CI installs it)"
)
def test_interface_matches_introspection_xml():
    """The decorators must produce exactly the interface the extension expects."""

    def shape(root):
        out = set()
        for iface in root.iter("interface"):
            if iface.get("name") != INTERFACE_NAME:
                continue
            for member in iface:
                if member.tag not in ("method", "signal"):
                    continue
                args = tuple(
                    (a.get("direction") or ("out" if member.tag == "signal" else "in"), a.get("type"))
                    for a in member.iter("arg")
                )
                out.add((member.tag, member.get("name"), args))
        return out

    live = bare_service().introspect().to_xml()  # an <interface> Element
    assert shape(live) == shape(ET.parse(SERVICE_XML).getroot())
