"""Mic CAS/lifecycle regressions. No hardware, real UDP, or HTTP requests."""
from contextlib import ExitStack
import io
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "hub"))
import audio
import microphone
import server


def request(op="start", revision=0, client_id="owner", dest="192.0.2.20:27183"):
    return dict(op=op, revision=revision, client_id=client_id, dest=dest)


class ControlTests(unittest.TestCase):
    def setUp(self):
        self.registry = server.Registry()
        self.control = self.registry.microphone

    def test_get_is_observational_and_initially_off(self):
        with patch.object(audio, "select_mic") as select, patch.object(audio, "capture_pcm") as capture:
            self.assertEqual(self.control.snapshot(), {"schema": 1, "revision": 0, "route": None,
                "capture": {"state": "off", "last_frame_age": None, "error": None}})
        select.assert_not_called(); capture.assert_not_called()

    def test_start_idempotence_and_exact_shape_validation(self):
        initial = self.control.action(request())
        self.assertEqual(initial["capture"]["state"], "starting")
        self.assertEqual(initial["revision"], 1)
        self.assertEqual(self.control.action(request(revision=1)), initial)
        invalid = [dict(request(), extra=True), {k:v for k,v in request().items() if k != "dest"},
                   dict(request(), revision=True), dict(request(), revision=-1), dict(request(), op="toggle"),
                   dict(request(), client_id=""), dict(request(), dest="host:0"), dict(request(), dest="host:65536"),
                   dict(request(), dest="host:abc"), dict(request(), dest="http://host:44"),
                   dict(request(), client_id="owner\n"), dict(request(), dest="host:１２")]
        for body in invalid:
            with self.subTest(body=body), self.assertRaises(microphone.Error) as caught:
                self.control.action(body)
            self.assertEqual(caught.exception.status, 400)
        self.assertEqual(self.control.snapshot(), initial)

    def test_managed_start_requires_numeric_ipv4_but_legacy_hostname_stop_is_allowed(self):
        with self.assertRaises(microphone.Error) as caught:
            self.control.action(request(dest='receiver.invalid:27183'))
        self.assertEqual(caught.exception.status, 400)
        self.registry.claim('mic', {'client_id': 'owner', 'dest': 'receiver.invalid:27183'})
        self.assertEqual(self.control.action(request('stop', 1, dest='receiver.invalid:27183'))['capture']['state'], 'off')

    def test_stop_on_empty_route_invalidates_a_dispatched_but_delayed_start(self):
        before = self.control.snapshot()['revision']
        self.control.action(request('stop', before))
        with self.assertRaises(microphone.Error):
            self.control.action(request('start', before))
        self.assertIsNone(self.control.snapshot()['route'])

    def test_wrong_owner_or_destination_never_steals_or_releases(self):
        initial = self.control.action(request())
        for op in ("start", "stop"):
            for changes in ({"client_id": "other"}, {"dest": "192.0.2.21:27183"}, {"dest": "192.0.2.20:27184"}):
                with self.assertRaises(microphone.Error) as caught:
                    self.control.action(request(op, 1, **changes))
                self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.control.snapshot(), initial)

    def test_stale_stop_cannot_release_a_new_legacy_owner(self):
        self.control.action(request())
        self.registry.claim("mic", {"client_id": "new", "dest": "192.0.2.21:27183"})
        with self.assertRaises(microphone.Error):
            self.control.action(request("stop", 1))
        self.assertEqual(self.registry.route("mic")["client_id"], "new")
        self.assertEqual(self.control.snapshot()["revision"], 2)

    def test_concurrent_compare_and_set_has_one_winner(self):
        barrier = threading.Barrier(3)
        outcomes = []
        def start(owner):
            barrier.wait()
            try:
                outcomes.append(self.control.action(request(client_id=owner)))
            except microphone.Error as exc:
                outcomes.append(exc.status)
        threads = [threading.Thread(target=start, args=(owner,)) for owner in ("one", "two")]
        for thread in threads: thread.start()
        barrier.wait()
        for thread in threads: thread.join(1); self.assertFalse(thread.is_alive())
        self.assertEqual(sum(isinstance(item, dict) for item in outcomes), 1)
        self.assertIn(409, outcomes)
        self.assertEqual(self.control.snapshot()["revision"], 1)

    def test_legacy_revision_and_other_routes_unchanged(self):
        self.registry.claim("magictrackpad", {"client_id": "track", "dest": "192.0.2.20:27184"})
        other = self.registry.route("magictrackpad")
        self.registry.claim("mic", {"dest": "192.0.2.20:27183", "client_id": "owner"})
        self.assertEqual(self.control.snapshot()["revision"], 1)
        self.registry.release("mic")
        self.assertEqual(self.control.snapshot()["revision"], 2)
        self.control.action(request(revision=2))
        # The managed path must not delegate to an unconditional Registry.release.
        with patch.object(self.registry, "release", side_effect=AssertionError("unsafe release")):
            self.control.action(request("stop", 3))
        self.assertEqual(self.control.snapshot()["revision"], 4)
        self.assertEqual(self.registry.route("magictrackpad"), other)
        self.registry.release("magictrackpad")
        self.assertEqual(self.control.snapshot()["revision"], 4)

    def test_disabled_worker_refuses_start_without_route_mutation(self):
        self.control.available = False
        with self.assertRaises(microphone.Error) as caught:
            self.control.action(request())
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(self.control.snapshot()["revision"], 0)
        self.assertIsNone(self.registry.route("mic"))

    def test_snapshot_route_is_a_copy(self):
        snap = self.control.action(request())
        snap["route"]["client_id"] = "intruder"
        self.assertEqual(self.registry.route("mic")["client_id"], "owner")

    def test_live_requires_successful_forward_and_stale_is_not_live(self):
        now = [10.0]
        self.control.clock = lambda: now[0]
        self.control.action(request())
        attempt, route = self.control.begin()
        sock = MagicMock(); sock.sendto.return_value = 3
        self.assertEqual(self.control.snapshot()["capture"]["state"], "starting")
        self.assertTrue(self.control.forward(attempt, sock, b"pcm", (route["dest_host"], route["dest_port"])))
        self.assertEqual(self.control.snapshot()["capture"]["state"], "live")
        now[0] += microphone.LIVE_WINDOW + .01
        snap = self.control.snapshot()
        self.assertEqual(snap["capture"]["state"], "error")
        self.assertEqual(snap["capture"]["error"], "stale_frames")
        self.assertGreater(snap["capture"]["last_frame_age"], microphone.LIVE_WINDOW)
        self.assertEqual(snap["revision"], 1)

    def test_failed_send_never_marks_live(self):
        self.control.action(request())
        attempt, _ = self.control.begin()
        sock = MagicMock(); sock.sendto.side_effect = BlockingIOError()
        with self.assertRaises(OSError): self.control.forward(attempt, sock, b"pcm", ("192.0.2.20", 27183))
        self.assertEqual(self.control.snapshot()["capture"]["state"], "starting")
        self.assertIsNone(self.control.snapshot()["capture"]["last_frame_age"])

    def test_stop_waits_for_reap_not_just_route_removal(self):
        self.control.action(request())
        attempt, _ = self.control.begin()
        snap = self.control.action(request("stop", 1))
        self.assertIsNone(snap["route"])
        self.assertEqual(snap["capture"]["state"], "stopping")
        with self.assertRaises(microphone.Error): self.control.action(request(revision=2))
        self.control.finish(attempt, reaped=True)
        self.assertEqual(self.control.snapshot()["capture"]["state"], "off")
        self.assertEqual(self.control.action(request(revision=2))["capture"]["state"], "starting")

    def test_cleanup_uncertainty_latches_even_after_legacy_claim_or_release(self):
        self.control.action(request())
        attempt, _ = self.control.begin()
        self.control.action(request("stop", 1))
        self.control.finish(attempt, reaped=False)
        self.assertEqual(self.control.snapshot()["capture"]["error"], "cleanup_unconfirmed")
        with self.assertRaises(microphone.Error) as caught: self.control.action(request(revision=2))
        self.assertEqual(caught.exception.status, 503)
        self.registry.claim("mic", {"dest": "192.0.2.20:27183", "client_id": "owner"})
        self.assertIsNone(self.control.begin())
        self.registry.release("mic")
        self.control.action(request("stop", 4))
        self.assertEqual(self.control.snapshot()["capture"]["state"], "error")
        self.assertIsNone(self.control.begin())

    def test_managed_failure_needs_explicit_stop_start_legacy_can_retry(self):
        self.control.action(request())
        attempt, _ = self.control.begin()
        self.control.finish(attempt, reaped=True, error="source_unavailable")
        self.control.action(request(revision=1))
        self.assertIsNone(self.control.begin())
        self.control.action(request("stop", 1))
        self.control.action(request(revision=2))
        self.assertIsNotNone(self.control.begin())
        registry = server.Registry()
        registry.claim("mic", {"dest": "192.0.2.20:27183"})
        attempt, _ = registry.microphone.begin()
        registry.microphone.finish(attempt, reaped=True, error="source_unavailable")
        self.assertIsNotNone(registry.microphone.begin())

    def test_legacy_replacement_cannot_reuse_capture_or_buffered_frames(self):
        self.control.action(request())
        attempt, _ = self.control.begin()
        self.registry.claim("mic", {"dest": "192.0.2.21:27183"})
        sock = MagicMock()
        self.assertFalse(self.control.forward(attempt, sock, b"old", ("192.0.2.20", 27183)))
        sock.sendto.assert_not_called()
        self.assertIsNone(self.control.begin())
        self.control.finish(attempt, reaped=True)
        self.assertIsNotNone(self.control.begin())

    def test_send_boundary_is_atomic_with_stop(self):
        self.control.action(request())
        attempt, _ = self.control.begin()
        entered, resume, stopped = threading.Event(), threading.Event(), threading.Event()
        sock = MagicMock()
        def send(packet, dest):
            entered.set()
            if not resume.wait(1): raise RuntimeError("test timeout")
            return len(packet)
        sock.sendto.side_effect = send
        sender = threading.Thread(target=self.control.forward, args=(attempt, sock, b"pcm", ("192.0.2.20", 27183)))
        def stop():
            self.control.action(request("stop", 1)); stopped.set()
        sender.start(); self.assertTrue(entered.wait(1))
        cutter = threading.Thread(target=stop); cutter.start()
        self.assertFalse(stopped.wait(.02))
        resume.set(); sender.join(1); cutter.join(1)
        self.assertTrue(stopped.is_set())
        self.assertFalse(self.control.forward(attempt, sock, b"old", ("192.0.2.20", 27183)))
        self.assertEqual(sock.sendto.call_count, 1)


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.control = server.Registry().microphone
        self.control.action(request())
        self.reserved = self.control.begin()
        self.proc = MagicMock(); self.proc.wait.return_value = 0
        self.sock = MagicMock(); self.sock.sendto.side_effect = lambda packet, dest: len(packet)
        self.stack = ExitStack(); self.addCleanup(self.stack.close)
        for target, name, value in [(audio, "select_mic", (audio.AlsaCapture(1, 0, "fake"), "fake")),
                (audio, "capture_pcm", self.proc), (audio.socket, "socket", self.sock),
                (audio.socket, "getaddrinfo", [(None, None, None, None, ("192.0.2.20", 27183))])]:
            self.stack.enter_context(patch.object(target, name, return_value=value))
        self.stack.enter_context(patch.object(audio.os, "set_blocking"))

    def test_numeric_managed_capture_never_enters_native_resolver(self):
        with patch.object(audio.socket, 'getaddrinfo', side_effect=AssertionError('native DNS used')), \
             patch.object(audio, 'read_pcm', return_value=b''):
            audio.capture_attempt(self.control, *self.reserved)
        self.proc.kill.assert_called_once()

    def test_release_during_read_discards_already_buffered_pcm(self):
        def read(proc):
            self.control.action(request("stop", 1))
            return b"\x01\x00" * (audio.FRAME_BYTES // 2)
        with patch.object(audio, "read_pcm", side_effect=read):
            audio.capture_attempt(self.control, *self.reserved)
        self.sock.sendto.assert_not_called()
        self.proc.kill.assert_called_once()
        self.proc.wait.assert_called_once_with(timeout=audio.REAP_DEADLINE)
        self.assertEqual(self.control.snapshot()["capture"]["state"], "off")

    def test_no_frames_hits_deadline_and_does_not_retry(self):
        with patch.object(audio, "read_pcm", return_value=None), patch.object(audio.time, "monotonic", side_effect=[0, 0, 3]):
            audio.capture_attempt(self.control, *self.reserved)
        self.assertEqual(self.control.snapshot()["capture"]["error"], "frame_timeout")
        self.assertIsNone(self.control.begin())
        self.proc.kill.assert_called_once()

    def test_wait_timeout_is_error_not_off_and_no_second_capture(self):
        self.proc.wait.side_effect = subprocess.TimeoutExpired("owned fake", .5)
        self.control.action(request("stop", 1))
        # Simulate cut during process open (after the pre-open route check).
        with patch.object(self.control, "alive", side_effect=[True, True, False]):
            audio.capture_attempt(self.control, *self.reserved)
        self.assertEqual(self.control.snapshot()["capture"]["error"], "cleanup_unconfirmed")
        self.assertIsNone(self.control.begin())

    def test_off_not_reported_until_wait_confirms_exit(self):
        states = []
        def wait(timeout):
            states.append(self.control.snapshot()["capture"]["state"])
            return -9
        self.proc.wait.side_effect = wait
        def read(proc):
            self.control.action(request("stop", 1))
            return None
        with patch.object(audio, "read_pcm", side_effect=read):
            audio.capture_attempt(self.control, *self.reserved)
        self.assertEqual(states, ["stopping"])
        self.assertEqual(self.control.snapshot()["capture"]["state"], "off")

    def test_sequence_survives_explicit_capture_restarts(self):
        sequence = [40]
        with patch.object(audio, "read_pcm", side_effect=[b"\x00" * audio.FRAME_BYTES, b""]):
            audio.capture_attempt(self.control, *self.reserved, sequence=sequence)
        self.control.action(request("stop", 1))
        self.control.action(request(revision=2))
        with patch.object(audio, "read_pcm", side_effect=[b"\x00" * audio.FRAME_BYTES, b""]):
            audio.capture_attempt(self.control, *self.control.begin(), sequence=sequence)
        self.assertEqual([audio.decode_au10(call.args[0])[0] for call in self.sock.sendto.call_args_list], [41, 42])

    def test_partial_frame_is_not_forwarded_and_native_errors_sanitized(self):
        with patch.object(audio, "read_pcm", side_effect=[b"\x01", OSError("private device path")]):
            audio.capture_attempt(self.control, *self.reserved)
        self.sock.sendto.assert_not_called()
        self.assertNotIn("private", str(self.control.snapshot()))
        self.assertEqual(self.control.snapshot()["capture"]["error"], "capture_failed")


class ReadDeadlineTests(unittest.TestCase):
    def test_signal_failure_without_reap_confirmation_is_not_success(self):
        proc = MagicMock()
        proc.kill.side_effect = PermissionError("synthetic")
        proc.wait.side_effect = subprocess.TimeoutExpired("owned fake", 0)
        self.assertFalse(audio.stop_capture(proc))
        proc.stdout.close.assert_called_once()

    def test_nonready_pipe_never_calls_blocking_read(self):
        proc = MagicMock(); proc.stdout.fileno.return_value = 123
        with patch.object(audio.select, "select", return_value=([], [], [])) as select, patch.object(audio.os, "read") as read:
            self.assertIsNone(audio.read_pcm(proc))
        select.assert_called_once_with([123], [], [], audio.READ_SLICE)
        read.assert_not_called(); proc.stdout.read.assert_not_called()

    def test_disposable_owned_silent_process_reaped_quickly_after_release(self):
        # This child is Python sleeping with an open stdout, never arecord/hardware.
        proc = subprocess.Popen([sys.executable, "-B", "-c", "import time; time.sleep(60)"],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        def cleanup():
            if proc.poll() is None: proc.kill()
            proc.wait(timeout=2)
            proc.stdout.close()
        self.addCleanup(cleanup)
        control = server.Registry().microphone
        control.action(request())
        reserved = control.begin()
        reading = threading.Event()
        native_read = audio.read_pcm
        def read(proc):
            reading.set()
            return native_read(proc)
        sock = MagicMock()
        with patch.object(audio, "select_mic", return_value=(audio.AlsaCapture(1, 0, "fake"), "fake")), patch.object(
                audio, "capture_pcm", return_value=proc), patch.object(audio.socket, "socket", return_value=sock), patch.object(
                audio, "read_pcm", side_effect=read), patch.object(
                audio.socket, "getaddrinfo", return_value=[(None, None, None, None, ("192.0.2.20", 27183))]):
            thread = threading.Thread(target=audio.capture_attempt, args=(control, *reserved), daemon=True)
            thread.start()
            self.assertTrue(reading.wait(1))
            started = time.monotonic()
            snap = control.action(request("stop", 1))
            self.assertEqual(snap["capture"]["state"], "stopping")
            thread.join(1.5)
            self.assertFalse(thread.is_alive())
            self.assertLess(time.monotonic() - started, 1.5)
        self.assertIsNotNone(proc.poll())
        self.assertEqual(control.snapshot()["capture"]["state"], "off")
        sock.sendto.assert_not_called()


class HttpContractTests(unittest.TestCase):
    def setUp(self):
        self.registry = server.Registry()
        self.stack = ExitStack(); self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(server, "REG", self.registry))
        self.stack.enter_context(patch.object(server, "DEFAULT_TOKEN", "synthetic-test-token"))

    def handler(self, body=None, token="synthetic-test-token", path="/v1/microphone"):
        handler = object.__new__(server.Handler)
        raw = json.dumps(body).encode() if body is not None else b""
        handler.path = path
        handler.headers = {"X-Usb-Loom-Token": token, "Content-Length": str(len(raw))}
        handler.rfile = io.BytesIO(raw)
        handler.connection = MagicMock()
        handler._json = MagicMock()
        return handler

    def test_get_and_post_authenticated_without_network_or_hardware(self):
        with patch.object(audio, "capture_pcm") as capture:
            for method in ("GET", "POST"):
                handler = self.handler(request(), token="wrong")
                getattr(handler, "do_" + method)()
                self.assertEqual(handler._json.call_args.args[0], 401)
            handler = self.handler()
            handler.do_GET()
            self.assertEqual(handler._json.call_args.args, (200, self.registry.microphone.snapshot()))
            handler = self.handler(request())
            handler.do_POST()
            self.assertEqual(handler._json.call_args.args[0], 200)
            self.assertEqual(handler._json.call_args.args[1]["capture"]["state"], "starting")
            handler = self.handler(request("stop", 0)); handler.do_POST()
            self.assertEqual(handler._json.call_args.args[0], 409)
        capture.assert_not_called()

    def test_reject_queries_duplicate_fields_and_unknown_fields(self):
        for method in ("GET", "POST"):
            handler = self.handler(request(), path="/v1/microphone?op=start")
            getattr(handler, "do_" + method)()
            self.assertEqual(handler._json.call_args.args[0], 400)
        handler = self.handler(dict(request(), unwanted=True)); handler.do_POST()
        self.assertEqual(handler._json.call_args.args[0], 400)
        handler = self.handler()
        raw = b'{"op":"start","op":"stop","revision":0,"client_id":"owner","dest":"host:12"}'
        handler.rfile = io.BytesIO(raw); handler.headers["Content-Length"] = str(len(raw))
        handler.do_POST()
        self.assertEqual(handler._json.call_args.args[0], 400)
        self.assertEqual(self.registry.microphone.snapshot()["revision"], 0)


if __name__ == "__main__":
    unittest.main()
