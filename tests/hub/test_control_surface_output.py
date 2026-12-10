"""Owner/lifecycle/IPC/HTTP tests, with fake devices and loopback only."""
from contextlib import contextmanager
from functools import partial
import io
import json
from pathlib import Path
import socket
import sys
import threading
import time
import unittest
from unittest.mock import Mock, patch

from client.common.control_surface import SurfaceClient, SurfaceError
from hub.control_surface_control import Service, Error
from hub import control_surface_worker as worker
from proto import control_surface as wire

TARGET = {'connection_id': '1-2', 'generation': 'a' * 64}
OWNER, OTHER = 'b' * 64, 'c' * 64
CLEAR = {'op': 'clear'}


class PullDevice:
    def __init__(self, model, mode='success'):
        self.mode = mode
        self.output_count = 0

    def open(self):
        if self.mode == 'slow_open':
            time.sleep(.3)
        return True

    def read(self, timeout=.01):
        if self.mode == 'ack_then_read_hang' and self.output_count:
            time.sleep(30)
        time.sleep(timeout)
        return None

    def output(self, command):
        self.output_count += 1
        wire.validate_output(command)
        if self.mode == 'hang':
            time.sleep(30)
        if self.mode == 'error':
            raise RuntimeError('private fake failure')
        if self.mode == 'bad_ack':
            return None
        if self.mode == 'bool_ack':
            return {'applied': 1}
        if self.mode == 'delay':
            time.sleep(.15)
        if self.mode == 'near_deadline':
            time.sleep(.8)
        return {'applied': True}

    def close(self, notify=False):
        pass


class Backend:
    available, reason = True, 'fake output backend'

    def __init__(self, source=None, model='akp03e_v2'):
        self.model = model
        self.source = source or Mock(output=Mock(return_value={'applied': True}))
        self.closed = False
        self.entering = lambda: None

    def snapshot(self):
        vid, pid = wire.model_spec(self.model)['usb_ids'][0]
        return [{**TARGET, 'model': self.model, 'qualified': True, 'capture_available': True,
                 'vid': f'{vid:04x}', 'pid': f'{pid:04x}', 'usb_revision': '0002', 'product': 'fake'}]

    def verify(self, target, model):
        if target != TARGET or model != self.model:
            raise ValueError('fake stale target')
        return self.snapshot()[0]

    @contextmanager
    def capture(self, target, model):
        self.entering()
        try:
            yield self.source
        finally:
            self.closed = True


def reserve(service, model='akp03e_v2'):
    return service.claim(OWNER, {'target': TARGET, 'model': model})['lease']


class ServiceOutputTests(unittest.TestCase):
    def test_ready_owner_token_model_and_cancelled_gates(self):
        backend = Backend()
        service = Service(backend)
        token = reserve(service)
        body = {'lease': token, 'command': CLEAR}
        with self.assertRaises(Error):
            service.output(OWNER, body)
        def entering():
            with self.assertRaises(Error):
                service.output(OWNER, body)
        backend.entering = entering
        with service.stream(OWNER, token):
            for owner, lease in ((OTHER, token), (OWNER, 'd' * 64)):
                with self.assertRaises(Error):
                    service.output(owner, {**body, 'lease': lease})
            self.assertEqual(service.output(OWNER, body), {'applied': True})
            service.release(OWNER, {'lease': token})
            with self.assertRaises(Error):
                service.output(OWNER, body)
        backend.source.output.assert_called_once_with(CLEAR)
        self.assertTrue(backend.closed)
        with self.assertRaises(Error):
            service.output(OWNER, body)
        other = Service(Backend(model='n3'))
        token = reserve(other, 'n3')
        with other.stream(OWNER, token), self.assertRaises(Error):
            other.output(OWNER, {'lease': token, 'command': CLEAR})
        other.backend.source.output.assert_not_called()

    def test_stale_target_expired_and_failed_output_latch(self):
        for mode in ('stale', 'error', 'bad_ack', 'expired'):
            now = [0]
            backend = Backend()
            service = Service(backend, clock=lambda: now[0])
            token = reserve(service)
            with service.stream(OWNER, token):
                if mode == 'stale':
                    backend.verify = Mock(side_effect=ValueError('changed'))
                elif mode == 'error':
                    backend.source.output.side_effect = RuntimeError('uncertain')
                elif mode == 'bad_ack':
                    backend.source.output.return_value = None
                else:
                    now[0] = 11
                with self.assertRaises(Error):
                    service.output(OWNER, {'lease': token, 'command': CLEAR})
                calls = backend.source.output.call_count
                with self.assertRaises(Error):
                    service.output(OWNER, {'lease': token, 'command': CLEAR})
                self.assertEqual(calls, backend.source.output.call_count)
            self.assertIsNone(service.lease)
            if mode != 'expired':
                self.assertIsNotNone(service.failure)
                with self.assertRaises(Error):
                    reserve(service)

    def test_cancelled_before_dispatch_does_not_invent_output_uncertainty(self):
        backend = Backend()
        service = Service(backend)
        token = reserve(service)
        with service.stream(OWNER, token):
            original = backend.verify
            def verify(target, model):
                row = original(target, model)
                service.release(OWNER, {'lease': token})
                return row
            backend.verify = verify
            with self.assertRaises(Error):
                service.output(OWNER, {'lease': token, 'command': CLEAR})
            backend.source.output.assert_not_called()
        self.assertTrue(backend.closed)
        self.assertIsNone(service.failure)
        self.assertIsNone(service.lease)

    def test_release_and_cleanup_drain_inflight_output_without_queued_commands(self):
        started, finish, cleaned = threading.Event(), threading.Event(), threading.Event()
        backend = Backend()
        def apply(command):
            started.set()
            self.assertTrue(finish.wait(1))
            self.assertFalse(backend.closed)
            return {'applied': True}
        backend.source.output.side_effect = apply
        service = Service(backend)
        token = reserve(service)
        stream = service.stream(OWNER, token)
        stream.__enter__()
        errors = []
        def output():
            try:
                service.output(OWNER, {'lease': token, 'command': CLEAR})
            except Error as exc:
                errors.append(exc)
        thread = threading.Thread(target=output)
        thread.start()
        self.assertTrue(started.wait(1))
        with self.assertRaises(Error):
            service.output(OWNER, {'lease': token, 'command': CLEAR})
        self.assertEqual(service.release(OWNER, {'lease': token}), {'released': True})
        def cleanup():
            stream.__exit__(None, None, None)
            cleaned.set()
        closer = threading.Thread(target=cleanup)
        closer.start()
        self.assertFalse(cleaned.wait(.05))
        finish.set()
        thread.join(2)
        closer.join(2)
        self.assertFalse(thread.is_alive())
        self.assertFalse(closer.is_alive())
        self.assertTrue(cleaned.is_set())
        self.assertEqual(len(errors), 1)  # No success after cancellation raced completion.
        backend.source.output.assert_called_once()
        self.assertIsNotNone(service.failure)


