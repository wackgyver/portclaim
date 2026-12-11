"""CS/1 fake-only client/receiver tests; no device access or input injection."""
from collections import deque
import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib import error, request

from client.common import control_surface as client
from client.common import control_surface_receiver as receiver
from proto import control_surface as wire

TARGET = {'connection_id': '6-1', 'generation': 'a' * 64}
LEASE = 'b' * 64


def snapshot(*, available=True, qualified=True, model='n3', schema=1, capture_available=False):
    vid, pid = wire.model_spec(model)['usb_ids'][0]
    refs = {'sdk_revision': wire.SDK_REVISION} if schema == 1 else {'sdk_revisions': dict(wire.SDK_REVISIONS)}
    return {'schema': schema, **refs, 'available': available,
            'reason': 'Fake qualification only', 'busy': False, 'devices': [
                {**TARGET, 'model': model, 'vid': f'{vid:04x}', 'pid': f'{pid:04x}',
                 'usb_revision': '0100', 'product': 'Fake surface', 'qualified': qualified,
                 **({'capture_available': capture_available} if schema == 3 else {})}]}


class Response(io.BytesIO):
    status = 200

    def __init__(self, raw, content_type='application/json'):
        super().__init__(raw)
        self.headers = {'Content-Type': content_type}


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.client = client.SurfaceClient('http://hub.test:27180', 'private-token')
        self.opener = self.client._opener = Mock()

    def reply(self, value):
        self.opener.open.return_value = Response(json.dumps(value).encode())

    def test_inert_and_session_preserved_by_receiver_owned_client(self):
        with patch.object(request.OpenerDirector, 'open') as opened:
            original = client.SurfaceClient('http://hub.test', 'private-token')
            r = receiver.Receiver(original, TARGET, wire.default_profile())
        opened.assert_not_called()
        self.assertIsNot(r.client, original)
        self.assertIsNot(r.client._opener, original._opener)
        self.assertEqual(r.client.session, original.session)
        self.assertEqual(r.status(), ('idle', 0))

    def test_origins_tokens_and_sessions_are_strict_and_sanitized(self):
        for hub in ('http://u:private@host', 'http://host/?private', 'http://host/#private',
                    'http://host/path', 'file:///private', 'http://host\\private', 'http://host:0',
                    'http://host\x7f', 'http://host\ud800'):
            with self.subTest(hub=hub), self.assertRaises(client.SurfaceError) as caught:
                client.SurfaceClient(hub, 'token')
            self.assertNotIn('private', str(caught.exception))
        for token in ('', 'secret\n', 'secret\x7f', 'x' * 4097):
            with self.assertRaises(client.SurfaceError):
                client.SurfaceClient('http://host', token)
        with self.assertRaises(ValueError):
            client.SurfaceClient('http://host', 'token', session='bad')

    def test_proxy_disabled_and_redirect_refused(self):
        with patch.dict('os.environ', {'http_proxy': 'http://private.proxy:1'}):
            c = client.SurfaceClient('http://hub.test', 'token')
        self.assertIsInstance(c._opener, client._Transport)
        # Direct HTTPConnection transport never invokes urllib proxy/redirect handlers.
        self.assertFalse(hasattr(c._opener, 'handlers'))

    def test_all_operations_have_auth_session_and_exact_paths_bodies(self):
        self.reply(snapshot())
        self.client.snapshot()
        self.reply({'lease': LEASE, 'expires_in': 10, 'model': 'n3'})
        self.assertEqual(self.client.claim(TARGET, 'n3'), LEASE)
        self.reply({'released': True})
        self.assertEqual(self.client.release(LEASE), {'released': True})
        self.opener.open.return_value = Response(b'', wire.CONTENT_TYPE)
        self.client.stream(LEASE).close()
        reqs = [call.args[0] for call in self.opener.open.call_args_list]
        self.assertEqual([r.full_url for r in reqs], ['http://hub.test:27180/v1/control-surfaces' + path
                                                    for path in ('', '/claim', '/release', '/stream')])
        for req in reqs:
            headers = {key.lower(): value for key, value in req.header_items()}
            self.assertEqual(headers['x-usb-loom-token'], 'private-token')
            self.assertEqual(headers[wire.SESSION_HEADER.lower()], self.client.session)
            self.assertNotIn('private-token', req.full_url)
            self.assertNotIn(LEASE, req.full_url)
        self.assertEqual(json.loads(reqs[1].data), {'target': TARGET, 'model': 'n3'})
        self.assertEqual(json.loads(reqs[2].data), {'lease': LEASE})
        self.assertEqual(dict((k.lower(), v) for k, v in reqs[3].header_items())[wire.LEASE_HEADER.lower()], LEASE)

    def test_response_faults_are_bounded_sanitized_and_not_retried(self):
        for raw in (b'x' * (client.MAX_RESPONSE + 1), b'{"schema":1,"schema":1}', b'private-token',
                    b'[' * 2000):
            self.opener.reset_mock()
            self.opener.open.return_value = Response(raw)
            with self.assertRaises(client.SurfaceError) as caught:
                self.client.snapshot()
            self.assertNotIn('private-token', str(caught.exception))
            self.opener.open.assert_called_once()
        self.opener.open.side_effect = error.HTTPError('http://private', 409, 'private-token', {}, io.BytesIO())
        with self.assertRaises(client.SurfaceError) as caught:
            self.client.claim(TARGET, 'n3')
        self.assertNotIn('private-token', str(caught.exception))

    def test_direct_transport_statuses_keep_safe_operator_guidance(self):
        for code, message in ((401, 'authorization'), (404, 'update'), (409, 'busy'),
                              (503, 'enabled'), (302, 'redirect')):
            response = Response(b'private-token')
            response.status = code
            self.opener.open.return_value = response
            with self.subTest(code=code), self.assertRaisesRegex(client.SurfaceError, message) as caught:
                self.client.snapshot()
            self.assertTrue(response.closed)
            self.assertNotIn('private-token', str(caught.exception))

    def test_connection_constructor_failure_clears_owned_operation(self):
        c = client.SurfaceClient('http://127.0.0.1:9', 'fixture')
        with patch.object(client, '_Connection', side_effect=ValueError('private-token')):
            with self.assertRaises(client.SurfaceError) as caught:
                c.snapshot()
        self.assertIsNone(c._opener.active)
        self.assertNotIn('private-token', str(caught.exception))

    def test_strict_schema_for_snapshot_claim_release_and_stream(self):
        base = snapshot()
        mutations = [dict(base, unknown=True), dict(base, schema=True), dict(base, available=1),
                     dict(base, sdk_revision='old'), dict(base, devices=base['devices'] * 2)]
        for key, value in [('qualified', 1), ('generation', 'bad'), ('model', 'n1'),
                           ('product', 'unsafe\n'), ('vid', 'xxxx')]:
            bad = copy.deepcopy(base)
            bad['devices'][0][key] = value
            mutations.append(bad)
        for bad in mutations:
            with self.subTest(bad=bad), self.assertRaises(client.SurfaceError):
                client.validate_snapshot(bad)
        for result in ({'lease': LEASE}, {'lease': LEASE, 'expires_in': True, 'model': 'n3'},
                       {'lease': LEASE, 'expires_in': 10, 'model': 'n1'}):
            self.reply(result)
            with self.assertRaises(client.SurfaceError):
                self.client.claim(TARGET, 'n3')
        self.reply({'released': 1})
        with self.assertRaises(client.SurfaceError):
            self.client.release(LEASE)
        self.opener.open.return_value = bad = Response(b'', 'text/html')
        with self.assertRaises(client.SurfaceError):
            self.client.stream(LEASE)
        self.assertTrue(bad.closed)

    def test_multi_sdk_inventory_pins_and_legacy_boundary(self):
        for model in wire.MODELS:
            value = snapshot(model=model, schema=2)
            self.assertEqual(client.validate_snapshot(value), value)
        legacy = snapshot()
        self.assertEqual(client.validate_snapshot(legacy), legacy)
        new = snapshot(model='akp03e_v2', schema=2)
        with self.assertRaises(client.SurfaceError):
            client.validate_snapshot(snapshot(model='akp03e_v2'))
        bad = [dict(new, schema=True), dict(new, schema=3), dict(new, sdk_revision=wire.SDK_REVISION)]
        for refs in (None, [], {}, {'streamdock': wire.SDK_REVISION},
                     dict(wire.SDK_REVISIONS, ajazz_akp03e='unreviewed'),
                     dict(wire.SDK_REVISIONS, other='unreviewed')):
            bad.append(dict(new, sdk_revisions=refs))
        for value in bad:
            with self.subTest(value=value), self.assertRaises(client.SurfaceError):
                client.validate_snapshot(value)
        with self.assertRaises(client.SurfaceError):
            client.verify_target(new, TARGET, 'n3')
        with self.assertRaises(client.SurfaceError):
            client.verify_target(snapshot(model='akp03e_v2', schema=2, qualified=False), TARGET, 'akp03e_v2')
        self.assertEqual(client.verify_target(new, TARGET, 'akp03e_v2')['model'], 'akp03e_v2')

    def test_preview_schema3_is_explicit_model_scoped_and_not_qualification(self):
        value = snapshot(model='akp03e_v2', schema=3, qualified=False, capture_available=True)
        self.assertEqual(client.validate_snapshot(value), value)
        row = client.verify_target(value, TARGET, 'akp03e_v2')
        self.assertIs(row['qualified'], False)
        for bad in (snapshot(model='akp03e_v2', schema=3, qualified=False),
                    dict(value, available=False), dict(value, busy=True)):
            with self.assertRaises(client.SurfaceError):
                client.verify_target(bad, TARGET, 'akp03e_v2')
        for flag in (1, 'true', None):
            with self.assertRaises(client.SurfaceError):
                client.validate_snapshot(snapshot(model='akp03e_v2', schema=3,
                                                  qualified=False, capture_available=flag))
        with self.assertRaises(client.SurfaceError):
            client.validate_snapshot(snapshot(model='n3', schema=3, qualified=False, capture_available=True))
        for schema in (1, 2):
            legacy = snapshot(schema=schema, qualified=False)
            legacy['devices'][0]['capture_available'] = True
            with self.assertRaises(client.SurfaceError):
                client.validate_snapshot(legacy)

    def test_response_type_encoding_length_and_deadline(self):
        for headers in ({'Content-Type': 'text/html'},
                        {'Content-Type': 'application/json', 'Content-Encoding': 'gzip'},
                        {'Content-Type': 'application/json', 'Content-Length': '9999999'},
                        {'Content-Type': 'application/json', 'Content-Length': '800'},
                        {'Content-Type': 'application/json', 'Content-Length': '-1'}):
            response = Response(json.dumps(snapshot()).encode())
            response.headers = headers
            self.opener.open.return_value = response
            with self.assertRaises(client.SurfaceError):
                self.client.snapshot()
            self.assertTrue(response.closed)
        self.reply(snapshot())
        with patch.object(client.time, 'monotonic', side_effect=[0, 7]):
            with self.assertRaises(client.SurfaceError):
                self.client.snapshot()

    def test_profiles_explicit_bounded_atomic_and_no_arbitrary_actions(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'profile.json'
            p = wire.default_profile('n4pro')
            client.save_profile(p, path)
            self.assertEqual(client.load_profile(path), p)
            before = path.read_bytes()
            with patch.object(client.os, 'replace', side_effect=OSError('private')):
                with self.assertRaises(client.SurfaceError):
                    client.save_profile(p, path)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(list(Path(directory).iterdir()), [path])
            for raw in (b' ' * (wire.MAX_PROFILE + 1), b'{"schema":1,"schema":1}',
                        before.replace(b'"none"', b'"shell:unsafe"')):
                path.write_bytes(raw)
                with self.assertRaises(client.SurfaceError):
                    client.load_profile(path)
        self.opener.open.assert_not_called()


class LoopbackTests(unittest.TestCase):
    def test_real_http_fake_endpoint_contract_and_redirect_never_followed(self):
        calls, mode = [], ['normal']
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def reply(self, value, content_type='application/json'):
                raw = json.dumps(value).encode() if isinstance(value, dict) else value
                self.send_response(200)
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                calls.append((self.path, dict(self.headers), None))
                if mode[0] == 'redirect':
                    self.send_response(302)
                    self.send_header('Location', '/never-forward-token')
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                elif self.path.endswith('/stream'):
                    self.reply(wire.encode('n3', 1, 0), wire.CONTENT_TYPE)
                else:
                    self.reply(snapshot())

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                calls.append((self.path, dict(self.headers), body))
                self.reply({'lease': LEASE, 'expires_in': 10, 'model': body['model']}
                           if self.path.endswith('/claim') else {'released': True})

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            c = client.SurfaceClient(f'http://127.0.0.1:{server.server_port}', 'fake-token')
            self.assertEqual(c.snapshot(), snapshot())
            lease = c.claim(TARGET, 'n3')
            with c.stream(lease) as response:
                self.assertIsNone(wire.Guard('n3').accept(response.read()))
            self.assertEqual(c.release(lease), {'released': True})
            self.assertEqual(calls[1][2], {'target': TARGET, 'model': 'n3'})
            self.assertEqual(calls[3][2], {'lease': LEASE})
            for _, headers, _ in calls:
                headers = {key.lower(): value for key, value in headers.items()}
                self.assertEqual(headers['x-usb-loom-token'], 'fake-token')
                self.assertEqual(headers[wire.SESSION_HEADER.lower()], c.session)
            mode[0] = 'redirect'
            with self.assertRaises(client.SurfaceError):
                c.snapshot()
            self.assertEqual(len(calls), 5)
            self.assertFalse(any(path == '/never-forward-token' for path, _, _ in calls))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(2)


class DeadlineTests(unittest.TestCase):
    def serve(self, handler):
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=.02), daemon=True)
        thread.start()
        def cleanup():
            server.shutdown()
            server.server_close()
            thread.join(1)
        self.addCleanup(cleanup)
        return client.SurfaceClient(f'http://127.0.0.1:{server.server_port}', 'fake-private-token')

    def test_slow_headers_and_json_body_have_overall_deadline(self):
        mode, requests = ['headers'], []
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass
            def do_GET(self):
                requests.append(self.path)
                head = (b'HTTP/1.1 200 OK\r\nX-Drip: ' if mode[0] == 'headers' else
                        b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 1000\r\n\r\n')
                try:
                    self.connection.sendall(head)
                    for _ in range(100):
                        self.connection.sendall(b' ')
                        time.sleep(.02)  # Always below the inactivity timeout.
                except OSError:
                    pass
        c = self.serve(Handler)
        for phase in ('headers', 'body'):
            mode[0] = phase
            before = time.monotonic()
            with patch.object(client, 'JSON_DEADLINE', .15):
                with self.assertRaises(client.SurfaceError) as caught:
                    c.snapshot()
            self.assertLess(time.monotonic() - before, .7)
            self.assertNotIn('fake-private-token', str(caught.exception))
            self.assertIsNone(c._opener.active)
        self.assertEqual(len(requests), 2)  # No automatic retries.

    def test_chunked_response_rejected_before_any_chunk_size_read(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass
            def do_GET(self):
                mime = wire.CONTENT_TYPE if self.path.endswith('/stream') else 'application/json'
                self.send_response(200)
                self.send_header('Content-Type', mime)
                self.send_header('Transfer-Encoding', 'chunked')
                self.end_headers()
                try:
                    for _ in range(30):
                        self.connection.sendall(b'f')  # Never completes a chunk-size line.
                        time.sleep(.02)
                except OSError:
                    pass
        c = self.serve(Handler)
        for operation in (c.snapshot, lambda: c.stream(LEASE)):
            before = time.monotonic()
            with self.assertRaises(client.SurfaceError):
                operation()
            self.assertLess(time.monotonic() - before, .5)

    def test_blocked_stream_read_is_cancelled_by_receiver_stop(self):
        streaming, release = threading.Event(), threading.Event()
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass
            def reply(self, value):
                raw = json.dumps(value).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            def do_GET(self):
                if not self.path.endswith('/stream'):
                    self.reply(snapshot())
                    return
                self.send_response(200)
                self.send_header('Content-Type', wire.CONTENT_TYPE)
                self.end_headers()
                self.wfile.write(wire.encode('n3', 1, int(time.monotonic() * 1000)))
                self.wfile.flush()
                streaming.set()
                release.wait(2)
            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                self.reply({'released': True} if self.path.endswith('/release') else
                           {'lease': LEASE, 'expires_in': 10, 'model': 'n3'})
        c = self.serve(Handler)
        factory = Mock()
        r = receiver.Receiver(c, TARGET, wire.default_profile(), sink_factory=factory)
        r.start()
        try:
            self.assertTrue(streaming.wait(1))
            before = time.monotonic()
            r.stop()
            r.thread.join(.7)
            self.assertFalse(r.thread.is_alive())
            self.assertLess(time.monotonic() - before, .7)
            factory.assert_not_called()
            self.assertEqual(r.status()[0], 'stopped')
        finally:
            release.set()
            r.stop()
            r.thread.join(2)

    def test_stream_open_and_read_watchdogs(self):
        mode, release = ['headers'], threading.Event()
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass
            def do_GET(self):
                if mode[0] == 'headers':
                    try:
                        self.connection.sendall(b'HTTP/1.1 200 OK\r\nX-Drip: ')
                        for _ in range(100):
                            self.connection.sendall(b'x')
                            time.sleep(.02)
                    except OSError:
                        pass
                else:
                    self.send_response(200)
                    self.send_header('Content-Type', wire.CONTENT_TYPE)
                    self.end_headers()
                    release.wait(2)
        c = self.serve(Handler)
        with patch.object(client, 'STREAM_OPEN_DEADLINE', .15):
            before = time.monotonic()
            with self.assertRaises(client.SurfaceError):
                c.stream(LEASE)
            self.assertLess(time.monotonic() - before, .7)
        mode[0] = 'body'
        try:
            with c.stream(LEASE) as response, patch.object(client, 'STREAM_READ_DEADLINE', .15):
                before = time.monotonic()
                with self.assertRaises((client.SurfaceError, OSError)):
                    response.read1(100)
                self.assertLess(time.monotonic() - before, .7)
        finally:
            release.set()

    def test_stream_deadline_when_shutdown_does_not_wake_native_read(self):
        release = threading.Event()
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass
            def do_GET(self):
                self.send_response(200)
                self.send_header('Content-Type', wire.CONTENT_TYPE)
                self.end_headers()
                release.wait(2)
        c = self.serve(Handler)
        def cancel_without_wake(operation):
            operation.cancelled.set()
            if operation.timer is not None:
                operation.timer.cancel()
            # Model a platform where shutdown/close do not wake the pending
            # readiness wait. Response cleanup still closes the actual socket.
        try:
            with patch.object(client._Operation, '_cancel_locked', cancel_without_wake), \
                    patch.object(client, 'STREAM_READ_DEADLINE', .15):
                with c.stream(LEASE) as response:
                    before = time.monotonic()
                    with self.assertRaises((client.SurfaceError, OSError)):
                        response.read1(100)
                    self.assertLess(time.monotonic() - before, .7)
                    self.assertTrue(response._operation.cancelled.is_set())
        finally:
            release.set()

    def test_native_resolution_deadline_returns_without_late_connect(self):
        entered, go, finished = threading.Event(), threading.Event(), threading.Event()
        def delayed(*args, **kwargs):
            entered.set()
            try:
                go.wait(2)
                return [(client.socket.AF_INET, client.socket.SOCK_STREAM, 6, '', ('127.0.0.1', 9))]
            finally:
                finished.set()
        with patch.object(client.socket, 'getaddrinfo', side_effect=delayed), \
                patch.object(client.socket.socket, 'connect') as connect, \
                patch.object(client, 'JSON_DEADLINE', .1):
            c = client.SurfaceClient('http://never-resolve.invalid', 'fake-private-token')
            try:
                before = time.monotonic()
                with self.assertRaises(client.SurfaceError):
                    c.snapshot()
                self.assertTrue(entered.is_set())
                self.assertLess(time.monotonic() - before, .5)
                go.set()
                self.assertTrue(finished.wait(1))
                connect.assert_not_called()
            finally:
                go.set()
                finished.wait(1)

    def test_cancelled_native_resolution_never_connects_and_helpers_are_capped(self):
        entered, go, done = threading.Event(), threading.Event(), threading.Event()
        failures = []
        def delayed(*args, **kwargs):
            entered.set()
            try:
                go.wait(2)
                return [(client.socket.AF_INET, client.socket.SOCK_STREAM, 6, '', ('127.0.0.1', 9))]
            finally:
                done.set()
        def inspect(c):
            try:
                c.snapshot()
            except client.SurfaceError as exc:
                failures.append(str(exc))
        capacity = threading.BoundedSemaphore(1)
        with patch.object(client, '_RESOLVERS', capacity), \
                patch.object(client.socket, 'getaddrinfo', side_effect=delayed) as dns, \
                patch.object(client.socket.socket, 'connect') as connect:
            c = client.SurfaceClient('http://never-resolve.invalid', 'fake-private-token')
            worker = threading.Thread(target=inspect, args=(c,), daemon=True)
            worker.start()
            try:
                self.assertTrue(entered.wait(1))
                c.cancel()
                worker.join(.5)
                self.assertFalse(worker.is_alive())
                other = client.SurfaceClient('http://never-resolve.invalid', 'fake-private-token')
                with self.assertRaises(client.SurfaceError) as caught:
                    other.snapshot()
                self.assertIn('capacity', str(caught.exception))
                self.assertEqual(dns.call_count, 1)
                with self.assertRaises(client.SurfaceError):
                    c.claim(TARGET, 'n3')  # Stop is terminal, even after a late DNS result.
                go.set()
                self.assertTrue(done.wait(1))
                connect.assert_not_called()
                self.assertEqual(len(failures), 1)
                self.assertNotIn('fake-private-token', failures[0])
            finally:
                go.set()
                worker.join(2)
                done.wait(1)


class NativeReadDeadlineTests(unittest.TestCase):
    """Deterministic socket-timeout fallback when shutdown/timers cannot wake I/O."""
    def setUp(self):
        self.now = 100.0
        self.enterContext(patch.object(client.time, 'monotonic', side_effect=lambda: self.now))
        # No timer callback runs. Correctness cannot depend on thread scheduling
        # or on Windows waking a pending select when another thread shuts down.
        self.enterContext(patch.object(client.threading, 'Timer'))

    def response(self):
        operation = client._Operation(6)
        sock = Mock()
        timeout = [6.0]
        sock.settimeout.side_effect = lambda value: timeout.__setitem__(0, value)
        sock.gettimeout.side_effect = lambda: timeout[0]
        operation.adopt(sock)
        raw, transport = Mock(status=200, headers={}), Mock()
        raw.isclosed.return_value = False
        # HTTPConnection may give up its socket for a close-delimited response.
        response = client._Response(raw, Mock(sock=None), operation, transport)
        self.addCleanup(response.close)
        return response, raw, operation, sock

    def test_stream_read_sets_native_timeout_before_io_and_timeout_is_terminal(self):
        for method in ('read', 'read1'):
            with self.subTest(method=method):
                response, raw, operation, sock = self.response()
                response.stream_mode()
                def timed_out(amount):
                    self.assertGreater(sock.gettimeout(), 0)
                    self.assertLessEqual(sock.gettimeout(), .15 + 1e-9)
                    raise TimeoutError('synthetic native timeout')
                getattr(raw, method).side_effect = timed_out
                with patch.object(client, 'STREAM_READ_DEADLINE', .15):
                    with self.assertRaises(OSError):
                        getattr(response, method)(100)
                    self.assertTrue(operation.cancelled.is_set())
                    with self.assertRaises(client.SurfaceError):
                        getattr(response, method)(100)
                getattr(raw, method).assert_called_once_with(100)
                sock.shutdown.assert_called()

    def test_json_reads_consume_remaining_absolute_budget_without_renewal(self):
        response, raw, operation, sock = self.response()
        raw.read1.return_value = b'fragment'
        deadline = operation.deadline
        for now, remaining in ((102.0, 4.0), (105.0, 1.0)):
            self.now = now
            self.assertEqual(response.read1(100), b'fragment')
            self.assertEqual(sock.gettimeout(), remaining)
            self.assertEqual(operation.deadline, deadline)
        self.now = 106.0
        with self.assertRaises(client.SurfaceError):
            response.read1(100)
        self.assertEqual(raw.read1.call_count, 2)

    def test_timeout_targets_adopted_tls_socket_not_detached_predecessor(self):
        response, raw, operation, original = self.response()
        tls = Mock()
        operation.adopt(tls)
        response.stream_mode()
        raw.read1.return_value = b'frame'
        with patch.object(client, 'STREAM_READ_DEADLINE', .5):
            self.assertEqual(response.read1(100), b'frame')
        original.settimeout.assert_not_called()
        tls.settimeout.assert_called_once_with(.5)
        self.assertFalse(operation.cancelled.is_set())
        self.assertIsNone(operation.deadline)

    def test_timeout_setup_failure_refuses_io_and_remains_terminal(self):
        response, raw, operation, sock = self.response()
        sock.settimeout.side_effect = OSError('synthetic-private-native-detail')
        response.stream_mode()
        with self.assertRaises(client.SurfaceError) as caught:
            response.read1(100)
        self.assertNotIn('synthetic-private', str(caught.exception))
        self.assertTrue(operation.cancelled.is_set())
        raw.read1.assert_not_called()

    def test_consumed_response_eof_does_not_reconfigure_closed_socket(self):
        response, raw, operation, sock = self.response()
        raw.isclosed.return_value = True
        raw.read1.return_value = b''
        sock.settimeout.side_effect = OSError('socket already closed at EOF')
        self.assertEqual(response.read1(100), b'')
        sock.settimeout.assert_not_called()
        self.assertFalse(operation.cancelled.is_set())
        operation.cancel()
        with self.assertRaises(client.SurfaceError):
            response.read1(100)
        raw.read1.assert_called_once_with(100)

    def test_non_timeout_read_failure_is_also_terminal(self):
        response, raw, operation, sock = self.response()
        response.stream_mode()
        raw.read1.side_effect = OSError('synthetic read failure')
        with self.assertRaises(OSError):
            response.read1(100)
        self.assertTrue(operation.cancelled.is_set())
        with self.assertRaises(client.SurfaceError):
            response.read1(100)
        raw.read1.assert_called_once_with(100)


class ReceiverTests(unittest.TestCase):
    def make(self, *, observe=True, model='n3', count=1):
        fake = Mock()
        fake.snapshot.return_value = snapshot(model=model)
        fake.claim.return_value = LEASE
        fake.release.return_value = {'released': True}
        profile = wire.default_profile(model)
        profile['bindings']['knob_1.right'] = 'volume_up'
        sink, factory = Mock(), Mock()
        factory.return_value = sink
        r = receiver.Receiver(fake, TARGET, profile, observe_only=observe, sink_factory=factory)
        now = int(time.monotonic() * 1000)
        event = {'kind': 'rotate', 'control': 'knob_1', 'delta': 1}
        fake.stream.return_value = io.BytesIO(wire.encode(model, 1, now) + b''.join(
            wire.encode(model, n + 2, now, event) for n in range(count)))
        return r, fake, profile, sink, factory

    def run_receiver(self, r):
        r.start()
        r.thread.join(2)
        self.assertFalse(r.thread.is_alive())

    def test_observer_never_constructs_sink_and_is_one_shot(self):
        r, fake, _, sink, factory = self.make()
        self.run_receiver(r)
        factory.assert_not_called()
        sink.tap.assert_not_called()
        fake.claim.assert_called_once_with(TARGET, 'n3')
        fake.release.assert_called_once_with(LEASE)
        self.assertEqual(len(r.drain()), 1)
        self.assertEqual(r.drain(), [])
        with self.assertRaises(RuntimeError):
            r.start()

    def test_explicit_action_profile_is_copied_and_sink_closed(self):
        r, fake, profile, sink, factory = self.make(observe=False)
        profile['bindings']['knob_1.right'] = 'mute'
        self.run_receiver(r)
        factory.assert_called_once()
        sink.tap.assert_called_once_with('volume_up')
        sink.close.assert_called_once()
        self.assertIsNone(r.sink)

    def test_snapshot_checked_again_before_claim_with_exact_identity_model_and_qualification(self):
        for replacement in (snapshot(available=False), snapshot(qualified=False), snapshot(model='n1'),
                            dict(snapshot(), busy=True)):
            r, fake, _, _, factory = self.make(observe=False)
            fake.snapshot.return_value = replacement
            self.run_receiver(r)
            fake.claim.assert_not_called()
            factory.assert_not_called()
        r, fake, _, _, factory = self.make()
        fake.snapshot.return_value['devices'][0]['generation'] = 'c' * 64
        self.run_receiver(r)
        fake.claim.assert_not_called()

    def test_wire_faults_never_inject_and_do_release(self):
        now = int(time.monotonic() * 1000)
        heartbeat = wire.encode('n3', 1, now)
        event = {'kind': 'rotate', 'control': 'knob_1', 'delta': 1}
        faults = [b'x' * (wire.MAX_LINE + 1), heartbeat + wire.encode('n3', 3, now, event),
                  heartbeat + heartbeat, heartbeat + wire.encode('n1', 2, now, event),
                  heartbeat + wire.encode('n3', 2, now - 1, event),
                  heartbeat + wire.encode('n3', 2, now + 2000, event),
                  wire.encode('n3', 1, now, event), b'{"schema":1,"schema":1}\n']
        for raw in faults:
            r, fake, _, sink, factory = self.make(observe=False)
            fake.stream.return_value = io.BytesIO(raw)
            self.run_receiver(r)
            factory.assert_not_called()
            fake.release.assert_called_once()
            self.assertIn('error', r.status()[0])

    def test_action_rate_and_event_queue_overflow_fail_closed(self):
        r, fake, _, sink, _ = self.make(observe=False, count=41)
        self.run_receiver(r)
        self.assertEqual(sink.tap.call_count, 40)
        self.assertIn('rate limit', r.status()[0])
        r, fake, _, sink, factory = self.make(count=101)
        self.run_receiver(r)
        self.assertEqual(len(r.drain()), 100)
        self.assertIn('overflow', r.status()[0])
        factory.assert_not_called()
        with self.assertRaises(client.SurfaceError):
            receiver._rate(deque([0] * 120), 0, receiver.EVENT_RATE)

    def test_partial_frame_timeout(self):
        clock = [0]
        response = Mock()
        def read(_):
            clock[0] += 1.1
            return b'x'
        response.read1.side_effect = read
        with self.assertRaises(client.SurfaceError):
            list(receiver.frames(response, threading.Event(), lambda: clock[0]))

    def test_stop_shutdown_does_not_wait_for_claim_or_allow_late_sink(self):
        r, fake, _, sink, factory = self.make(observe=False)
        entered, go = threading.Event(), threading.Event()
        def claim(*_):
            entered.set()
            self.assertTrue(go.wait(2))
            return LEASE
        fake.claim.side_effect = claim
        r.start()
        self.assertTrue(entered.wait(1))
        try:
            self.assertTrue(receiver.shutdown_all(.2))
            factory.assert_not_called()
        finally:
            go.set()
            r.thread.join(2)
        fake.stream.assert_not_called()
        fake.release.assert_called_once()
        self.assertEqual(r.status()[0], 'stopped')

    def test_shutdown_closes_local_sink_while_release_blocked(self):
        r, fake, _, sink, _ = self.make(observe=False)
        entered, go = threading.Event(), threading.Event()
        def release(_):
            entered.set()
            self.assertTrue(go.wait(2))
            return {'released': True}
        fake.release.side_effect = release
        r.start()
        self.assertTrue(entered.wait(1))
        try:
            self.assertIn(r, receiver._ACTIVE)
            self.assertTrue(receiver.shutdown_all(.2))
            sink.close.assert_called_once()
        finally:
            go.set()
            r.thread.join(2)

    def test_unknown_release_and_claim_are_honest_not_retried(self):
        for outcome in (False, OSError('private-token')):
            r, fake, _, _, _ = self.make()
            if outcome is False:
                fake.release.return_value = {'released': False}
            else:
                fake.release.side_effect = outcome
            self.run_receiver(r)
            self.assertIn('release unconfirmed', r.status()[0])
            self.assertNotIn('private-token', r.status()[0])
            fake.release.assert_called_once()
            fake.claim.assert_called_once()
        r, fake, _, _, factory = self.make(observe=False)
        fake.claim.side_effect = OSError('private-token')
        self.run_receiver(r)
        self.assertIn('Claim outcome unknown', r.status()[0])
        factory.assert_not_called()
        fake.claim.assert_called_once()

    def test_shutdown_budget_bounds_a_defective_sink_close(self):
        r, _, _, sink, _ = self.make(observe=False)
        entered, go, finished = threading.Event(), threading.Event(), threading.Event()
        def close():
            entered.set()
            try:
                go.wait(2)
            finally:
                finished.set()
        sink.close.side_effect = close
        r.sink = sink
        with receiver._ACTIVE_LOCK:
            receiver._ACTIVE.add(r)
        try:
            before = time.monotonic()
            self.assertFalse(receiver.shutdown_all(.05))
            self.assertLess(time.monotonic() - before, .5)
            self.assertTrue(entered.is_set())
            self.assertTrue(r.stop_event.is_set())
            self.assertTrue(r.cleanup_failed)
        finally:
            go.set()
            finished.wait(1)
            with receiver._ACTIVE_LOCK:
                receiver._ACTIVE.discard(r)

    def test_mapped_gate_blocks_starting_draining_and_failed_instances(self):
        old, fake, _, sink, _ = self.make(observe=False)
        entered, go = threading.Event(), threading.Event()
        def close():
            entered.set()
            self.assertTrue(go.wait(2))
            raise OSError('private cleanup failure')
        sink.close.side_effect = close
        old.start()
        self.assertTrue(entered.wait(1))
        try:
            self.assertIn('draining', receiver.mapped_action_block_reason())
            for _ in range(2):
                fresh, fresh_client, _, _, factory = self.make(observe=False)
                with self.assertRaises(client.SurfaceError):
                    fresh.start()
                fresh_client.snapshot.assert_not_called()
                fresh_client.claim.assert_not_called()
                factory.assert_not_called()
            go.set()
            old.thread.join(2)
            self.assertTrue(old.cleanup_failed)
            old.stop()  # Stop/restart/editor replacement is not an evidence reset.
            self.assertIn('unconfirmed', receiver.mapped_action_block_reason())
            fresh, fresh_client, _, _, factory = self.make(observe=False)
            with self.assertRaises(client.SurfaceError):
                fresh.start()
            fresh_client.claim.assert_not_called()
            observer, _, _, _, factory = self.make(observe=True)
            self.run_receiver(observer)
            factory.assert_not_called()
        finally:
            go.set()
            old.thread.join(2)
            with receiver._ACTIVE_LOCK:
                receiver._ACTIVE.discard(old)  # Test fixture isolation only; no production reset API.

    def test_shutdown_reservation_covers_late_cleanup_failure_after_receiver_finishes(self):
        r, fake, _, _, _ = self.make(observe=False)
        release_entered, release_go = threading.Event(), threading.Event()
        cleanup_entered, cleanup_go = threading.Event(), threading.Event()
        original_close = r._close_local
        calls = []
        def close(timeout=3):
            calls.append(True)
            if len(calls) == 1:
                return original_close(timeout)
            cleanup_entered.set()
            cleanup_go.wait(2)
            r.cleanup_failed = True  # Delayed failure report from shutdown cleanup.
            return False
        def release(_):
            release_entered.set()
            release_go.wait(2)
            return {'released': True}
        r._close_local = close
        fake.release.side_effect = release
        r.start()
        self.assertTrue(release_entered.wait(1))
        outcomes = []
        barrier = threading.Thread(target=lambda: outcomes.append(receiver.shutdown_all(1)), daemon=True)
        barrier.start()
        try:
            self.assertTrue(cleanup_entered.wait(1))
            release_go.set()
            r.thread.join(1)
            self.assertFalse(r.thread.is_alive())
            self.assertIn(r, receiver._ACTIVE)
            new, new_client, _, _, factory = self.make(observe=False)
            with self.assertRaises(client.SurfaceError):
                new.start()
            new_client.claim.assert_not_called()
            factory.assert_not_called()
            cleanup_go.set()
            barrier.join(1)
            self.assertEqual(outcomes, [False])
            self.assertIn('unconfirmed', receiver.mapped_action_block_reason())
        finally:
            release_go.set()
            cleanup_go.set()
            r.thread.join(2)
            barrier.join(2)
            with receiver._ACTIVE_LOCK:
                receiver._ACTIVE.discard(r)

    def test_mapped_gate_registration_is_atomic_before_thread_starts(self):
        first, _, _, _, _ = self.make(observe=False)
        second, fake, _, _, factory = self.make(observe=False)
        with patch.object(receiver.threading.Thread, 'start'):
            first.start()
            try:
                with self.assertRaises(client.SurfaceError):
                    second.start()
                fake.claim.assert_not_called()
                factory.assert_not_called()
            finally:
                with receiver._ACTIVE_LOCK:
                    receiver._ACTIVE.discard(first)

    def test_cleanup_failure_retained_after_editor_disappears(self):
        r, _, _, sink, _ = self.make(observe=False)
        sink.close.side_effect = OSError('private')
        self.run_receiver(r)
        try:
            self.assertIn(r, receiver._ACTIVE)
            self.assertFalse(receiver.shutdown_all(.1))
            self.assertIn('cleanup unconfirmed', r.status()[0])
        finally:
            with receiver._ACTIVE_LOCK:
                receiver._ACTIVE.discard(r)


if __name__ == '__main__':
    unittest.main()
