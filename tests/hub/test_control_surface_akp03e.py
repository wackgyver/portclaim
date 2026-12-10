"""Pure synthetic reports and Python fakes only; no vendor/native/device I/O."""
import builtins
from copy import deepcopy
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from hub import control_surface_akp03e as akp
from proto import control_surface as wire


def binding():
    return {'connection_id': '1-2.3', 'generation': 'a' * 64, 'path': b'opaque-fake-path',
            'vendor_id': 0x0300, 'product_id': 0x3002, 'interface_number': 0,
            'usage_page': 0xFFA0, 'input_size': 512, 'output_size': 1024,
            'endpoint_in': 0x82, 'endpoint_out': 0x03}


def report(action=1, state=1, *, active=1):
    raw = bytearray(512)
    raw[0], raw[9], raw[10] = active, action, state
    return bytes(raw)


class FakeTransport:
    """Resource-free construction, fresh snapshots, no output API at all."""
    def __init__(self):
        self.identity = binding()
        self.calls = []
        self.opened = False
        self.reports = []
        self.open_result = self.close_result = True
        self.open_error = self.close_error = self.read_error = None
        self.on_open = self.on_read = self.on_snapshot = None

    def binding_snapshot(self, *, opened):
        self.calls.append(('snapshot', opened))
        if self.on_snapshot:
            self.on_snapshot(self, opened)
        assert self.opened is opened
        return deepcopy(self.identity)

    def open_path(self, path):
        self.calls.append(('open_path', path))
        assert path == self.identity['path']
        self.opened = True  # Simulate partial acquisition even if open throws.
        if self.on_open:
            self.on_open(self)
        if self.open_error:
            raise self.open_error
        return self.open_result

    def read(self, *, timeout):
        self.calls.append(('read', timeout))
        assert self.opened
        if self.on_read:
            self.on_read(self)
        if self.read_error:
            raise self.read_error
        return self.reports.pop(0) if self.reports else None

    def close(self):
        self.calls.append(('close',))
        if self.close_error:
            raise self.close_error
        self.opened = False
        return self.close_result


class ReportTests(unittest.TestCase):
    def test_all_nine_button_edges(self):
        for n, action in enumerate((1, 2, 3, 4, 5, 6, 0x25, 0x30, 0x31), 1):
            for state in (0, 1):
                with self.subTest(n=n, state=state):
                    self.assertEqual(akp.parse_report(report(action, state)),
                                     {'kind': 'button', 'control': f'button_{n}', 'state': state})

    def test_all_three_knob_press_edges_nonsequential_action_order(self):
        for n, action in enumerate((0x33, 0x35, 0x34), 1):
            for state in (0, 1):
                self.assertEqual(akp.parse_report(report(action, state)),
                                 {'kind': 'button', 'control': f'knob_{n}', 'state': state})

    def test_all_rotations_and_source_uninterpreted_state(self):
        for n, actions in enumerate(((0x90, 0x91), (0x50, 0x51), (0x60, 0x61)), 1):
            for action, delta in zip(actions, (-1, 1)):
                for state in range(256):
                    self.assertEqual(akp.parse_report(report(action, state)),
                                     {'kind': 'rotate', 'control': f'knob_{n}', 'delta': delta})

    def test_all_invalid_press_states(self):
        for action in (1, 2, 3, 4, 5, 6, 0x25, 0x30, 0x31, 0x33, 0x35, 0x34):
            for state in range(2, 256):
                with self.assertRaises(ValueError):
                    akp.parse_report(report(action, state))

    def test_every_unknown_active_action_is_rejected(self):
        known = {1, 2, 3, 4, 5, 6, 0x25, 0x30, 0x31, 0x33, 0x35, 0x34,
                 0x90, 0x91, 0x50, 0x51, 0x60, 0x61}
        for action in set(range(256)) - known:
            with self.assertRaises(ValueError):
                akp.parse_report(report(action))

    def test_source_idle_marker_is_not_an_invented_all_zero_check(self):
        self.assertIsNone(akp.parse_report(bytes(512)))
        self.assertIsNone(akp.parse_report(b'\x00' + b'\xff' * 511))

    def test_unspecified_input_header_and_reserved_bytes_are_not_magic(self):
        for marker in (1, 0x43, 255):
            raw = bytearray(b'\xff' * 512)
            raw[0], raw[9], raw[10] = marker, 1, 0
            self.assertEqual(akp.parse_report(bytes(raw)),
                             {'kind': 'button', 'control': 'button_1', 'state': 0})

    def test_exact_type_and_length_even_idle(self):
        class ByteSubclass(bytes):
            pass
        for bad in (None, True, False, 512, '', 'x' * 512, bytearray(512),
                    memoryview(bytes(512)), [False] * 512, ByteSubclass(bytes(512))):
            with self.subTest(kind=type(bad)), self.assertRaises(ValueError):
                akp.parse_report(bad)
        for length in (0, 1, 10, 11, 511, 513, 1024, 1025):
            with self.subTest(length=length), self.assertRaises(ValueError):
                akp.parse_report(bytes(length))

    def test_no_pulses_touch_or_image_control_in_decoded_model(self):
        spec = wire.model_spec(akp.MODEL)
        self.assertEqual(spec['images'], tuple(range(1, 7)))
        self.assertEqual(spec['pulse_buttons'], ())
        self.assertFalse(spec['touch'])
        self.assertEqual(akp.parse_report(report(0x31))['control'], 'button_9')


