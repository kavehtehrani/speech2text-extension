#!/usr/bin/env python3

import asyncio
import math
import os
import signal
import subprocess
import sys
import syslog
import tempfile
import threading
import time
import uuid
import wave
from array import array
from datetime import datetime
from typing import TYPE_CHECKING, Optional

# whisper is imported lazily inside _load_whisper_model: importing it here
# pulls in torch, which adds seconds to service startup and made the whisper
# entry in the dependency check unreachable (the process died first).
from dbus_fast.aio import MessageBus
from dbus_fast.service import ServiceInterface, method, signal as dbus_signal

from .audio_level import FULL_SCALE, LiveLevelReader, sum_of_squares

BUS_NAME = "org.gnome.Shell.Extensions.Speech2Text"
OBJECT_PATH = "/org/gnome/Shell/Extensions/Speech2Text"
INTERFACE_NAME = "org.gnome.Shell.Extensions.Speech2Text"
RECORDING_SAMPLE_RATE_HZ = 16000
# How often the recording loop checks for a stop request and new audio levels.
RECORDING_POLL_SECONDS = 0.05

# ffmpeg process lifecycle (seconds).
FFMPEG_GRACEFUL_QUIT_TIMEOUT = 2.0
FFMPEG_SIGINT_TIMEOUT = 2.0
FFMPEG_TERM_TIMEOUT = 1.0
# Extra time past the requested duration before the recording loop gives up on
# ffmpeg exiting by itself. Without a deadline a wedged ffmpeg keeps the
# microphone open and the recording never resolves.
FFMPEG_DEADLINE_GRACE = 10.0
# How long to wait after spawning ffmpeg before checking it did not exit at once.
FFMPEG_STARTUP_CHECK_SECONDS = 0.1
# Bounds for the duration the extension asks for (seconds).
MIN_RECORDING_DURATION = 1
MAX_RECORDING_DURATION = 300
# Pause after ffmpeg exits so its final writes reach the file before it is checked.
FFMPEG_FLUSH_SETTLE_SECONDS = 0.3
# The finished WAV must exceed this size (a bare header is 44 bytes) to count as audio.
MIN_AUDIO_FILE_BYTES = 100
AUDIO_VALIDATION_ATTEMPTS = 5
AUDIO_VALIDATION_RETRY_SECONDS = 0.2
# Normalized RMS below this is treated as a silent (or muted) microphone.
SILENCE_RMS_THRESHOLD = 0.001
# Shortest recording that is worth transcribing. A stop arriving sooner is
# honoured only after this much audio has been captured.
MIN_RECORDING_TIME = 2.0

CPU_THREADS_ENV = "SPEECH2TEXT_CPU_THREADS"
DEFAULT_CPU_THREADS = 4


def _get_cpu_thread_count() -> int:
    """Return the configured CPU thread count, bounded by available CPUs."""
    cpu_count = os.cpu_count() or 1
    try:
        requested = int(os.environ.get(CPU_THREADS_ENV, str(DEFAULT_CPU_THREADS)))
    except ValueError:
        requested = DEFAULT_CPU_THREADS
    return max(1, min(requested, cpu_count))


if TYPE_CHECKING:
    # dbus-fast uses D-Bus type signature strings in annotations like: param: 's' -> 'b'
    # Static type checkers may flag these as undefined forward references; define them for typing only.
    class i: ...
    class b: ...
    class s: ...
    class ss: ...
    class sb: ...
    class bas: ...
    class d: ...
    class sd: ...


