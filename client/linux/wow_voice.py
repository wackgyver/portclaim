"""Explicit, owned WoW voice jobs producing PRIVATE drafts, never text injection.

No import/constructor I/O. No daemon, global configuration, clipboard, keyboard,
network backend or service operations. focus_getter must be prompt, thread-safe,
and return the same opaque token only while the selected WoW window has focus.
Focus is sampled during work; this is not a compositor-level focus interlock.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import unicodedata
import wave

SOURCE = "portclaim_mic.monitor"
BINARY = "/usr/lib/voxtype/voxtype-vulkan"
MODEL_RELATIVE = ".local/share/portclaim/wow-voice/ggml-large-v3-turbo-q8_0.bin"
MODEL_SIZE = 874188075
MODEL_SHA256 = "317eb69c11673c9de1e1f0d459b253999804ec71ac4c23c17ecf5fbe24e259a1"
MAX_PCM = 60 * 32000
MAX_OUTPUT = 65536
MAX_DRAFT = 4096
RECORD_SECONDS = 60.0
TRANSCRIBE_SECONDS = 120.0
POLL_SECONDS = 0.05
STOP_SECONDS = 2.0
CLOSE_SECONDS = 6.0


class VoiceError(RuntimeError):
    """Sanitized local lifecycle error; never contains captured text."""


class _Cancelled(Exception):
    pass


def _private_directory(path: Path, create=False):
    if not path.is_absolute():
        raise VoiceError("Runtime directory must be absolute.")
    for part in (path, *path.parents):
        if part.is_symlink():
            raise VoiceError("Symlink runtime directory refused.")
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.stat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077):
        raise VoiceError("Runtime directory must be private and owned by this user.")


def _new_file(path: Path):
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")


def _config(model: Path, directory: Path) -> str:
    # JSON quoting is a TOML basic string for these ordinary absolute paths.
    # File output is defense in depth; the pinned transcribe command itself
    # bypasses output dispatch entirely. Optional hooks are absent (None).
    return f'''engine = "whisper"
[hotkey]
enabled = false
[whisper]
mode = "local"
model = {json.dumps(str(model), ensure_ascii=False)}
language = "en"
translate = false
streaming = false
eager_processing = false
gpu_isolation = false
[vad]
enabled = true
backend = "energy"
[output]
mode = "file"
file_path = {json.dumps(str(directory / "unused-output.txt"), ensure_ascii=False)}
fallback_to_clipboard = false
auto_submit = false
wait_for_modifier_release = false
[output.notification]
on_recording_start = false
on_recording_stop = false
on_transcription = false
on_no_speech = false
[text]
smart_auto_submit = false
spoken_punctuation = false
filter_filler_words = false
replacements = {{}}
'''


def _parse_transcript(raw: bytes) -> str:
    if len(raw) > MAX_OUTPUT:
        raise VoiceError("Transcription output exceeded limit.")
    try:
        text = raw.decode("utf-8").replace("\r\n", "\n")
    except UnicodeError:
        raise VoiceError("Invalid transcription output encoding.") from None
    header, separator, draft = text.partition("\n\n")
    lines = header.splitlines()
    if (len(lines) < 3 or not lines[0].startswith("Loading audio file: ")
            or lines[1] != "Audio format: 16000 Hz, 1 channel(s), Int"
            or re.fullmatch(r"Processing [0-9]+ samples \([0-9]+\.[0-9]+s\)\.\.\.", lines[2]) is None):
        raise VoiceError("Unexpected transcription diagnostics format.")
    extra = lines[3:]
    if extra and re.fullmatch(r"VAD: [0-9]+\.[0-9]+s speech \([0-9]+\.[0-9]+% of audio\)", extra[0]):
        extra = extra[1:]
    if extra == ["No speech detected, skipping transcription."] and not separator:
        return ""
    if extra or not separator:
        raise VoiceError("Missing transcription separator or unexpected diagnostics.")
    draft = "".join(c for c in draft if not unicodedata.category(c).startswith("C") or c in "\n\r\t").strip()
    if len(draft) > MAX_DRAFT:
        raise VoiceError("Draft exceeded 4096 character limit.")
    return draft


class Controller:
    """toggle starts/stops recording; transcribing toggles never enqueue jobs.

    snapshot returns (state, draft). States: idle, preparing, recording, stopping,
    transcribing, draft, cancelled, error, cleanup-error, closed. Errors are
    intentionally payload-free. close cancels, joins <=6 seconds, and raises
    VoiceError if cleanup cannot be established; callers must retain their lock.
    """
    def __init__(self, focus_getter):
        self._focus_getter = focus_getter
        self._lock = threading.RLock()
        self._state, self._draft = "idle", ""
        self._thread = None
        self._proc = None
        self._cancel = threading.Event()
        self._finish = threading.Event()
        self._closed = False
        self._uncertain = False
        self._verified_model = None

    def snapshot(self):
        with self._lock:
            return self._state, self._draft

    def _focus(self):
        try:
            return self._focus_getter()
        except Exception:
            return None

    def toggle(self):
        token = self._focus()
        with self._lock:
            if self._closed or self._uncertain:
                raise VoiceError("Voice controller is closed or cleanup is uncertain.")
            if token is None:
                self._cancel.set()
                self._state, self._draft = "cancelled", ""
                return
            if self._thread is not None and self._thread.is_alive():
                if self._state == "recording":
                    self._finish.set()
                    self._state = "stopping"
                elif self._state == "preparing":
                    self._cancel.set()
                return
            self._cancel = threading.Event()
            self._finish = threading.Event()
            self._state, self._draft = "preparing", ""
            self._thread = threading.Thread(target=self._run, args=(token,),
                                            name="portclaim-wow-voice", daemon=True)
            self._thread.start()

    def close(self):
        with self._lock:
            self._closed = True
            self._cancel.set()
            self._draft = ""
            thread = self._thread
        if thread is not None:
            thread.join(CLOSE_SECONDS)
        with self._lock:
            if (thread is not None and thread.is_alive()) or self._uncertain or self._proc is not None:
                self._state = "cleanup-error"
                raise VoiceError("Owned voice job cleanup is uncertain; keep the mapped-session lock.")
            self._state = "closed"

    def _check(self, token):
        if self._cancel.is_set() or self._focus() != token:
            self._cancel.set()
            raise _Cancelled

    @staticmethod
    def _notify(state):
        messages = {'recording': 'Recording PortClaim mic. Press the assigned dial again to finish (60 s maximum).',
                    'transcribing': 'Transcribing locally. Remain in WoW until the draft-ready notification.',
                    'draft': 'Draft ready. Open PortClaim to copy, then paste and review in the intended WoW chat box.',
                    'no-speech': 'No speech detected. Nothing copied or sent.',
                    'cancelled': 'Dictation cancelled. Nothing copied or sent.'}
        text = messages.get(state, 'Dictation could not finish. See PortClaim for the sanitized error.' if state.startswith('error') else '')
        if not text:
            return
        try:
            subprocess.run(['/usr/bin/notify-send', '--app-name=PortClaim', '--expire-time=3500',
                            'WoW dictation', text], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=1, check=False)
        except (OSError, subprocess.TimeoutExpired):
            pass  # Optional notification; authoritative state remains in the UI.

    def _state_to(self, state):
        with self._lock:
            if self._cancel.is_set():
                return
            self._state = state
        self._notify(state)

    @staticmethod
    def _identity(info):
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    def _native(self, token):
        path = Path.home() / '.local/share/portclaim/wow-voice/native.json'
        with path.open('rb') as stream:
            raw = stream.read(4097)
        if len(raw) > 4096:
            raise VoiceError('Invalid private Voxtype runtime receipt.')
        receipt = json.loads(raw)
        if (receipt.get('version') != '1.1.1'
                or receipt.get('source_revision') != '014c56105b2f071bb3457c51a95c38be380e5124'
                or re.fullmatch('[0-9a-f]{64}', receipt.get('binary_sha256', '')) is None):
            raise VoiceError('Review the installed Voxtype runtime before use.')
        with open(BINARY, 'rb') as stream:
            if not 0 < os.fstat(stream.fileno()).st_size < 100 * 1024**2:
                raise VoiceError('Unexpected Voxtype runtime size.')
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        self._check(token)
        if digest != receipt['binary_sha256']:
            raise VoiceError('Voxtype binary changed; review its output contract before recording.')

    def _model(self, token):
        path = Path.home() / MODEL_RELATIVE
        if path.is_symlink():
            raise VoiceError("Pinned model must be a regular local file.")
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path, flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            identity = self._identity(info)
            if not stat.S_ISREG(info.st_mode) or info.st_size != MODEL_SIZE:
                raise VoiceError("Pinned model is missing or has unexpected size.")
            if self._verified_model != (str(path), identity):
                digest = hashlib.sha256()
                remaining = MODEL_SIZE
                next_focus_check = 0.0
                while remaining:
                    if self._cancel.is_set():
                        raise _Cancelled
                    if time.monotonic() >= next_focus_check:
                        self._check(token)
                        next_focus_check = time.monotonic() + .25
                    chunk = stream.read(min(1024 * 1024, remaining))
                    if not chunk:
                        raise VoiceError("Pinned model was truncated during verification.")
                    digest.update(chunk)
                    remaining -= len(chunk)
                if digest.hexdigest() != MODEL_SHA256:
                    raise VoiceError("Pinned model checksum mismatch.")
            if self._identity(os.fstat(stream.fileno())) != identity or self._identity(path.stat()) != identity:
                raise VoiceError("Pinned model changed during verification.")
        self._verified_model = str(path), identity
        self._check(token)
        return path

    def _spawn(self, args, output, env):
        # Only this worker spawns/reaps; close signals cancellation and joins.
        if self._cancel.is_set():
            raise _Cancelled
        proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=output,
                                stderr=subprocess.DEVNULL, env=env, close_fds=True)
        with self._lock:
            self._proc = proc
        return proc

    def _reap(self):
        with self._lock:
            proc = self._proc
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=STOP_SECONDS)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=STOP_SECONDS)
            else:
                proc.wait(timeout=STOP_SECONDS)
        except Exception:
            with self._lock:
                self._uncertain = True
            raise VoiceError("Could not establish owned subprocess termination.") from None
        with self._lock:
            self._proc = None

    def _wait_output(self, proc, path, token, timeout):
        deadline = time.monotonic() + timeout
        while True:
            self._check(token)
            if path.stat().st_size > MAX_OUTPUT:
                raise VoiceError("Owned command output exceeded limit.")
            code = proc.poll()
            if code is not None:
                if code != 0:
                    raise VoiceError("Owned command failed.")
                self._reap()
                self._check(token)
                with path.open("rb") as stream:
                    raw = stream.read(MAX_OUTPUT + 1)
                if len(raw) > MAX_OUTPUT:
                    raise VoiceError("Owned command output exceeded limit.")
                return raw
            if time.monotonic() >= deadline:
                raise VoiceError("Owned command timed out.")
            self._cancel.wait(POLL_SECONDS)

    def _microphone(self, directory, token, env):
        path = directory / "sources.json"
        with _new_file(path) as output:
            proc = self._spawn(["/usr/bin/pactl", "--format=json", "list", "sources"], output, env)
            raw = self._wait_output(proc, path, token, 5.0)
        sources = json.loads(raw)
        if not isinstance(sources, list):
            raise VoiceError("Invalid Pulse source metadata.")
        matches = [s for s in sources if isinstance(s, dict) and s.get("name") == SOURCE]
        if (len(matches) != 1 or matches[0].get("mute") is not False
                or matches[0].get("state") not in ("RUNNING", "IDLE", "SUSPENDED")):
            raise VoiceError("Exact PortClaim microphone source unavailable or muted.")
        source = matches[0]
        # Monitor sources commonly have no physical port. If metadata explicitly
        # declares an active port unavailable, never fall back to another source.
        for port in source.get("ports", []):
            if (isinstance(port, dict) and port.get("name") == source.get("active_port")
                    and port.get("availability") in ("not available", "unavailable", "no")):
                raise VoiceError("PortClaim source active port is unavailable.")

    def _record(self, directory, token, env):
        path = directory / "capture.pcm"
        with _new_file(path) as output:
            proc = self._spawn(["/usr/bin/parec", "--device=" + SOURCE, "--raw", "--format=s16le",
                                "--rate=16000", "--channels=1"], output, env)
            deadline = time.monotonic() + RECORD_SECONDS
            self._state_to("recording")
            while True:
                self._check(token)
                if time.monotonic() >= deadline or path.stat().st_size >= MAX_PCM:
                    raise _Cancelled  # Timeout/size limit cancels, NEVER auto-transcribes.
                if self._finish.is_set():
                    break
                if proc.poll() is not None:
                    raise VoiceError("Owned recorder exited unexpectedly.")
                self._cancel.wait(POLL_SECONDS)
            self._reap()
        self._check(token)
        size = path.stat().st_size
        if not size or size > MAX_PCM or size % 2:
            raise VoiceError("Recording is empty, oversized or incomplete PCM.")
        wav = directory / "capture.wav"
        with _new_file(wav) as output, wave.open(output, "wb") as writer, path.open("rb") as pcm:
            writer.setnchannels(1)
            writer.setsampwidth(2)
            writer.setframerate(16000)
            writer.writeframes(pcm.read(MAX_PCM))
        return wav

    def _run(self, token):
        directory = None
        result, state = "", "error"
        try:
            self._check(token)
            self._native(token)
            model = self._model(token)
            runtime_value = os.environ.get("XDG_RUNTIME_DIR", "")
            if not runtime_value:
                raise VoiceError("Private XDG_RUNTIME_DIR is required.")
            runtime = Path(runtime_value)
            _private_directory(runtime)
            base = runtime / "portclaim-wow-voice"
            _private_directory(base, create=True)
            directory = Path(tempfile.mkdtemp(prefix="job-", dir=base))
            _private_directory(directory)
            # Explicit config wins over global files; remove all native env overrides.
            env = {k: v for k, v in os.environ.items() if not k.startswith("VOXTYPE_")}
            self._check(token)
            self._microphone(directory, token, env)
            self._check(token)
            wav = self._record(directory, token, env)
            self._check(token)
            # Verify memoized identity again before allowing native model loading.
            model = self._model(token)
            config = directory / "config.toml"
            with _new_file(config) as output:
                output.write(_config(model, directory).encode("utf-8"))
            self._state_to("transcribing")
            path = directory / "transcript.out"
            with _new_file(path) as output:
                proc = self._spawn([BINARY, "--config", str(config), "-q", "transcribe", str(wav)], output, env)
                raw = self._wait_output(proc, path, token, TRANSCRIBE_SECONDS)
            result = _parse_transcript(raw)
            self._check(token)
            state = 'draft' if result else 'no-speech'
        except _Cancelled:
            state = "cancelled"
        except VoiceError as exc:
            state = 'error: ' + str(exc)[:180]  # Only our fixed, payload-free error messages.
        except Exception:
            state = 'error: voice runtime unavailable; check private model/runtime receipt and Pulse source'
        finally:
            try:
                self._reap()
            except VoiceError:
                state, result = "cleanup-error", ""
            if directory is not None:
                try:
                    shutil.rmtree(directory)
                except OSError:
                    with self._lock:
                        self._uncertain = True
                    state, result = "cleanup-error", ""
            if state == "draft" and (self._cancel.is_set() or self._focus() != token):
                state, result = "cancelled", ""
            with self._lock:
                if self._closed:
                    result = ""
                self._state = state
                self._draft = result if state == "draft" else ""
                notify = not self._closed
            if notify:
                self._notify(state)