class WorkerOutputTests(unittest.TestCase):
    def test_ready_success_and_unchanged_input_stream(self):
        capture = worker.WorkerCapture('akp03e_v2', partial(PullDevice, mode='slow_open'))
        try:
            with self.assertRaises(worker.WorkerFailure):
                capture.output(CLEAR)
            capture.__enter__()
            for command in (CLEAR, {'op': 'brightness', 'value': 80}, {'op': 'images', 'images': {}}):
                self.assertEqual(capture.output(command), {'applied': True})
                self.assertEqual(capture.read(), [])
        finally:
            capture.close()
        self.assertEqual(capture._process.exitcode, 0)

    def test_success_waits_for_child_completion(self):
        with worker.WorkerCapture('akp03e_v2', partial(PullDevice, mode='delay')) as capture:
            start = time.monotonic()
            self.assertEqual(capture.output(CLEAR), {'applied': True})
            self.assertGreaterEqual(time.monotonic() - start, .15)

    def test_bounded_output_can_cross_previous_heartbeat_deadline(self):
        capture = worker.WorkerCapture('akp03e_v2', partial(PullDevice, mode='near_deadline'))
        capture.__enter__()
        capture._last_frame -= .35  # Output begins part-way through a healthy heartbeat window.
        results, failures = [], []
        def output():
            try:
                results.append(capture.output(CLEAR))
            except Exception as exc:
                failures.append(type(exc).__name__)
        thread = threading.Thread(target=output)
        thread.start()
        time.sleep(.04)  # Child is executing synchronous output, not producing input heartbeats.
        try:
            until = time.monotonic() + 2
            while thread.is_alive() and time.monotonic() < until:
                capture.read(.02)
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(failures, [])
            self.assertEqual(results, [{'applied': True}])
            self.assertEqual(capture.read(), [])
        finally:
            thread.join(3)
            capture.close()

    def test_next_output_waits_for_post_command_heartbeat_without_extending_grace(self):
        capture = worker.WorkerCapture('akp03e_v2', partial(PullDevice, mode='near_deadline'))
        capture.__enter__()
        capture._last_frame -= .35
        first = threading.Event()
        results, failures = [], []
        def burst():
            try:
                results.append(capture.output(CLEAR))
                first.set()
                results.append(capture.output(CLEAR))
            except Exception as exc:
                failures.append(type(exc).__name__)
        thread = threading.Thread(target=burst)
        thread.start()
        try:
            self.assertTrue(first.wait(2))
            grace = capture._output_heartbeat_until
            time.sleep(.03)  # B must wait; post-A heartbeat has not been consumed.
            self.assertEqual(capture._output_heartbeat_until, grace)
            until = time.monotonic() + 2
            while thread.is_alive() and time.monotonic() < until:
                capture.read(.02)
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(failures, [])
            self.assertEqual(results, [{'applied': True}] * 2)
        finally:
            thread.join(3)
            capture.close()

    def test_output_ack_without_following_heartbeat_has_finite_grace(self):
        capture = worker.WorkerCapture('akp03e_v2', partial(PullDevice, mode='ack_then_read_hang'))
        capture.__enter__()
        self.assertEqual(capture.output(CLEAR), {'applied': True})
        deadline = capture._output_heartbeat_until
        try:
            with self.assertRaises(worker.WorkerFailure):
                while time.monotonic() < deadline + 2:
                    capture.read(.05)
            self.assertLess(time.monotonic(), deadline + 1.5)
            self.assertFalse(capture._process.is_alive())
        finally:
            try:
                capture.close()
            except worker.WorkerFailure:
                self.assertTrue(capture._cleanup_failed)

    def test_error_timeout_missing_completion_are_terminal_without_restart(self):
        for mode in ('error', 'hang', 'bad_ack', 'bool_ack'):
            capture = worker.WorkerCapture('akp03e_v2', partial(PullDevice, mode=mode))
            capture.__enter__()
            pid = capture._process.pid
            start = time.monotonic()
            with self.assertRaises(worker.WorkerFailure):
                capture.output(CLEAR)
            self.assertLess(time.monotonic() - start, 2.5)
            with self.assertRaises(worker.WorkerFailure):
                capture.output(CLEAR)
            self.assertEqual(capture._process.pid, pid)
            self.assertFalse(capture._process.is_alive())
            try:
                capture.close()
            except worker.WorkerFailure:
                self.assertEqual(mode, 'hang')

    def test_forged_child_commands_are_terminal(self):
        for raw in (b'{"op":"raw","packet":"00"}\n', b'{"op":"clear","op":"clear"}\n',
                    b'{"op":"brightness","value":true}\n', b'x' * (wire.MAX_OUTPUT + 1)):
            with worker.WorkerCapture('akp03e_v2', PullDevice) as capture:
                try:
                    capture._output_channel.sendall(raw)
                except OSError:
                    pass
                deadline = time.monotonic() + 2
                with self.assertRaises(worker.WorkerFailure):
                    while time.monotonic() < deadline:
                        capture.read()
                self.assertFalse(capture._process.is_alive())

    def test_ack_parser_size_deadline_duplicate_and_extra_frames(self):
        for raw in (b'{"applied":true,"applied":true}\n', b'{}\n{}\n', b'x' * 129):
            a, b = socket.socketpair()
            try:
                b.sendall(raw)
                with self.assertRaises((ValueError, worker.WorkerFailure)):
                    worker._receive_json(a, 128, time.monotonic() + .1)
            finally:
                a.close()
                b.close()
        a, b = socket.socketpair()
        try:
            b.sendall(b'{')
            with self.assertRaises((OSError, worker.WorkerFailure)):
                worker._receive_json(a, 128, time.monotonic() + .05)
        finally:
            a.close()
            b.close()