class Speech2TextService(ServiceInterface):
    """D-Bus service for speech-to-text functionality (dbus-fast/asyncio)."""

    def __init__(self, loop: asyncio.AbstractEventLoop):
        super().__init__(INTERFACE_NAME)
        self._loop = loop

        # Service state
        self.active_recordings = {}  # recording_id -> recording_info
        self.whisper_model = None
        self.whisper_model_name = "base"
        self.whisper_device = "cpu"  # "cpu" or "gpu" (maps to whisper device "cpu"/"cuda")
        self.dependencies_checked = False
        self.missing_deps = []

        # Serializes Whisper model loading and transcription. Two worker threads
        # loading concurrently would each pull a multi-GB model into memory, and
        # openai-whisper attaches per-decode hooks to the model instance, so
        # transcribing from two threads at once corrupts both results.
        self._model_lock = threading.RLock()
        # (model_name, device) actually loaded, so a config change during an
        # in-flight load cannot leave a stale model in place.
        self._loaded_model_key = None

        # Initialize syslog for proper journalctl logging
        syslog.openlog("speech2text-extension-service", syslog.LOG_PID, syslog.LOG_USER)
        syslog.syslog(syslog.LOG_INFO, "Speech2Text D-Bus service started")
        print("Speech2Text D-Bus service started")

    def _validate_whisper_config(self, model: str, device: str) -> tuple[str, str]:
        allowed_models = {
            "tiny",
            "tiny.en",
            "base",
            "base.en",
            "small",
            "small.en",
            "medium",
            "medium.en",
            "large",
            "large-v2",
            "large-v3",
        }
        allowed_devices = {"cpu", "gpu"}

        model = (model or "").strip()
        device = (device or "").strip().lower()

        if not model:
            model = "base"
        if device not in allowed_devices:
            device = "cpu"

        if model not in allowed_models:
            raise ValueError(
                f"Unsupported Whisper model: {model}. Allowed: {', '.join(sorted(allowed_models))}"
            )

        return model, device

    def _emit_threadsafe(self, fn, *args):
        """Emit a D-Bus signal safely from worker threads."""
        try:
            if self._loop and self._loop.is_running():
                self._loop.call_soon_threadsafe(fn, *args)
                return
        except Exception:
            # If anything about the loop is unexpected, fall back to direct call.
            pass
        fn(*args)

    def _apply_cpu_threads(self):
        """Tell torch how many CPU threads it may use (avoids oversubscribing VMs)."""
        try:
            import torch  # type: ignore

            threads = _get_cpu_thread_count()
            torch.set_num_threads(threads)
            try:
                torch.set_num_interop_threads(1)
            except RuntimeError:
                # Only settable once per process, before any parallel work runs.
                pass
            syslog.syslog(syslog.LOG_INFO, f"Configured PyTorch CPU threads: {threads}")
            return threads
        except Exception:
            # torch may not be importable yet; that is not fatal here.
            return None

    def _load_whisper_model(self):
        """Lazy load Whisper model using configured model/device."""
        with self._model_lock:
            wanted = (self.whisper_model_name, self.whisper_device)
            if self.whisper_model is not None and self._loaded_model_key == wanted:
                return self.whisper_model

            # Either nothing is loaded, or the configuration changed while a load
            # was in flight. Drop whatever is there rather than trusting it.
            self.whisper_model = None
            self._loaded_model_key = None

            try:
                # Avoid oversubscribing CPU threads (especially important in VMs)
                self._apply_cpu_threads()

                print("Loading Whisper model...")
                whisper_device = "cpu" if self.whisper_device == "cpu" else "cuda"

                if self.whisper_device == "gpu":
                    try:
                        import torch  # type: ignore

                        if not torch.cuda.is_available():
                            raise RuntimeError("torch.cuda.is_available() is False")
                    except Exception as e:
                        raise RuntimeError(
                            "GPU mode selected but CUDA is not available. "
                            "Reinstall the service with GPU support and ensure NVIDIA drivers/CUDA are installed, "
                            "or switch the extension setting back to CPU."
                        ) from e

                syslog.syslog(
                    syslog.LOG_INFO,
                    f"Loading Whisper model: {self.whisper_model_name} ({self.whisper_device})",
                )
                import whisper  # noqa: PLC0415 (imported lazily: pulls in torch)

                self.whisper_model = whisper.load_model(
                    self.whisper_model_name, device=whisper_device
                )
                self._loaded_model_key = wanted
                print(
                    f"Whisper model loaded successfully: {self.whisper_model_name} ({self.whisper_device})"
                )
                syslog.syslog(syslog.LOG_INFO, "Whisper model loaded successfully")
            except Exception as e:
                print(f"Failed to load Whisper model: {e}")
                raise e
            return self.whisper_model

    def _wav_rms_normalized(self, wav_path: str) -> Optional[float]:
        """
        Compute RMS of a PCM WAV file (normalized 0..1).
        Uses only the stdlib to avoid extra dependencies.
        """
        try:
            with wave.open(wav_path, "rb") as wf:
                nchannels = wf.getnchannels()
                sampwidth = wf.getsampwidth()
                nframes = wf.getnframes()

                # We expect 16kHz mono 16-bit, but handle minor variations.
                if sampwidth != 2 or nframes <= 0:
                    return 0.0

                total_samples = 0
                sumsq = 0.0

                # Read in chunks
                chunk_frames = 4096
                while True:
                    frames = wf.readframes(chunk_frames)
                    if not frames:
                        break

                    samples = array("h")
                    samples.frombytes(frames)

                    # If stereo, downmix by simple averaging pairs
                    if nchannels == 2:
                        # Ensure even length
                        if len(samples) % 2 == 1:
                            samples = samples[:-1]
                        mono = array("h")
                        for i in range(0, len(samples), 2):
                            mono.append(int((samples[i] + samples[i + 1]) / 2))
                        samples = mono
                    elif nchannels != 1:
                        # Unknown channel layout; treat as failure
                        return 0.0

                    sumsq += sum_of_squares(samples)
                    total_samples += len(samples)

                if total_samples == 0:
                    return 0.0

                rms = math.sqrt(sumsq / total_samples)
                return float(rms) / FULL_SCALE
        except Exception as e:
            # None means "could not analyze", which is not the same thing as
            # silence. Reporting a decode failure as an empty microphone sent
            # users looking at their audio setup instead of the real problem.
            syslog.syslog(syslog.LOG_WARNING, f"Could not analyze audio level for {wav_path}: {e}")
            return None

    def _check_dependencies(self):
        """Check if all required dependencies are available."""
        # Only a successful check is cached. Caching a failure meant that
        # installing the missing tool still reported it missing until the service
        # was restarted, which is exactly when a user retries.
        if self.dependencies_checked and not self.missing_deps:
            return True, []

        missing = []

        # Check for ffmpeg
        try:
            subprocess.run(["ffmpeg", "-version"], capture_output=True, check=True)
        except (FileNotFoundError, subprocess.CalledProcessError):
            missing.append("ffmpeg")

        # Check for clipboard tools (session-type specific)
        clipboard_available = False
        session_type = os.environ.get("XDG_SESSION_TYPE", "")

        # Check for xdotool (for X11 typing only)
        if session_type != "wayland":
            try:
                subprocess.run(["xdotool", "--version"], capture_output=True, check=True)
            except (FileNotFoundError, subprocess.CalledProcessError):
                missing.append("xdotool")

        if session_type == "wayland":
            # On Wayland, only wl-copy works
            try:
                subprocess.run(["which", "wl-copy"], capture_output=True, check=True)
                clipboard_available = True
            except (FileNotFoundError, subprocess.CalledProcessError):
                pass
        else:
            # On X11 or unknown, check for xclip/xsel
            for tool in ["xclip", "xsel"]:
                try:
                    subprocess.run(["which", tool], capture_output=True, check=True)
                    clipboard_available = True
                    break
                except (FileNotFoundError, subprocess.CalledProcessError):
                    continue

        if not clipboard_available:
            if session_type == "wayland":
                missing.append("wl-clipboard (required for Wayland)")
            else:
                missing.append("clipboard-tools (xclip or xsel for X11)")

        # Check for Whisper
        try:
            import whisper  # noqa: F401
        except ImportError:
            missing.append("whisper")

        # GPU-specific checks (only when requested)
        if self.whisper_device == "gpu":
            try:
                import torch  # type: ignore

                if not torch.cuda.is_available():
                    missing.append("cuda (torch.cuda.is_available() is False)")
            except Exception:
                missing.append("torch (with CUDA)")

        self.missing_deps = missing
        self.dependencies_checked = True
        return len(missing) == 0, missing

    def _detect_display_server(self):
        """Detect if we're running on X11 or Wayland."""
        try:
            session_type = os.environ.get("XDG_SESSION_TYPE", "").lower()
            if session_type:
                return session_type

            if os.environ.get("WAYLAND_DISPLAY"):
                return "wayland"

            if os.environ.get("DISPLAY"):
                return "x11"

            return "x11"  # fallback
        except Exception:
            return "x11"

    def _copy_to_clipboard(self, text):
        """Copy text to clipboard with X11/Wayland support."""
        if not text:
            return False

        display_server = self._detect_display_server()

        try:
            if display_server == "wayland":
                try:
                    subprocess.run(["wl-copy"], input=text, text=True, check=True)
                    return True
                except (FileNotFoundError, subprocess.CalledProcessError):
                    # Fallback to xclip (XWayland)
                    try:
                        subprocess.run(
                            ["xclip", "-selection", "clipboard"],
                            input=text,
                            text=True,
                            check=True,
                        )
                        return True
                    except (FileNotFoundError, subprocess.CalledProcessError):
                        return False
            else:
                # X11
                try:
                    subprocess.run(
                        ["xclip", "-selection", "clipboard"],
                        input=text,
                        text=True,
                        check=True,
                    )
                    return True
                except (FileNotFoundError, subprocess.CalledProcessError):
                    try:
                        subprocess.run(
                            ["xsel", "--clipboard", "--input"],
                            input=text,
                            text=True,
                            check=True,
                        )
                        return True
                    except (FileNotFoundError, subprocess.CalledProcessError):
                        return False
        except Exception as e:
            print(f"Error copying to clipboard: {e}")
            return False

    def _type_text(self, text):
        """Type text using appropriate method for display server."""
        if not text:
            return False

        try:
            # Use xdotool for typing (works on both X11 and XWayland).
            # "--" terminates option parsing: Whisper often produces dialogue
            # style text beginning with a dash, which xdotool would otherwise
            # read as its own options and refuse to type.
            subprocess.run(["xdotool", "type", "--delay", "10", "--", text], check=True)
            return True
        except Exception as e:
            print(f"Error typing text: {e}")
            return False

    @staticmethod
    def _is_cancelled(recording_info):
        """True once CancelRecording has claimed this recording.

        The worker thread holds its own reference to recording_info, so it can
        still read the cancelled status after CancelRecording has removed the
        entry from active_recordings.
        """
        if not recording_info:
            return False
        return recording_info.get("status") == "cancelled"

    @staticmethod
    def _read_stderr(stderr_file):
        """Read whatever ffmpeg wrote to its stderr temp file."""
        if not stderr_file:
            return ""
        try:
            stderr_file.seek(0)
            return stderr_file.read()
        except (ValueError, OSError):
            return ""

    @staticmethod
    def _terminate_ffmpeg(process, graceful=True):
        """Stop an ffmpeg process, escalating until it is gone, and reap it.

        This is the single escalation ladder for the whole service. Every exit
        path must reap the child, otherwise killing it leaves a zombie behind.
        """
        if not process or process.poll() is not None:
            return
        try:
            if graceful:
                try:
                    if process.stdin and not process.stdin.closed:
                        process.stdin.write("q\n")
                        process.stdin.flush()
                        process.stdin.close()
                        process.wait(timeout=FFMPEG_GRACEFUL_QUIT_TIMEOUT)
                        return
                except (subprocess.TimeoutExpired, BrokenPipeError, OSError, ValueError):
                    pass

            process.send_signal(signal.SIGINT)
            try:
                process.wait(timeout=FFMPEG_SIGINT_TIMEOUT)
                return
            except subprocess.TimeoutExpired:
                pass

            process.terminate()
            try:
                process.wait(timeout=FFMPEG_TERM_TIMEOUT)
                return
            except subprocess.TimeoutExpired:
                pass

            process.kill()
            try:
                process.wait(timeout=FFMPEG_TERM_TIMEOUT)
            except subprocess.TimeoutExpired:
                syslog.syslog(
                    syslog.LOG_ERR,
                    f"FFmpeg pid {process.pid} survived SIGKILL and could not be reaped",
                )
        except Exception as e:
            syslog.syslog(syslog.LOG_ERR, f"Error terminating FFmpeg: {e}")

    def _cleanup_recording(self, recording_id):
        """Clean up recording resources and remove from active recordings."""
        try:
            recording_info = self.active_recordings.get(recording_id)
            if recording_info:
                # Stop any running process
                process = recording_info.get("process")
                if process and process.poll() is None:
                    print(f"Cleaning up running process for recording {recording_id}")
                    self._terminate_ffmpeg(process, graceful=False)

                stderr_file = recording_info.get("stderr_file")
                if stderr_file:
                    try:
                        stderr_file.close()
                    except Exception:
                        pass

                # Clean up audio file if it exists
                audio_file = recording_info.get("audio_file")
                if audio_file and os.path.exists(audio_file):
                    try:
                        os.unlink(audio_file)
                        print(f"Cleaned up audio file: {audio_file}")
                    except Exception as e:
                        print(f"Error cleaning up audio file: {e}")

                # Remove from active recordings
                del self.active_recordings[recording_id]
                print(f"Removed recording {recording_id} from active recordings")
        except Exception as e:
            print(f"Error in cleanup_recording: {e}")

    def _record_audio(self, recording_id, max_duration=60):
        """Record audio in a separate thread."""
        recording_info = self.active_recordings.get(recording_id)
        if not recording_info:
            return

        # Create temporary file for audio
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp_file:
            audio_file = tmp_file.name

        recording_info["audio_file"] = audio_file
        recording_info["status"] = "recording"

        try:
            # Emit recording started signal
            self._emit_threadsafe(self.RecordingStarted, recording_id)

            # Use ffmpeg to record audio - unified approach for both X11 and Wayland
            display_server = self._detect_display_server()

            cmd = [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-nostats",
                "-loglevel",
                "error",
                "-f",
                "pulse",
                "-i",
                "default",
                "-flush_packets",
                "1",
                "-bufsize",
                "32k",
                "-avioflags",
                "direct",
                "-fflags",
                "+flush_packets",
                "-t",
                str(max_duration),
                "-ar",
                str(RECORDING_SAMPLE_RATE_HZ),
                "-ac",
                "1",
                "-f",
                "wav",
                audio_file,
            ]

            # stderr goes to a temp file, not a pipe. Nothing drains a pipe
            # while ffmpeg runs, so a chatty ffmpeg (a device disappearing
            # mid-recording, for instance) fills the ~64KB buffer, blocks on
            # write and never reaches its -t deadline. stdout is unused: the wav
            # is written to audio_file.
            stderr_file = tempfile.TemporaryFile(mode="w+")
            recording_info["stderr_file"] = stderr_file
            process = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stderr=stderr_file,
                stdout=subprocess.DEVNULL,
                text=True,
            )
            recording_info["process"] = process
            syslog.syslog(syslog.LOG_INFO, f"FFmpeg process started with PID: {process.pid}")
            syslog.syslog(syslog.LOG_INFO, f"FFmpeg command: {' '.join(cmd)}")

            # A cancel can land between creating the entry and spawning ffmpeg.
            if self._is_cancelled(recording_info):
                syslog.syslog(
                    syslog.LOG_INFO,
                    f"Recording {recording_id} cancelled during startup, terminating FFmpeg",
                )
                self._terminate_ffmpeg(process, graceful=False)
                return

            # Check if process started successfully
            time.sleep(FFMPEG_STARTUP_CHECK_SECONDS)
            if process.poll() is not None:
                stderr_output = self._read_stderr(stderr_file) or "No stderr available"
                syslog.syslog(
                    syslog.LOG_ERR,
                    f"FFmpeg process failed immediately with return code: {process.returncode}",
                )
                syslog.syslog(syslog.LOG_ERR, f"FFmpeg stderr: {stderr_output}")
                raise Exception(f"FFmpeg failed to start: {stderr_output}")

            # Wait for process or manual stop
            start_time = time.time()
            min_recording_time = MIN_RECORDING_TIME
            syslog.syslog(
                syslog.LOG_INFO,
                f"Recording on {display_server}, minimum recording time: {min_recording_time}s",
            )

            level_reader = LiveLevelReader(audio_file, RECORDING_SAMPLE_RATE_HZ)

            # ffmpeg should exit by itself at -t max_duration; the deadline only
            # catches the case where it does not.
            deadline = start_time + max_duration + FFMPEG_DEADLINE_GRACE
            timed_out = False

            while process.poll() is None:
                elapsed = time.time() - start_time

                if self._is_cancelled(recording_info):
                    break

                if recording_info.get("stop_requested", False):
                    if elapsed < min_recording_time:
                        syslog.syslog(
                            syslog.LOG_INFO,
                            f"Delaying stop request ({elapsed:.1f}s < {min_recording_time}s)",
                        )
                        time.sleep(RECORDING_POLL_SECONDS)
                        continue
                    break

                if time.time() > deadline:
                    timed_out = True
                    syslog.syslog(
                        syslog.LOG_ERR,
                        f"FFmpeg for recording {recording_id} overran its deadline "
                        f"({elapsed:.1f}s > {max_duration}s), forcing termination",
                    )
                    break

                for level in level_reader.read_new_levels():
                    self._emit_threadsafe(self.AudioLevel, recording_id, level)

                time.sleep(RECORDING_POLL_SECONDS)

            if self._is_cancelled(recording_info):
                syslog.syslog(
                    syslog.LOG_INFO,
                    f"Recording {recording_id} was cancelled, terminating FFmpeg without transcribing",
                )
                self._terminate_ffmpeg(process, graceful=False)
                return

            if timed_out:
                self._terminate_ffmpeg(process, graceful=False)
                self._emit_threadsafe(
                    self.RecordingError,
                    recording_id,
                    "Recording timed out: the audio capture process stopped responding",
                )
                return

            if recording_info.get("stop_requested", False):
                syslog.syslog(
                    syslog.LOG_INFO,
                    f"Stop requested for recording {recording_id}, terminating FFmpeg process",
                )
                self._terminate_ffmpeg(process, graceful=True)

            process.wait()
            syslog.syslog(
                syslog.LOG_INFO,
                f"FFmpeg process finished with return code: {process.returncode}",
            )

            stderr_output = self._read_stderr(stderr_file)
            if stderr_output:
                syslog.syslog(syslog.LOG_INFO, f"FFmpeg stderr output: {stderr_output}")

            time.sleep(FFMPEG_FLUSH_SETTLE_SECONDS)

            # A cancel arriving while ffmpeg was shutting down would otherwise
            # fall through to validation, find the audio file already unlinked by
            # the cleanup, and emit a RecordingError roughly 1.5s later. If a new
            # recording had started by then, the extension attributed that error
            # to it and the new recording was orphaned with the microphone live.
            if self._is_cancelled(recording_info):
                syslog.syslog(
                    syslog.LOG_INFO,
                    f"Recording {recording_id} cancelled after capture, skipping validation",
                )
                return

            # Check if we have valid audio with retry logic for short recordings
            audio_valid = False
            syslog.syslog(syslog.LOG_INFO, f"*** Checking audio file: {audio_file}")
            for attempt in range(AUDIO_VALIDATION_ATTEMPTS):
                if os.path.exists(audio_file):
                    file_size = os.path.getsize(audio_file)
                    syslog.syslog(
                        syslog.LOG_INFO,
                        f"Attempt {attempt + 1}: File exists, size: {file_size} bytes",
                    )
                    if file_size > MIN_AUDIO_FILE_BYTES:
                        audio_valid = True
                        syslog.syslog(
                            syslog.LOG_INFO,
                            f"Audio validation successful on attempt {attempt + 1}",
                        )
                        break
                    syslog.syslog(
                        syslog.LOG_WARNING,
                        f"File too small ({file_size} bytes), retrying...",
                    )
                else:
                    syslog.syslog(
                        syslog.LOG_WARNING,
                        f"Attempt {attempt + 1}: File doesn't exist yet",
                    )
                if attempt < AUDIO_VALIDATION_ATTEMPTS - 1:
                    time.sleep(AUDIO_VALIDATION_RETRY_SECONDS)

            if audio_valid:
                recording_info["status"] = "recorded"
                self._emit_threadsafe(self.RecordingStopped, recording_id, "completed")
                self._transcribe_audio(recording_id)
            else:
                recording_info["status"] = "failed"
                file_size = os.path.getsize(audio_file) if os.path.exists(audio_file) else 0
                error_msg = (
                    f"Audio validation failed: file_size={file_size} bytes, "
                    f"file_exists={os.path.exists(audio_file)}"
                )
                syslog.syslog(syslog.LOG_ERR, f"DEBUG: {error_msg}")
                self._emit_threadsafe(
                    self.RecordingError,
                    recording_id,
                    f"No audio recorded or file too small (size: {file_size} bytes)",
                )

        except Exception as e:
            # A cancelled recording is not a failure worth reporting: the
            # extension has already moved on and a late error would be attributed
            # to whatever recording is current by then.
            if self._is_cancelled(recording_info):
                syslog.syslog(
                    syslog.LOG_INFO,
                    f"Suppressing error for cancelled recording {recording_id}: {e}",
                )
            else:
                recording_info["status"] = "failed"
                self._emit_threadsafe(self.RecordingError, recording_id, str(e))
        finally:
            # The stderr temp file is normally closed by _cleanup_recording, but
            # a cancel removes the active_recordings entry first, so close it here
            # too rather than leaking the descriptor.
            stderr_file = recording_info.get("stderr_file")
            if stderr_file:
                try:
                    stderr_file.close()
                except Exception:
                    pass
            self._cleanup_recording(recording_id)

    def _transcribe_audio(self, recording_id):
        """Transcribe recorded audio."""
        recording_info = self.active_recordings.get(recording_id)
        if not recording_info or recording_info["status"] != "recorded":
            return

        audio_file = recording_info.get("audio_file")
        if not audio_file or not os.path.exists(audio_file):
            self._emit_threadsafe(self.RecordingError, recording_id, "Audio file not found")
            return

        try:
            recording_info["status"] = "transcribing"

            # Detect silent recordings early to avoid confusing empty transcriptions.
            rms = self._wav_rms_normalized(audio_file)
            if rms is None:
                recording_info["status"] = "failed"
                self._emit_threadsafe(
                    self.RecordingError,
                    recording_id,
                    "Could not read the recorded audio file. It may be truncated or in an "
                    "unexpected format; check the service log for details.",
                )
                return

            syslog.syslog(syslog.LOG_INFO, f"Audio RMS (normalized): {rms:.6f}")
            if rms < SILENCE_RMS_THRESHOLD:
                recording_info["status"] = "failed"
                self._emit_threadsafe(
                    self.RecordingError,
                    recording_id,
                    "No speech detected (audio appears silent). "
                    "Check your microphone input and that PulseAudio/PipeWire default source is correct.",
                )
                return

            syslog.syslog(syslog.LOG_INFO, f"Starting transcription for recording {recording_id}")
            started = time.time()

            # Held across transcribe: openai-whisper installs kv-cache hooks on
            # the model instance per decode, so two threads decoding on one model
            # corrupt each other's output.
            with self._model_lock:
                model = self._load_whisper_model()
                # fp16 is only meaningful/beneficial on GPU; keep it off for CPU.
                use_fp16 = self.whisper_device == "gpu"
                result = model.transcribe(audio_file, fp16=use_fp16)
            text = result["text"].strip()

            if not text:
                recording_info["status"] = "failed"
                self._emit_threadsafe(
                    self.RecordingError,
                    recording_id,
                    "Transcription produced empty text. "
                    "This often means the recording contained silence or very low volume input. "
                    "Check microphone/input source and try again.",
                )
                return

            recording_info["text"] = text
            recording_info["status"] = "completed"

            syslog.syslog(
                syslog.LOG_INFO,
                f"Transcription finished for {recording_id} in {time.time() - started:.1f}s (chars={len(text)})",
            )
            self._emit_threadsafe(self.TranscriptionReady, recording_id, text)

            copy_to_clipboard = recording_info.get("copy_to_clipboard", False)
            preview_mode = recording_info.get("preview_mode", False)

            if not preview_mode:
                self._emit_threadsafe(self.TextTyped, text, self._type_text(text))

            if copy_to_clipboard:
                self._copy_to_clipboard(text)

        except Exception as e:
            recording_info["status"] = "failed"
            self._emit_threadsafe(self.RecordingError, recording_id, f"Transcription failed: {str(e)}")
        finally:
            try:
                if audio_file and os.path.exists(audio_file):
                    os.unlink(audio_file)
            except Exception:
                pass

            self._cleanup_recording(recording_id)

    # D-Bus Methods (must preserve signatures expected by the GNOME extension)
    @method()
    def SetWhisperConfig(self, model: "s", device: "s") -> "b":
        """Set Whisper model and device (cpu/gpu)."""
        try:
            validated_model, validated_device = self._validate_whisper_config(model, device)

            # Under the model lock: without it a worker already inside
            # whisper.load_model finishes afterwards and assigns the model it
            # loaded for the OLD configuration, so the service would keep
            # transcribing with the previous model while reporting the new one.
            # _load_whisper_model compares the loaded key against the wanted one,
            # and taking the lock here makes that comparison reliable.
            with self._model_lock:
                changed = (
                    validated_model != self.whisper_model_name
                    or validated_device != self.whisper_device
                )
                self.whisper_model_name = validated_model
                self.whisper_device = validated_device

                if changed:
                    # Force reload on next transcription.
                    self.whisper_model = None
                    self._loaded_model_key = None
                    # Dependencies are device-dependent.
                    self.dependencies_checked = False
                    self.missing_deps = []

            syslog.syslog(
                syslog.LOG_INFO,
                f"Whisper config set: model={self.whisper_model_name}, device={self.whisper_device}",
            )
            return True
        except Exception as e:
            syslog.syslog(syslog.LOG_ERR, f"Failed to set Whisper config: {e}")
            return False

    @method()
    def StartRecording(self, duration: "i", copy_to_clipboard: "b", preview_mode: "b") -> "s":
        """Start a new recording session."""
        try:
            deps_ok, missing = self._check_dependencies()
            if not deps_ok:
                raise Exception(f"Missing dependencies: {', '.join(missing)}")

            # One capture at a time: two would mean two ffmpeg processes on the
            # same microphone, and the extension tracks a single recording id.
            # A previous recording that is still transcribing is fine; the model
            # lock queues the transcriptions.
            busy = [
                r
                for r in self.active_recordings.values()
                if r.get("status") in ("starting", "recording")
            ]
            if busy:
                raise Exception(
                    "A recording is already in progress. Stop or cancel it before starting another."
                )

            recording_id = str(uuid.uuid4())
            duration = min(max(MIN_RECORDING_DURATION, int(duration)), MAX_RECORDING_DURATION)

            self.active_recordings[recording_id] = {
                "id": recording_id,
                "duration": duration,
                "copy_to_clipboard": bool(copy_to_clipboard),
                "preview_mode": bool(preview_mode),
                "status": "starting",
                "created_at": datetime.now(),
                "stop_requested": False,
            }

            thread = threading.Thread(target=self._record_audio, args=(recording_id, duration))
            thread.daemon = True
            thread.start()

            return recording_id

        except Exception as e:
            error_msg = str(e)
            print(f"StartRecording error: {error_msg}")
            dummy_id = str(uuid.uuid4())
            self._emit_threadsafe(self.RecordingError, dummy_id, error_msg)
            return dummy_id

    @method()
    def StopRecording(self, recording_id: "s") -> "b":
        """Stop an active recording."""
        try:
            recording_info = self.active_recordings.get(recording_id)
            if not recording_info:
                return False

            # Only raise the flag. The recording worker owns process termination
            # so it can honour MIN_RECORDING_TIME first. Sending SIGINT here made
            # ffmpeg exit within a few hundred milliseconds, which meant the
            # minimum-duration logic never ran and a quick tap of the shortcut
            # produced a clipped file that failed as "no speech detected".
            recording_info["stop_requested"] = True

            return True

        except Exception as e:
            print(f"StopRecording error: {e}")
            return False

    @method()
    def CancelRecording(self, recording_id: "s") -> "b":
        """Cancel an active recording without processing."""
        try:
            recording_info = self.active_recordings.get(recording_id)
            if not recording_info:
                return False

            print(f"Cancelling recording {recording_id}")
            recording_info["status"] = "cancelled"
            recording_info["stop_requested"] = True

            self._cleanup_recording(recording_id)
            self._emit_threadsafe(self.RecordingStopped, recording_id, "cancelled")

            return True

        except Exception as e:
            print(f"CancelRecording error: {e}")
            return False

    @method()
    def TypeText(self, text: "s", copy_to_clipboard: "b") -> "b":
        """Type provided text directly."""
        try:
            success = True

            if not self._type_text(text):
                success = False

            if copy_to_clipboard:
                if not self._copy_to_clipboard(text):
                    print("Failed to copy to clipboard")

            self.TextTyped(text, success)
            return success

        except Exception as e:
            print(f"TypeText error: {e}")
            self.TextTyped(text, False)
            return False

    @method()
    def GetServiceStatus(self) -> "s":
        """Get current service status."""
        try:
            deps_ok, missing = self._check_dependencies()
            if not deps_ok:
                return f"dependencies_missing:{','.join(missing)}"

            active_count = len(
                [
                    r
                    for r in self.active_recordings.values()
                    if r.get("status") in ["recording", "transcribing"]
                ]
            )

            return (
                f"ready:active_recordings={active_count},"
                f"model={self.whisper_model_name},device={self.whisper_device}"
            )

        except Exception as e:
            return f"error:{str(e)}"

    @method()
    def CheckDependencies(self) -> "bas":
        """Check if all dependencies are available."""
        try:
            deps_ok, missing = self._check_dependencies()
            return [deps_ok, missing]
        except Exception as e:
            return [False, [f"Error checking dependencies: {str(e)}"]]

    # D-Bus Signals
    @dbus_signal()
    def RecordingStarted(self, recording_id: "s") -> "s":
        return recording_id

    @dbus_signal()
    def RecordingStopped(self, recording_id: "s", reason: "s") -> "ss":
        return [recording_id, reason]

    @dbus_signal()
    def TranscriptionReady(self, recording_id: "s", text: "s") -> "ss":
        return [recording_id, text]

    @dbus_signal()
    def RecordingError(self, recording_id: "s", error_message: "s") -> "ss":
        return [recording_id, error_message]

    @dbus_signal()
    def TextTyped(self, text: "s", success: "b") -> "sb":
        return [text, success]

    # Microphone level (0..1) for the live waveform, about every 50 ms while recording.
    @dbus_signal()
    def AudioLevel(self, recording_id: "s", level: "d") -> "sd":
        return [recording_id, level]

    def shutdown(self):
        """Attempt graceful shutdown of active recordings."""
        # _cleanup_recording stops ffmpeg through _terminate_ffmpeg's escalation
        # and removes the audio file, so just delegate to it here.
        for recording_id in list(self.active_recordings.keys()):
            self._cleanup_recording(recording_id)


