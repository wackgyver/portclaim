"""Control-surface qualification and ownership tests. Fake sysfs/capture only."""
from contextlib import contextmanager
from functools import partial
import io
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import MagicMock, PropertyMock, patch

from hub import control_surface_worker as worker
from hub.control_surface import Backend
from hub.control_surface_control import Service, Error, owner
from proto import control_surface as wire

TARGET = {'connection_id': '1-2', 'generation': 'a' * 64}
OWNER = 'b' * 64
OTHER = 'c' * 64


class FakeBackend:
    available = True
    reason = 'Fake qualified test backend'

    def __init__(self):
        self.closed = self.opened = 0
        self.row = {**TARGET, 'model': 'n3', 'qualified': True, 'capture_available': False}
        self.on_enter = lambda: None
        self.cleanup_error = False

    def snapshot(self):
        return [dict(self.row)]

    def verify(self, target, model):
        if target != TARGET or model != 'n3':
            raise ValueError('Stale/wrong target')
        return dict(self.row)

    @contextmanager
    def capture(self, target, model):
        self.opened += 1
        self.on_enter()
        try:
            yield MagicMock()
        finally:
            self.closed += 1
            if self.cleanup_error:
                raise OSError('Fake cleanup failure')


class InventoryTests(unittest.TestCase):
    def fixture(self, root, connection='1-2'):
        path = root / connection
        path.mkdir()
        values = {'idVendor': '6603', 'idProduct': '1002', 'busnum': '1', 'devnum': '2',
                  'bcdDevice': '0100', 'product': 'Deck\nwith control\x1b', 'descriptors': 'cached fixture'}
        for name, value in values.items():
            (path / name).write_text(value)
        return path

    def test_inert_construction_and_default_hard_gate(self):
        with patch.object(Path, 'open', side_effect=AssertionError('Unexpected I/O')):
            backend = Backend(runtime_root='/nonexistent-portclaim-test-runtime')
            service = Service(backend)
        self.assertFalse(backend.available)
        with self.assertRaises(Error) as result:
            service.claim(OWNER, {'target': TARGET, 'model': 'n3'})
        self.assertEqual(result.exception.status, 503)
        with self.assertRaises(RuntimeError):
            with backend.capture(TARGET, 'n3'):
                pass
        self.assertIsNone(service.lease)

    def test_cached_identity_and_generation_without_opening_device(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = self.fixture(root)
            backend = Backend(root)
            rows = backend.snapshot()
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual(row['model'], 'n3')
            self.assertFalse(row['qualified'])
            self.assertNotIn('\x1b', row['product'])
            self.assertNotIn('\n', row['product'])
            self.assertNotIn('path', row)
            target = {key: row[key] for key in TARGET}
            self.assertEqual(backend.verify(target, 'n3'), row)
            self.assertEqual(backend.snapshot(), rows)
            (path / 'devnum').write_text('3')
            with self.assertRaises(ValueError):
                backend.verify(target, 'n3')
            self.assertNotEqual(backend.snapshot()[0]['generation'], row['generation'])

    def test_akp03e_v2_cached_candidate_needs_runtime_and_exact_binding(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = self.fixture(root)
            (path / 'idVendor').write_text('0300')
            (path / 'idProduct').write_text('3002')
            (path / 'bcdDevice').write_text('0002')
            backend = Backend(root)
            row, = backend.snapshot()
            self.assertEqual(row['model'], 'akp03e_v2')
            self.assertFalse(row['qualified'])
            target = {key: row[key] for key in TARGET}
            self.assertEqual(backend.verify(target, 'akp03e_v2'), row)
            with self.assertRaises(ValueError):
                backend.verify(target, 'n3')
            self.assertFalse(row['capture_available'])
            with patch.object(Backend, 'available', new_callable=PropertyMock, return_value=True):
                with self.assertRaises(Error) as caught:
                    Service(backend).claim(OWNER, {'target': target, 'model': 'akp03e_v2'})
                self.assertEqual(caught.exception.status, 503)
                with self.assertRaises(RuntimeError):
                    with backend.capture(target, 'akp03e_v2'):
                        self.fail('Production capture enabled')
            (path / 'idProduct').write_text('1002')
            self.assertEqual(backend.snapshot(), [])  # Different AKP03 generation.

    def test_stale_fixture_between_claim_and_stream_never_acquires(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = self.fixture(root)
            backend = Backend(root)
            identity = backend.identity
            def fixture_qualified(connection_id):
                return {**identity(connection_id), 'qualified': True}
            # Qualification is injected for this cached-file fixture only.
            with patch.object(Backend, 'available', new_callable=PropertyMock, return_value=True), \
                    patch.object(backend, 'identity', side_effect=fixture_qualified), \
                    patch.object(backend, 'capture') as acquire:
                row = backend.identity('1-2')
                target = {key: row[key] for key in TARGET}
                service = Service(backend)
                token = service.claim(OWNER, {'target': target, 'model': 'n3'})['lease']
                (path / 'devnum').write_text('3')
                with self.assertRaises(ValueError):
                    with service.stream(OWNER, token):
                        self.fail('Stale reservation acquired')
                acquire.assert_not_called()
                self.assertIsNone(service.lease)
                self.assertIsNone(service.failure)

    def test_unsupported_malformed_missing_and_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = self.fixture(root)
            backend = Backend(root)
            with self.assertRaises(ValueError):
                backend.identity('../1-2')
            with self.assertRaises(ValueError):
                backend.verify(TARGET, 'n1')
            (path / 'idProduct').write_text('ffff')
            self.assertEqual(backend.snapshot(), [])
            (path / 'idProduct').write_text('x' * 1000)
            self.assertEqual(backend.snapshot(), [])
            (path / 'idProduct').unlink()
            self.assertEqual(backend.snapshot(), [])
            self.assertEqual(Backend(root / 'missing').snapshot(), [])


class LeaseTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.backend = FakeBackend()
        self.service = Service(self.backend, clock=lambda: self.now)

    def claim(self, owner=OWNER, target=TARGET, model='n3'):
        return self.service.claim(owner, {'target': target, 'model': model})['lease']

    def test_claim_reserves_only_and_snapshot_hides_secrets(self):
        token = self.claim()
        self.assertEqual(self.backend.opened, 0)
        snapshot = self.service.snapshot()
        self.assertTrue(snapshot['busy'])
        self.assertNotIn(token, json.dumps(snapshot))
        self.assertNotIn(OWNER, json.dumps(snapshot))
        self.assertEqual(owner('d' * 64, '127.0.0.1'), owner('d' * 64, '127.0.0.1'))
        self.assertNotEqual(owner('d' * 64, '127.0.0.1'), owner('d' * 64, '127.0.0.2'))

    def test_conflict_cannot_steal_or_release_another_owner(self):
        token = self.claim()
        with self.assertRaises(Error):
            self.claim(OTHER)
        self.assertFalse(self.service.release(OTHER, {'lease': token})['released'])
        with self.assertRaises(Error):
            with self.service.stream(OTHER, token):
                pass
        self.assertEqual(self.backend.opened, 0)
        self.assertTrue(self.service.release(OWNER, {'lease': token})['released'])
        self.assertFalse(self.service.snapshot()['busy'])

    def test_one_attachment_and_draining_reservation(self):
        token = self.claim()
        with self.service.stream(OWNER, token) as (model, capture):
            self.assertEqual(model, 'n3')
            self.assertIsNotNone(capture)
            self.assertTrue(self.service.alive(OWNER, token))
            with self.assertRaises(Error):
                with self.service.stream(OWNER, token):
                    pass
            self.service.release(OWNER, {'lease': token})
            self.assertFalse(self.service.alive(OWNER, token))
            self.assertFalse(self.service.touch(OWNER, token))
            self.assertTrue(self.service.snapshot()['busy'])
            with self.assertRaises(Error):
                self.claim()
        self.assertEqual((self.backend.opened, self.backend.closed), (1, 1))
        self.assertFalse(self.service.snapshot()['busy'])

    def test_expiry_and_touch_do_not_revive_dead_lease(self):
        first = self.claim()
        self.now = 11
        self.assertFalse(self.service.touch(OWNER, first))
        token = self.claim()
        self.assertFalse(self.service.release(OWNER, {'lease': first})['released'])
        with self.service.stream(OWNER, token):
            self.assertTrue(self.service.touch(OWNER, token))
            self.now += 4
            self.assertFalse(self.service.touch(OWNER, token))
            self.assertFalse(self.service.alive(OWNER, token))
            with self.assertRaises(Error):
                self.claim()
        self.assertFalse(self.service.snapshot()['busy'])

    def test_cancellation_or_expiry_during_acquire_closes_capture(self):
        for expire in (False, True):
            with self.subTest(expire=expire):
                token = self.claim()
                def during():
                    if expire:
                        self.now += 11
                    else:
                        self.service.release(OWNER, {'lease': token})
                self.backend.on_enter = during
                with self.assertRaises(Error):
                    with self.service.stream(OWNER, token):
                        self.fail('Cancelled acquisition yielded a source')
                self.assertIsNone(self.service.lease)
        self.assertEqual(self.backend.closed, 2)

    def test_cleanup_and_acquire_failures_lock_out_new_sessions(self):
        self.backend.cleanup_error = True
        token = self.claim()
        with self.assertRaises(OSError):
            with self.service.stream(OWNER, token):
                pass
        self.assertFalse(self.service.snapshot()['available'])
        with self.assertRaises(Error):
            self.claim()
        self.assertIsNone(self.service.lease)
        service = Service(FakeBackend())
        token = service.claim(OWNER, {'target': TARGET, 'model': 'n3'})['lease']
        with patch.object(service.backend, 'capture', side_effect=OSError('Fake acquire failure')):
            with self.assertRaises(OSError):
                with service.stream(OWNER, token):
                    pass
        self.assertFalse(service.snapshot()['available'])

    def test_revoked_qualification_before_stream_never_opens_provider(self):
        token = self.claim()
        self.backend.row['qualified'] = False
        with patch.object(self.backend, 'capture', wraps=self.backend.capture) as acquire:
            with self.assertRaises(Error):
                with self.service.stream(OWNER, token):
                    self.fail('Revoked reservation acquired')
            acquire.assert_not_called()
        self.assertEqual(self.backend.opened, 0)
        self.assertIsNone(self.service.lease)
        self.assertIsNone(self.service.failure)

    def test_preflight_cancellation_expiry_and_post_enter_revocation(self):
        original_verify = self.backend.verify
        for expire in (False, True):
            token = self.claim()
            def during_verify(target, model):
                if expire:
                    self.now += 11
                else:
                    self.service.release(OWNER, {'lease': token})
                return original_verify(target, model)
            with patch.object(self.backend, 'verify', side_effect=during_verify):
                with self.assertRaises(Error):
                    with self.service.stream(OWNER, token):
                        self.fail('Dead reservation acquired')
            self.assertIsNone(self.service.lease)
        self.assertEqual(self.backend.opened, 0)
        token = self.claim()
        self.backend.on_enter = lambda: self.backend.row.update(qualified=False)
        with self.assertRaises(Error):
            with self.service.stream(OWNER, token):
                self.fail('Post-enter revocation ignored')
        self.assertEqual((self.backend.opened, self.backend.closed), (1, 1))

    def test_read_cleanup_exception_and_context_exit_lock_out_service(self):
        capture = worker.WorkerCapture.__new__(worker.WorkerCapture)
        capture._closed = capture._cleanup_failed = False
        capture._received = True  # Exercise post-ready read/exit cleanup, not startup.
        capture._failure = None
        capture._channel = MagicMock()
        capture._process = MagicMock()
        capture._process.is_alive.return_value = False
        capture._process.exitcode = 0
        capture._process.join.side_effect = RuntimeError('private cleanup diagnostics')
        token = self.claim()
        with patch.object(self.backend, 'capture', return_value=capture):
            with self.assertRaisesRegex(worker.WorkerFailure, '^Worker shutdown remains unconfirmed$'):
                with self.service.stream(OWNER, token) as (_, source):
                    source.read()
        capture._process.join.assert_called_once()
        self.assertIsNone(self.service.lease)
        self.assertFalse(self.service.snapshot()['available'])
        self.assertIn('cleanup failed', self.service.failure)
        with self.assertRaises(Error):
            self.claim()

    def test_abnormal_or_forced_worker_exit_locks_out_service(self):
        from tests.hub.test_control_surface_worker import fake_factory
        for mode in ('close_error', 'hang_close', 'crash'):
            with self.subTest(mode=mode):
                service = Service(FakeBackend())
                token = service.claim(OWNER, {'target': TARGET, 'model': 'n3'})['lease']
                capture = worker.WorkerCapture('n3', factory=partial(fake_factory, mode=mode))
                with patch.object(service.backend, 'capture', return_value=capture):
                    with self.assertRaisesRegex(worker.WorkerFailure, 'unconfirmed'):
                        with service.stream(OWNER, token) as (_, source):
                            deadline = time.monotonic() + 3
                            while (mode == 'crash' or not capture._received) and time.monotonic() < deadline:
                                source.read()
                self.assertFalse(capture._process.is_alive())
                self.assertIsNone(service.lease)
                self.assertIn('acquisition failed' if mode == 'crash' else 'cleanup failed', service.failure)
                self.assertFalse(service.snapshot()['available'])
                with self.assertRaises(Error):
                    service.claim(OWNER, {'target': TARGET, 'model': 'n3'})
                with self.assertRaisesRegex(worker.WorkerFailure, 'unconfirmed'):
                    capture.close()

    def test_reject_unqualified_stale_and_extra_fields(self):
        for body in ({}, {'target': TARGET}, {'target': TARGET, 'model': 'n3', 'activate': True},
                     {'target': {**TARGET, 'path': '/dev/hidraw0'}, 'model': 'n3'}):
            with self.subTest(body=body), self.assertRaises(ValueError):
                self.service.claim(OWNER, body)
        with self.assertRaises(ValueError):
            self.claim(target={**TARGET, 'generation': 'e' * 64})
        self.backend.row['qualified'] = False
        with self.assertRaises(Error):
            self.claim()
        self.assertEqual(self.backend.opened, 0)


class HTTPTests(unittest.TestCase):
    def setUp(self):
        # Importing the hub is inert: no SDK, sysfs or device access.
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'hub'))
        import server
        self.server = server
        self.service = server.surface_control.Service(Backend(Path('/nonexistent-portclaim-test-sysfs')))
        self.enterContext(patch.object(server, 'SURFACES', self.service))

    def handler(self, path, body=None, auth=True):
        h = MagicMock()
        h.path = path
        h._auth.return_value = auth
        h.headers = {wire.SESSION_HEADER: 'f' * 64}
        h.client_address = ('127.0.0.1', 1234)
        h._read_body.return_value = body or {}
        return h

    def test_inventory_auth_and_no_activation(self):
        for authenticated, status in ((False, 401), (True, 200)):
            h = self.handler('/v1/control-surfaces', auth=authenticated)
            with patch.object(self.service.backend, 'capture') as capture:
                self.server.Handler.do_GET(h)
                capture.assert_not_called()
                self.assertEqual(h._json.call_args.args[0], status)
        payload = h._json.call_args.args[1]
        self.assertFalse(payload['available'])
        self.assertEqual(payload['schema'], 3)
        self.assertEqual(payload['sdk_revisions'], wire.SDK_REVISIONS)

    def test_queries_unknown_operations_and_default_claim_gate(self):
        for path, status in (('/v1/control-surfaces/claim', 503),
                             ('/v1/control-surfaces/claim?enable=1', 400),
                             ('/v1/control-surfaces/init', 404),
                             ('/v1/control-surfaces/boot-logo', 404)):
            h = self.handler(path, {'target': TARGET, 'model': 'n3'})
            self.server.Handler.do_POST(h)
            self.assertEqual(h._json.call_args.args[0], status)
        h = self.handler('/v1/control-surfaces?path=/dev/hidraw0')
        with patch.object(self.service.backend, 'snapshot') as scan:
            self.server.Handler.do_GET(h)
            scan.assert_not_called()
        self.assertEqual(h._json.call_args.args[0], 400)
        self.assertNotIn('control_surface', self.server.CLAIMABLE)

    def test_bounded_strict_json_and_redacted_log(self):
        for raw in (b'{"target":1,"target":2}', b'[' * 2000, b'{} trailing'):
            h = self.handler('/v1/control-surfaces/claim')
            h.headers['Content-Length'] = str(len(raw))
            h.rfile = io.BytesIO(raw)
            with self.assertRaises((ValueError, RecursionError)):
                self.server.Handler._read_body(h)
        h = self.handler('/v1/control-surfaces/claim?lease=private-value')
        with patch.object(self.server.sys.stderr, 'write') as log:
            self.server.Handler.log_message(h, '%s', h.path)
            self.assertNotIn('private-value', str(log.call_args_list))


if __name__ == '__main__':
    unittest.main()