class HTTPOutputTests(unittest.TestCase):
    def test_loopback_same_session_concurrent_output_and_wrong_owner(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'hub'))
        import server
        backend = Backend()
        @contextmanager
        def capture(target, model):
            with worker.WorkerCapture(model, PullDevice) as source:
                yield source
        backend.capture = capture
        service = server.surface_control.Service(backend)
        with patch.object(server, 'SURFACES', service), patch.object(server, 'DEFAULT_TOKEN', 'test-token'):
            http = server.ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
            thread = threading.Thread(target=http.serve_forever, daemon=True)
            thread.start()
            c = SurfaceClient(f'http://127.0.0.1:{http.server_port}', 'test-token')
            response = None
            try:
                token = c.claim(TARGET, 'akp03e_v2')
                with self.assertRaises(SurfaceError):
                    c.fork().output(token, CLEAR)
                response = c.stream(token)
                out = c.fork()
                self.assertEqual(out.output(token, CLEAR), {'applied': True})
                from tests.common.test_control_surface_output import jpeg
                self.assertEqual(out.output(token, {'op': 'images', 'images': {
                    str(n): jpeg(4096) for n in range(1, 7)}}), {'applied': True})
                wrong = SurfaceClient(c.origin, 'test-token')
                with self.assertRaises(SurfaceError):
                    wrong.output(token, CLEAR)
                with self.assertRaises(SurfaceError):
                    c.output(token, CLEAR)  # Stream client itself is busy, use the fork.
                out.release(token)
                with self.assertRaises(SurfaceError):
                    out.output(token, CLEAR)
            finally:
                if response:
                    response.close()
                deadline = time.monotonic() + 3
                while service.lease and time.monotonic() < deadline:
                    time.sleep(.01)
                http.shutdown()
                http.server_close()
                thread.join(2)
            self.assertIsNone(service.lease)
            self.assertIsNone(service.failure)

    def test_http_output_body_bound_and_duplicate_json(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'hub'))
        import server
        for raw in (b' ' * (wire.MAX_OUTPUT + 1), b'{"lease":1,"lease":2}'):
            h = Mock(path='/v1/control-surfaces/output', headers={'Content-Length': str(len(raw))},
                     rfile=io.BytesIO(raw))
            with self.assertRaises(ValueError):
                server.Handler._read_body(h)


if __name__ == '__main__':
    unittest.main()