async def _async_main():
    loop = asyncio.get_running_loop()
    service = Speech2TextService(loop)

    bus = await MessageBus().connect()
    bus.export(OBJECT_PATH, service)
    await bus.request_name(BUS_NAME)

    print("Starting Speech2Text D-Bus service main loop (asyncio)...")

    def _handle_shutdown(signum=None):
        print(f"Received signal {signum}, shutting down...")
        try:
            service.shutdown()
        finally:
            bus.disconnect()

    # Prefer asyncio-native signal handlers
    try:
        loop.add_signal_handler(signal.SIGTERM, _handle_shutdown, signal.SIGTERM)
        loop.add_signal_handler(signal.SIGINT, _handle_shutdown, signal.SIGINT)
    except (NotImplementedError, RuntimeError):
        # Fallback for environments without add_signal_handler
        signal.signal(signal.SIGTERM, lambda s, f: loop.call_soon_threadsafe(_handle_shutdown, s))
        signal.signal(signal.SIGINT, lambda s, f: loop.call_soon_threadsafe(_handle_shutdown, s))

    try:
        await bus.wait_for_disconnect()
    finally:
        # Best-effort cleanup
        try:
            service.shutdown()
        except Exception:
            pass

    return 0


def main():
    """Main function to start the D-Bus service."""
    try:
        return asyncio.run(_async_main())
    except KeyboardInterrupt:
        return 0
    except Exception as e:
        print(f"Error starting service: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