class BindingTests(unittest.TestCase):
    def test_binding_is_copied_and_exact(self):
        expected = binding()
        self.assertEqual(akp.validate_binding(expected), expected)
        self.assertIsNot(akp.validate_binding(expected), expected)

    def test_required_and_extra_fields(self):
        for key in binding():
            value = binding()
            del value[key]
            with self.subTest(key=key), self.assertRaises(ValueError):
                akp.validate_binding(value)
        for extra in ('serial_number', 'auto_reconnect', 'allow_native', 'model'):
            value = dict(binding(), **{extra: True})
            with self.assertRaises(ValueError):
                akp.validate_binding(value)

    def test_all_descriptor_fields_strict_including_keyboard(self):
        for key, value in binding().items():
            if type(value) is not int:
                continue
            for bad in (None, True, False, str(value), float(value), value + 1):
                selected = dict(binding(), **{key: bad})
                with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                    akp.validate_binding(selected)

    def test_invalid_targets_and_opaque_paths(self):
        for key, values in (
            ('connection_id', (None, '', '1', '../1-2', '1-2\n', True, '1-' + '2' * 128)),
            ('generation', (None, '', 'A' * 64, 'a' * 63, 'a' * 65, True)),
            ('path', (None, '', 'opaque', b'', b'x' * 4097, bytearray(b'x'), True,
                      b'\x00', b'fake\x00alias')),
        ):
            for value in values:
                with self.subTest(key=key), self.assertRaises(ValueError):
                    akp.validate_binding(dict(binding(), **{key: value}))
        # Path is opaque bytes, not a filename to normalize or resolve.
        value = dict(binding(), path=b'\xff/../opaque')
        self.assertEqual(akp.validate_binding(value)['path'], value['path'])


