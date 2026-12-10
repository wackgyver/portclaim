"""Fake subprocess/files only: never invoke Pulse, Voxtype, audio or inference."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import tomllib
import unittest
from unittest.mock import patch
import wave

from client.linux import wow_voice as voice

HEADER = b'Loading audio file: "fake.wav"\nAudio format: 16000 Hz, 1 channel(s), Int\nProcessing 2 samples (0.00s)...\n'


class FakeProcess:
    def __init__(self, kind, output, fixture):
        self.kind, self.fixture = kind, fixture
        self.returncode = None
        self.terminated = self.killed = False
        if kind == "pactl":
            output.write(json.dumps(fixture.sources).encode())
            output.flush()
            self.returncode = 0
        elif kind == "parec":
            output.write(fixture.pcm)
            output.flush()
        elif kind == "transcribe":
            output.write(fixture.transcript)
            output.flush()
            if not fixture.hold_transcriber:
                self.returncode = fixture.transcribe_code

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        if not self.fixture.ignore_terminate:
            self.returncode = -15

    def kill(self):
        self.killed = True
        if not self.fixture.ignore_kill:
            self.returncode = -9

    def wait(self, timeout):
        if self.returncode is None:
            raise subprocess.TimeoutExpired("fake-owned-command", timeout)
        return self.returncode


class FakeNative:
    def __init__(self):
        self.sources = [{"name": voice.SOURCE, "mute": False, "state": "IDLE"}]
        self.pcm = b"\x01\x00\x02\x00"
        self.transcript = HEADER + b"\nPrivate draft.\n"
        self.hold_transcriber = False
        self.transcribe_code = 0
        self.ignore_terminate = self.ignore_kill = False
        self.processes, self.calls, self.configs, self.wavs, self.paths = [], [], [], [], []

    def popen(self, args, **kwargs):
        assert isinstance(args, list)
        assert "shell" not in kwargs
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["stderr"] == subprocess.DEVNULL
        assert kwargs["stdout"] != subprocess.PIPE
        assert all(not k.startswith("VOXTYPE_") for k in kwargs["env"])
        assert kwargs["close_fds"] is True
        self.calls.append(args)
        output = kwargs["stdout"]
        self.paths.append(Path(os.readlink(f"/proc/self/fd/{output.fileno()}")))
        assert os.fstat(output.fileno()).st_mode & 0o777 == 0o600
        if args[0] == "/usr/bin/pactl":
            assert args == ["/usr/bin/pactl", "--format=json", "list", "sources"]
            kind = "pactl"
        elif args[0] == "/usr/bin/parec":
            assert args == ["/usr/bin/parec", "--device=portclaim_mic.monitor", "--raw", "--format=s16le",
                            "--rate=16000", "--channels=1"]
            kind = "parec"
        else:
            assert args[0] == voice.BINARY
            assert args[1] == "--config" and args[3:5] == ["-q", "transcribe"]
            kind = "transcribe"
            self.configs.append(tomllib.loads(Path(args[2]).read_text()))
            with wave.open(args[5], "rb") as wav:
                self.wavs.append((wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.readframes(100)))
        proc = FakeProcess(kind, output, self)
        self.processes.append(proc)
        return proc


class VoiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.runtime = self.home / "runtime"
        self.runtime.mkdir(mode=0o700)
        self.model = self.home / voice.MODEL_RELATIVE
        self.model.parent.mkdir(parents=True)
        self.model.write_bytes(b"FAKE MODEL ONLY")
        binary = self.home / 'fake-voxtype'
        binary.write_bytes(b'NON EXECUTABLE TEST BYTES')
        (self.model.parent / 'native.json').write_text(json.dumps({'version': '1.1.1',
            'source_revision': '014c56105b2f071bb3457c51a95c38be380e5124',
            'binary_sha256': hashlib.sha256(binary.read_bytes()).hexdigest()}))
        self.native = FakeNative()
        self.focus = "fake-wow-window"
        for patcher in (
            patch.object(voice.Path, "home", return_value=self.home),
            patch.object(voice, 'BINARY', str(binary)),
            patch.object(voice.Controller, '_notify'),
            patch.object(voice, "MODEL_SIZE", len(b"FAKE MODEL ONLY")),
            patch.object(voice, "MODEL_SHA256", hashlib.sha256(b"FAKE MODEL ONLY").hexdigest()),
            patch.object(voice, "POLL_SECONDS", 0.001),
            patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.runtime), "VOXTYPE_ENGINE": "remote"}),
            patch.object(voice.subprocess, "Popen", side_effect=self.native.popen),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.controller = voice.Controller(lambda: self.focus)
        self.addCleanup(self.safe_close)

    def assertError(self):
        state, draft = self.controller.snapshot()
        self.assertTrue(state.startswith('error: '), state)
        self.assertEqual(draft, '')

    def safe_close(self):
        try:
            self.controller.close()
        except voice.VoiceError:
            pass

    def wait_state(self, *states):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            state = self.controller.snapshot()[0]
            if state in states:
                return state
            time.sleep(0.001)
        self.fail(f"state {self.controller.snapshot()[0]!r} did not reach {states!r}")

    def completed(self):
        self.controller._thread.join(2)
        self.assertFalse(self.controller._thread.is_alive())

    def test_constructor_inert_and_no_focus_no_job(self):
        self.assertEqual(self.controller.snapshot(), ("idle", ""))
        self.assertEqual(self.native.calls, [])
        self.focus = None
        self.controller.toggle()
        self.assertEqual(self.controller.snapshot(), ("cancelled", ""))
        self.assertEqual(self.native.calls, [])

    def test_full_owned_draft_lifecycle_and_isolated_config(self):
        self.controller.toggle()
        self.wait_state("recording")
        self.assertEqual(self.controller.snapshot()[1], "")
        self.controller.toggle()
        self.completed()
        self.assertEqual(self.controller.snapshot(), ("draft", "Private draft."))
        self.assertEqual(self.native.wavs, [(1, 2, 16000, self.native.pcm)])
        config = self.native.configs[0]
        self.assertEqual(config["engine"], "whisper")
        self.assertEqual(config["whisper"]["model"], str(self.model))
        self.assertEqual(config["whisper"]["mode"], "local")
        self.assertFalse(config["whisper"]["translate"])
        self.assertFalse(config["whisper"]["streaming"])
        self.assertTrue(config["vad"]["enabled"])
        self.assertEqual(config['vad']['backend'], 'energy')
        self.assertEqual(config["output"]["mode"], "file")
        self.assertFalse(config["output"]["fallback_to_clipboard"])
        self.assertFalse(config["output"]["auto_submit"])
        self.assertFalse(config["text"]["smart_auto_submit"])
        for hook in ("pre_recording_command", "pre_output_command", "post_output_command", "post_process"):
            self.assertNotIn(hook, config["output"])
        self.assertTrue(all(not path.exists() for path in self.native.paths))
        self.assertEqual(list((self.runtime / "portclaim-wow-voice").iterdir()), [])
        self.assertTrue(all(p.poll() is not None for p in self.native.processes))
        self.controller.close()
        self.assertEqual(self.controller.snapshot(), ("closed", ""))

    def test_focus_loss_recording_cancels_without_transcription(self):
        self.controller.toggle()
        self.wait_state("recording")
        self.focus = "different-window"
        self.completed()
        self.assertEqual(self.controller.snapshot(), ("cancelled", ""))
        self.assertEqual(len(self.native.calls), 2)
        self.assertTrue(self.native.processes[-1].terminated)

    def test_focus_loss_transcribing_discards_and_ignores_extra_toggles(self):
        self.native.hold_transcriber = True
        self.controller.toggle()
        self.wait_state("recording")
        self.controller.toggle()
        self.wait_state("transcribing")
        deadline = time.monotonic() + 2
        while len(self.native.calls) < 3 and time.monotonic() < deadline:
            time.sleep(0.001)
        self.controller.toggle()
        self.controller.toggle()
        self.assertEqual(len(self.native.calls), 3)
        self.focus = None
        self.completed()
        self.assertEqual(self.controller.snapshot(), ("cancelled", ""))
        self.assertTrue(self.native.processes[-1].terminated)

    def test_record_deadline_cancels_never_transcribes(self):
        with patch.object(voice, "RECORD_SECONDS", 0.01):
            self.controller.toggle()
            self.completed()
        self.assertEqual(self.controller.snapshot(), ("cancelled", ""))
        self.assertEqual(len(self.native.calls), 2)

    def test_pcm_limit_cancels_and_empty_pcm_rejected(self):
        self.native.pcm = b"x" * voice.MAX_PCM
        self.controller.toggle()
        self.completed()
        self.assertEqual(self.controller.snapshot(), ("cancelled", ""))
        self.native.pcm = b""
        self.controller.toggle()
        self.wait_state("recording")
        self.controller.toggle()
        self.completed()
        self.assertError()
        self.assertFalse(self.native.configs)

    def test_muted_missing_and_duplicate_sources_no_fallback(self):
        for sources in ([], [{"name": "default-mic", "mute": False, "state": "RUNNING"}],
                        [{"name": voice.SOURCE, "mute": True, "state": "RUNNING"}],
                        [{"name": voice.SOURCE, "mute": False, "state": "IDLE", "active_port": "fake",
                          "ports": [{"name": "fake", "availability": "not available"}]}],
                        self.native.sources * 2):
            self.native.sources = sources
            self.controller.toggle()
            self.completed()
            self.assertError()
        self.assertTrue(all(call[0] == "/usr/bin/pactl" for call in self.native.calls))

    def test_model_checksum_missing_and_identity_change_rejected(self):
        self.model.write_bytes(b"WRONG MODEL!!!!")
        self.controller.toggle()
        self.completed()
        self.assertError()
        self.assertEqual(self.native.calls, [])
        self.model.unlink()
        self.controller.toggle()
        self.completed()
        self.assertEqual(self.native.calls, [])

    def test_model_memoization_requires_unchanged_identity(self):
        token = self.focus
        self.controller._model(token)
        with patch.object(voice.hashlib, "sha256", side_effect=AssertionError("must be cached")):
            self.controller._model(token)
        self.model.write_bytes(b"CHANGED CONTENT")
        with self.assertRaises(voice.VoiceError):
            self.controller._model(token)

    def test_nonprivate_runtime_refused_without_native_calls(self):
        self.runtime.chmod(0o755)
        self.controller.toggle()
        self.completed()
        self.assertError()
        self.assertEqual(self.native.calls, [])

    def test_symlink_runtime_refused(self):
        link = self.home / "runtime-link"
        link.symlink_to(self.runtime, target_is_directory=True)
        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(link)}):
            self.controller.toggle()
            self.completed()
        self.assertError()
        self.assertEqual(self.native.calls, [])

    def test_stdout_cap_nonzero_and_transcription_timeout(self):
        for output, code, hold in ((b"x" * (voice.MAX_OUTPUT + 1), 0, False),
                                   (HEADER + b"\nprivate\n", 1, False),
                                   (HEADER + b"\nprivate\n", 0, True)):
            self.native.transcript, self.native.transcribe_code, self.native.hold_transcriber = output, code, hold
            with patch.object(voice, "TRANSCRIBE_SECONDS", 0.01):
                self.controller.toggle()
                self.wait_state("recording")
                self.controller.toggle()
                self.completed()
            self.assertError()
            self.assertEqual(list((self.runtime / "portclaim-wow-voice").iterdir()), [])

    def test_close_terminates_and_kills_only_owned_process(self):
        self.native.ignore_terminate = True
        self.controller.toggle()
        self.wait_state("recording")
        proc = self.native.processes[-1]
        self.controller.close()
        self.assertTrue(proc.terminated)
        self.assertTrue(proc.killed)
        self.assertEqual(self.controller.snapshot(), ("closed", ""))
        with self.assertRaises(voice.VoiceError):
            self.controller.toggle()

    def test_uncertain_cleanup_raises_and_no_new_jobs(self):
        self.native.ignore_terminate = self.native.ignore_kill = True
        self.controller.toggle()
        self.wait_state("recording")
        with self.assertRaises(voice.VoiceError):
            self.controller.close()
        self.assertEqual(self.controller.snapshot(), ("cleanup-error", ""))
        with self.assertRaises(voice.VoiceError):
            self.controller.toggle()

    def test_close_join_is_bounded(self):
        entered, release = threading.Event(), threading.Event()

        def blocked_model(token):
            entered.set()
            release.wait(2)
            return self.model

        with patch.object(self.controller, "_model", side_effect=blocked_model), patch.object(voice, "CLOSE_SECONDS", 0.01):
            self.controller.toggle()
            self.assertTrue(entered.wait(1))
            with self.assertRaises(voice.VoiceError):
                self.controller.close()
            release.set()
            self.completed()
        self.assertEqual(self.native.calls, [])

    def test_cleanup_failure_discards_draft_and_close_raises(self):
        self.controller.toggle()
        self.wait_state("recording")
        with patch.object(voice.shutil, "rmtree", side_effect=OSError("fake deletion failure")):
            self.controller.toggle()
            self.completed()
        self.assertEqual(self.controller.snapshot(), ("cleanup-error", ""))
        with self.assertRaises(voice.VoiceError):
            self.controller.close()

    def test_preparing_toggle_cancels_without_capture(self):
        entered, release = threading.Event(), threading.Event()

        def delayed_model(token):
            entered.set()
            release.wait(1)
            self.controller._check(token)
            return self.model

        with patch.object(self.controller, "_model", side_effect=delayed_model):
            self.controller.toggle()
            self.assertTrue(entered.wait(1))
            self.controller.toggle()
            release.set()
            self.completed()
        self.assertEqual(self.controller.snapshot(), ("cancelled", ""))
        self.assertEqual(self.native.calls, [])

    def test_config_quotes_unicode_paths_as_data(self):
        model = Path('/fake/"quoted"/🧵model.bin')
        data = tomllib.loads(voice._config(model, Path('/fake/job')))
        self.assertEqual(data["whisper"]["model"], str(model))

    def test_new_explicit_recording_can_replace_old_draft(self):
        for draft in (b"first", b"second"):
            self.native.transcript = HEADER + b"\n" + draft + b"\n"
            self.controller.toggle()
            self.wait_state("recording")
            self.assertEqual(self.controller.snapshot()[1], "")
            self.controller.toggle()
            self.completed()
            self.assertEqual(self.controller.snapshot(), ("draft", draft.decode()))

    def test_parser_separates_diagnostics_and_sanitizes_controls(self):
        self.assertEqual(voice._parse_transcript(HEADER + b"\nhello\x00\x7f\tworld\n"), "hello\tworld")
        self.assertEqual(voice._parse_transcript(HEADER + b"No speech detected, skipping transcription.\n"), "")
        self.assertEqual(voice._parse_transcript(HEADER + b"\n\n"), "")
        self.assertEqual(voice._parse_transcript(HEADER + b"VAD: 0.00s speech (0.0% of audio)\nNo speech detected, skipping transcription.\n"), "")
        for raw in (b"unrecognized output", HEADER, HEADER + b"\n\xff", HEADER + b"\n" + b"x" * 4097):
            with self.assertRaises(voice.VoiceError):
                voice._parse_transcript(raw)


if __name__ == "__main__":
    unittest.main()