class AdapterTests(unittest.TestCase):
    def setup_adapter(self):
        fake = FakeTransport()
        return akp.Adapter(binding(), fake_transport=fake), fake

    def assert_terminal(self, adapter, fake):
        calls = list(fake.calls)
        for operation in (adapter.open, adapter.read, adapter.read):
            with self.assertRaises(akp.AdapterFailure):
                operation()
        self.assertEqual(fake.calls, calls)

    def test_default_loader_always_blocked_without_import_or_io(self):
        original = builtins.__import__
        def guarded(name, *args, **kwargs):
            if name.split('.')[0] in {'hid', 'usb', 'ajazz_akp03e', 'StreamDock', 'ctypes'}:
                self.fail('Native/vendor import attempted')
            return original(name, *args, **kwargs)
        with patch('builtins.__import__', side_effect=guarded):
            for flags in ({}, {'allow_native': True, 'qualified': True, 'enabled': True}):
                with self.assertRaises(akp.QualificationRequired):
                    akp.blocked_transport_factory(binding(), **flags)
            with self.assertRaises(akp.QualificationRequired):
                akp.Adapter(binding())
            with patch.dict('os.environ', {'PORTCLAIM_AKP03E_ENABLED': '1'}):
                with self.assertRaises(akp.QualificationRequired):
                    akp.Adapter(binding())

    def test_fake_factory_validation_and_resource_free_construction(self):
        for factory in ('package:factory', True, 123):
            with self.assertRaises(ValueError):
                akp.Adapter(binding(), fake_factory=factory)
        with self.assertRaises(ValueError):
            akp.Adapter(binding(), fake_transport=FakeTransport(), fake_factory=lambda x: None)
        calls = []
        fake = FakeTransport()
        def factory(selected):
            calls.append(deepcopy(selected))
            selected['path'] = b'mutated-copy'
            return fake
        adapter = akp.Adapter(binding(), fake_factory=factory)
        self.assertEqual(calls, [])
        self.assertTrue(adapter.open())
        self.assertEqual(calls, [binding()])
        adapter.close()
        self.assert_terminal(adapter, fake)
        self.assertEqual(len(calls), 1)

    def test_lifecycle_exact_path_identity_and_no_output_or_reconnect(self):
        selected = binding()
        fake = FakeTransport()
        adapter = akp.Adapter(selected, fake_transport=fake)
        selected['path'] = b'caller-mutated-path'
        self.assertTrue(adapter.open())
        fake.reports = [report(0x31), bytes(512), None, report(0x90)]
        self.assertEqual(adapter.read(), akp.parse_report(report(0x31)))
        self.assertIsNone(adapter.read(timeout=0))
        self.assertIsNone(adapter.read(timeout=1))
        self.assertEqual(adapter.read(), akp.parse_report(report(0x90)))
        adapter.close(notify=True)  # Never forwarded; transport has no notify API.
        adapter.close()
        self.assertEqual(fake.calls[:3], [('snapshot', False),
                                         ('open_path', binding()['path']), ('snapshot', True)])
        self.assertEqual(sum(c[0] == 'open_path' for c in fake.calls), 1)
        self.assertEqual(sum(c[0] == 'close' for c in fake.calls), 1)
        self.assertEqual(sum(c[0] == 'snapshot' for c in fake.calls), 10)
        self.assertTrue(set(c[0] for c in fake.calls) <= {'open_path', 'snapshot', 'read', 'close'})
        self.assertFalse(adapter.cleanup_uncertain)
        self.assert_terminal(adapter, fake)

    def test_preopen_binding_cannot_substitute_other_path_target_or_interface(self):
        for key, value in (('path', b'first-enumerated-match'), ('generation', 'b' * 64),
                           ('connection_id', '1-4'), ('interface_number', 1),
                           ('usage_page', 1), ('input_size', 8), ('endpoint_in', 0x81)):
            adapter, fake = self.setup_adapter()
            fake.identity[key] = value
            with self.subTest(key=key), self.assertRaises(akp.AdapterFailure):
                adapter.open()
            adapter.close()
            self.assertEqual(fake.calls, [('snapshot', False)])
            self.assert_terminal(adapter, fake)

    def test_postopen_identity_change_fails_and_finally_closes_partial_open(self):
        for key, value in (('generation', 'b' * 64), ('path', b'other-path'),
                           ('connection_id', '1-4'), ('interface_number', 1)):
            adapter, fake = self.setup_adapter()
            fake.on_open = lambda f: f.identity.update({key: value})
            with self.assertRaises(akp.AdapterFailure):
                adapter.open()
            self.assertTrue(fake.opened)
            self.assert_terminal(adapter, fake)
            adapter.close()
            self.assertFalse(fake.opened)
            self.assertEqual(fake.calls[-1], ('close',))

    def test_partial_open_exception_and_non_true_results_require_finally_cleanup(self):
        for error, result in ((RuntimeError('private detail'), True), (None, None),
                              (None, False), (None, 1)):
            adapter, fake = self.setup_adapter()
            fake.open_error, fake.open_result = error, result
            with self.assertRaisesRegex(akp.AdapterFailure, '^AKP03E open failed$'):
                adapter.open()
            self.assertTrue(fake.opened)
            self.assert_terminal(adapter, fake)
            adapter.close()
            adapter.close()
            self.assertEqual(sum(c[0] == 'close' for c in fake.calls), 1)
            self.assertIsNotNone(adapter.failure)

    def test_factory_failure_and_bad_transport_are_terminal(self):
        calls = []
        def factory(selected):
            calls.append(1)
            raise RuntimeError('private factory detail')
        adapter = akp.Adapter(binding(), fake_factory=factory)
        with self.assertRaises(akp.AdapterFailure):
            adapter.open()
        with self.assertRaises(akp.AdapterFailure):
            adapter.open()
        adapter.close()
        self.assertEqual(calls, [1])
        for transport in (False, object()):
            adapter = akp.Adapter(binding(), fake_transport=transport)
            with self.assertRaises(akp.AdapterFailure):
                adapter.open()
            adapter.close()

    def test_close_before_open_never_calls_factory_and_prevents_resurrection(self):
        def factory(selected):
            self.fail('Factory called after close')
        adapter = akp.Adapter(binding(), fake_factory=factory)
        adapter.close()
        adapter.close()
        with self.assertRaises(akp.AdapterFailure):
            adapter.open()
        with self.assertRaises(akp.AdapterFailure):
            adapter.read()

    def test_second_open_terminal_without_second_transport_open(self):
        adapter, fake = self.setup_adapter()
        adapter.open()
        self.assert_terminal(adapter, fake)
        adapter.close()

    def test_read_before_open_is_terminal(self):
        adapter, fake = self.setup_adapter()
        with self.assertRaises(akp.AdapterFailure):
            adapter.read()
        self.assert_terminal(adapter, fake)
        adapter.close()
        self.assertEqual(fake.calls, [])

    def test_read_errors_invalid_reports_and_timeouts_are_sticky(self):
        for bad in (b'', bytes(511), bytes(513), [], False, bytearray(512),
                    report(0xff), report(1, 2)):
            adapter, fake = self.setup_adapter()
            adapter.open()
            fake.reports = [bad, report()]
            with self.assertRaises(akp.AdapterFailure):
                adapter.read()
            self.assert_terminal(adapter, fake)
            adapter.close()
            self.assertEqual(fake.reports, [report()])
        for timeout in (True, None, -.01, 1.01, float('nan'), float('inf'), '0.01'):
            adapter, fake = self.setup_adapter()
            adapter.open()
            with self.assertRaises(akp.AdapterFailure):
                adapter.read(timeout)
            self.assert_terminal(adapter, fake)
            adapter.close()
            self.assertNotIn('read', [c[0] for c in fake.calls])
        adapter, fake = self.setup_adapter()
        adapter.open()
        fake.read_error = OSError('private path detail')
        with self.assertRaisesRegex(akp.AdapterFailure, '^AKP03E read failed$'):
            adapter.read()
        self.assert_terminal(adapter, fake)
        adapter.close()

    def test_identity_change_before_and_during_read_discards_input(self):
        for during in (False, True):
            adapter, fake = self.setup_adapter()
            adapter.open()
            fake.reports = [report()]
            if during:
                fake.on_read = lambda f: f.identity.update(generation='b' * 64)
            else:
                fake.identity['generation'] = 'b' * 64
            with self.assertRaises(akp.AdapterFailure):
                adapter.read()
            self.assert_terminal(adapter, fake)
            self.assertEqual(len(fake.reports), 0 if during else 1)
            adapter.close()

    def test_close_failure_or_no_positive_confirmation_stays_uncertain_no_retry(self):
        for error, result in ((RuntimeError('private close detail'), True),
                              (None, None), (None, False), (None, 1)):
            adapter, fake = self.setup_adapter()
            adapter.open()
            fake.close_error, fake.close_result = error, result
            for _ in range(3):
                with self.assertRaisesRegex(akp.AdapterFailure, 'cleanup remains unconfirmed'):
                    adapter.close()
            self.assertTrue(adapter.cleanup_uncertain)
            self.assertEqual(sum(c[0] == 'close' for c in fake.calls), 1)
            self.assert_terminal(adapter, fake)

    def test_interrupted_open_read_and_close_latch_before_propagation(self):
        for phase in ('open', 'read', 'close'):
            adapter, fake = self.setup_adapter()
            if phase != 'open':
                adapter.open()
            setattr(fake, phase + '_error', KeyboardInterrupt())
            with self.assertRaises(KeyboardInterrupt):
                getattr(adapter, phase)()
            self.assertIsNotNone(adapter.failure)
            self.assert_terminal(adapter, fake)
            if phase == 'close':
                self.assertTrue(adapter.cleanup_uncertain)
                with self.assertRaises(akp.AdapterFailure):
                    adapter.close()
            else:
                adapter.close()

    def test_close_during_read_cannot_replay_returned_input(self):
        adapter, fake = self.setup_adapter()
        adapter.open()
        fake.reports = [report()]
        fake.on_read = lambda f: adapter.close()
        with self.assertRaises(akp.AdapterFailure):
            adapter.read()
        self.assert_terminal(adapter, fake)
        adapter.close()
        self.assertEqual(sum(c[0] == 'close' for c in fake.calls), 1)

    def test_close_during_open_never_resurrects_and_late_open_is_uncertain(self):
        for result, error in ((True, None), (False, None), (None, RuntimeError('late failure'))):
            adapter, fake = self.setup_adapter()
            fake.open_result, fake.open_error = result, error
            fake.on_open = lambda f: adapter.close()
            with self.assertRaises(akp.AdapterFailure):
                adapter.open()
            self.assert_terminal(adapter, fake)
            self.assertTrue(adapter.cleanup_uncertain)
            with self.assertRaises(akp.AdapterFailure):
                adapter.close()
            self.assertEqual(sum(c[0] == 'close' for c in fake.calls), 1)

    def test_partial_open_cleanup_uncertainty_is_cleared_only_by_confirmed_close(self):
        adapter, fake = self.setup_adapter()
        fake.open_error = RuntimeError('partial acquisition')
        with self.assertRaises(akp.AdapterFailure):
            adapter.open()
        self.assertTrue(adapter.cleanup_uncertain)
        adapter.close()
        self.assertFalse(adapter.cleanup_uncertain)
        self.assertIsNotNone(adapter.failure)

    def test_snapshot_exceptions_or_boolean_attestation_never_mean_match(self):
        for stage in ('before_open', 'after_open', 'before_read', 'after_read'):
            for invalid_return in (False, True):
                adapter, fake = self.setup_adapter()
                if 'read' in stage:
                    adapter.open()
                calls = []
                original = fake.binding_snapshot
                def broken_snapshot(*, opened):
                    calls.append(1)
                    if stage in ('after_open', 'after_read') and len(calls) == 1:
                        return original(opened=opened)
                    if invalid_return:
                        return True  # Must supply full fresh identity, not truthiness.
                    raise RuntimeError('private snapshot detail')
                fake.binding_snapshot = broken_snapshot
                with self.subTest(stage=stage), self.assertRaises(akp.AdapterFailure):
                    (adapter.read if 'read' in stage else adapter.open)()
                self.assert_terminal(adapter, fake)
                adapter.close()
                self.assertEqual(sum(c[0] == 'close' for c in fake.calls),
                                 0 if stage == 'before_open' else 1)

    def test_no_input_replay_after_normal_close(self):
        adapter, fake = self.setup_adapter()
        adapter.open()
        fake.reports = [report(), report(1, 0)]
        adapter.close()
        self.assert_terminal(adapter, fake)
        self.assertEqual(len(fake.reports), 2)

    def test_flat_protocol_import_idiom(self):
        # Same deployed flat-module layout as the worker, in a temporary fixture.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            module = root / 'control_surface_akp03e.py'
            module.write_bytes(Path(akp.__file__).read_bytes())
            (root / 'control_surface_protocol.py').write_bytes(Path(wire.__file__).read_bytes())
            spec = importlib.util.spec_from_file_location('akp_flat_fake', module)
            flat = importlib.util.module_from_spec(spec)
            with patch.dict('sys.modules', {'control_surface_protocol': wire}):
                spec.loader.exec_module(flat)
            self.assertIs(flat.wire, wire)
            self.assertEqual(flat.parse_report(report()), akp.parse_report(report()))


if __name__ == '__main__':
    unittest.main()
