"""Preview boundary tests. Fake files/SDK objects only; no SDK/native execution."""
import builtins
import ctypes
from dataclasses import make_dataclass
import hashlib
import io
import json
import multiprocessing
import os
from pathlib import Path
import pickle
import stat
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from hub.control_surface import Backend
from hub import control_surface_sdk as sdk
from hub import control_surface_worker as worker

TARGET = {'connection_id': '7-4.2', 'generation': 'a' * 64}
USB = b'fake cached USB descriptor'
REPORT = b'fake vendor report descriptor'


def digest(value):
    return hashlib.sha256(value).hexdigest()


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(value if isinstance(value, bytes) else value.encode())


def runtime_fixture(root):
    names = [sdk.NATIVE_LIBRARY, 'vendor/ajazz_akp03e/__init__.py',
             'vendor/ajazz_akp03e/_device.py', 'vendor/ajazz_akp03e/_transport.py',
             'vendor/ajazz_akp03e/_protocol.py', 'vendor/ajazz_akp03e/_events.py',
             'vendor/hid/__init__.py', 'vendor/PIL/__init__.py']
    for name in names:
        put(root / name, b'not executable test data')
    manifest = {'schema': 1, 'sdk_revision': sdk.wire.AKP03E_SDK_REVISION,
                'python': [3, 13], 'native_library': sdk.NATIVE_LIBRARY,
                'files': {name: digest(b'not executable test data') for name in names}}
    put(root / 'runtime.json', json.dumps(manifest))
    return manifest


class RuntimeTests(unittest.TestCase):
    def test_inert_constructors_and_missing_runtime(self):
        missing = object()
        existing_hid = sys.modules.get('hid', missing)
        with patch.object(Path, 'open', side_effect=AssertionError('constructor I/O')), \
                patch.object(sdk, '_load_sdk', side_effect=AssertionError('native load')):
            backend = Backend(runtime_root='/not-installed-portclaim-runtime')
            capture = sdk.NativeCapture('/fake-sysfs', TARGET, {}, '/fake-runtime')
            self.assertFalse(capture.started)
        self.assertFalse(backend.available)
        self.assertIn('unverified', backend.reason)
        with self.assertRaises(RuntimeError):
            with backend.capture(TARGET, sdk.MODEL):
                self.fail('Missing runtime enabled')
        with self.assertRaisesRegex(RuntimeError, 'capture child'):
            sdk._load_sdk('/not-installed-portclaim-runtime')
        self.assertNotIn('ajazz_akp03e', sys.modules)
        self.assertIs(sys.modules.get('hid', missing), existing_hid)

    def test_metadata_is_cheap_full_verification_detects_tampering(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(sdk.sys, 'version_info', (3, 13, 0)):
            root = Path(tmp)
            manifest = runtime_fixture(root)
            self.assertTrue(sdk.runtime_available(root))
            self.assertEqual(sdk.verify_runtime(root), root)
            put(root / 'vendor/hid/__init__.py', b'tampered')
            self.assertTrue(sdk.runtime_available(root))  # Inventory never reads code.
            with self.assertRaisesRegex(ValueError, 'integrity'):
                sdk.verify_runtime(root)
            put(root / 'vendor/hid/__init__.py', b'not executable test data')
            put(root / 'vendor/extra.py', b'not executable test data')
            with self.assertRaisesRegex(ValueError, 'Unmanifested'):
                sdk.verify_runtime(root)
            manifest['files']['../escape.py'] = 'a' * 64
            put(root / 'runtime.json', json.dumps(manifest))
            self.assertFalse(sdk.runtime_available(root))

    def test_wrong_pin_python_and_missing_files_block(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(sdk.sys, 'version_info', (3, 13, 0)):
            root = Path(tmp)
            manifest = runtime_fixture(root)
            for field, value in [('sdk_revision', 'a' * 40), ('python', [3, 14]),
                                 ('native_library', '/usr/lib/arbitrary.so'), ('schema', True)]:
                bad = {**manifest, field: value}
                put(root / 'runtime.json', json.dumps(bad))
                self.assertFalse(sdk.runtime_available(root))
            put(root / 'runtime.json', json.dumps(manifest))
            (root / 'vendor/hid/__init__.py').unlink()
            self.assertFalse(sdk.runtime_available(root))


class LoaderTests(unittest.TestCase):
    """Simulated import registry and CDLL only; never import vendor/native code."""
    def setUp(self):
        self.enterContext(patch.dict(sys.modules))
        for name in list(sys.modules):
            if any(name == prefix or name.startswith(prefix + '.')
                   for prefix in ('hid', 'ajazz_akp03e', 'PIL')):
                del sys.modules[name]
        self.enterContext(patch.object(sys, 'dont_write_bytecode', sys.dont_write_bytecode))
        self.child = self.enterContext(patch.object(multiprocessing, 'parent_process', return_value=object()))
        self.verify = self.enterContext(patch.object(sdk, 'verify_runtime', return_value=Path('/fake-runtime')))
        self.native = SimpleNamespace(_handle=123)
        self.cdll = self.enterContext(patch.object(ctypes, 'CDLL', return_value=self.native))
        self.legacy = ModuleType('hid')
        self.legacy.__file__ = str(Path(sdk.__file__).with_name('hid.py'))
        self.vendor = ModuleType('hid')
        self.vendor.version = (0, 14, 0)
        self.vendor.hidapi = self.native
        self.transport = ModuleType('ajazz_akp03e._transport')
        self.transport.AKP03ETransport = type('FakeSDKTransport', (), {})
        self.package = ModuleType('ajazz_akp03e')
        self.package.AKP03E = object()
        self.package._events = object()
        self.package._protocol = object()
        self.package._transport = self.transport
        self.fail_import = None
        original_import = builtins.__import__
        def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name in ('hid', 'ajazz_akp03e'):
                self.assertEqual(sys.path[0], '/fake-runtime/vendor')
                self.assertTrue(sys.dont_write_bytecode)
                if name == self.fail_import:
                    raise ImportError('fake import failure')
                if name == 'hid':
                    self.assertNotIn('hid', sys.modules)
                    sys.modules['hid'] = self.vendor
                    return self.vendor
                self.assertIs(sys.modules['hid'], self.vendor)
                self.transport.hid = sys.modules['hid']
                sys.modules[name] = self.package
                return self.package
            return original_import(name, globals, locals, fromlist, level)
        self.enterContext(patch.object(builtins, '__import__', side_effect=fake_import))

    def test_exact_legacy_restored_sdk_keeps_vendor_reference(self):
        sys.modules['hid'] = self.legacy
        before_path = sys.path[:]
        result = sdk._load_sdk('/fake-runtime')
        self.assertIs(sys.modules['hid'], self.legacy)
        self.assertIs(self.transport.hid, self.vendor)
        self.assertIs(result.transport, self.transport.AKP03ETransport)
        self.assertIs(result.device, self.package.AKP03E)
        self.assertEqual(sys.path, before_path)
        self.cdll.assert_called_once_with(str(Path('/fake-runtime') / sdk.NATIVE_LIBRARY))

    def test_no_legacy_keeps_vendor_registry(self):
        before_path = sys.path[:]
        sdk._load_sdk('/fake-runtime')
        self.assertIs(sys.modules['hid'], self.vendor)
        self.assertIs(self.transport.hid, self.vendor)
        self.assertEqual(sys.path, before_path)

    def test_legacy_restored_on_each_load_failure(self):
        for stage in ('native', 'hid', 'ajazz_akp03e', 'version'):
            with self.subTest(stage=stage):
                sys.modules['hid'] = self.legacy
                self.cdll.side_effect = OSError('fake native failure') if stage == 'native' else None
                self.fail_import = stage
                self.vendor.version = (0, 0, 0) if stage == 'version' else (0, 14, 0)
                before_path = sys.path[:]
                with self.assertRaises((OSError, ImportError, RuntimeError)):
                    sdk._load_sdk('/fake-runtime')
                self.assertIs(sys.modules['hid'], self.legacy)
                self.assertEqual(sys.path, before_path)

    def test_preloaded_unknown_vendor_sdk_or_pillow_rejected(self):
        for name in ('hid', 'hid.child', 'ajazz_akp03e', 'ajazz_akp03e._transport', 'PIL', 'PIL.Image'):
            with self.subTest(name=name), patch.dict(sys.modules):
                sys.modules['hid'] = self.legacy
                unknown = ModuleType(name)
                unknown.__file__ = '/not-the-local-hub/hid.py'
                sys.modules[name] = unknown
                before_path = sys.path[:]
                with self.assertRaisesRegex(RuntimeError, 'before runtime validation'):
                    sdk._load_sdk('/fake-runtime')
                self.assertIs(sys.modules[name], unknown)
                self.assertEqual(sys.path, before_path)
        self.cdll.assert_not_called()

    def test_parent_guard_precedes_validation_mutation_and_native_load(self):
        self.child.return_value = None
        sys.modules['hid'] = self.legacy
        before_path, before_bytecode = sys.path[:], sys.dont_write_bytecode
        before_registry = dict(sys.modules)
        with self.assertRaisesRegex(RuntimeError, 'capture child'):
            sdk._load_sdk('/fake-runtime')
        self.verify.assert_not_called()
        self.cdll.assert_not_called()
        self.assertEqual(sys.path, before_path)
        self.assertEqual(sys.dont_write_bytecode, before_bytecode)
        self.assertEqual(sys.modules, before_registry)


class BindingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.tmp) / 'sysfs'
        self.usb = self.root / TARGET['connection_id']
        for name, value in {'idVendor': '0300', 'idProduct': '3002', 'bcdDevice': '0002',
                            'busnum': '7', 'devnum': '19', 'descriptors': USB}.items():
            put(self.usb / name, value)
        self.interface = self.usb / (TARGET['connection_id'] + ':1.0')
        for name, value in {'bInterfaceNumber': '00', 'bInterfaceClass': '03',
                            'bInterfaceSubClass': '00', 'bInterfaceProtocol': '00'}.items():
            put(self.interface / name, value)
        for address, size in [('82', '0200'), ('03', '0400')]:
            ep = self.interface / ('ep_' + address)
            put(ep / 'bEndpointAddress', address)
            put(ep / 'wMaxPacketSize', size)
        self.hid = self.interface / '0003:0300:3002.00AB'
        put(self.hid / 'report_descriptor', REPORT)
        (self.hid / 'driver').symlink_to('/fake-drivers/hid-generic')
        put(self.hid / 'hidraw/hidraw47/dev', '240:47')
        self.enterContext(patch.object(sdk, 'USB_SHA256', digest(USB)))
        self.enterContext(patch.object(sdk, 'REPORT_SHA256', digest(REPORT)))
        original_lstat = Path.lstat
        def node_stat(path, *args, **kwargs):
            if str(path) == '/dev/hidraw47':
                return SimpleNamespace(st_mode=stat.S_IFCHR | 0o600, st_rdev=os.makedev(240, 47),
                                       st_dev=4, st_ino=47, st_ctime_ns=100)
            return original_lstat(path, *args, **kwargs)
        self.enterContext(patch.object(Path, 'lstat', node_stat))
        self.backend = Backend(self.root, runtime_root=Path(self.tmp) / 'missing-runtime')
        self.target = {key: self.backend._identity(TARGET['connection_id'])[key] for key in TARGET}

    def test_exact_current_target_preview_and_keyboard_excluded(self):
        # An unrelated keyboard interface/node is never considered.
        put(self.usb / (TARGET['connection_id'] + ':1.1') / 'hidraw/hidraw99/dev', '240:99')
        self.target = {key: self.backend._identity(TARGET['connection_id'])[key] for key in TARGET}
        with patch.object(sdk, 'runtime_available', return_value=True):
            row, = self.backend.snapshot()
            self.assertTrue(self.backend.available)
            self.assertTrue(row['capture_available'])
            self.assertFalse(row['qualified'])
            binding = sdk.current_binding(self.root, self.target)
            self.assertEqual(binding['node'], '/dev/hidraw47')
            self.assertEqual(binding['usbfs'], '/dev/bus/usb/007/019')
            self.assertEqual(self.backend.verify(self.target, sdk.MODEL), row)
            with self.assertRaises(ValueError):
                self.backend.verify(self.target, 'n3')
            with patch.object(worker, 'WorkerCapture') as capture:
                with self.backend.capture(self.target, sdk.MODEL):
                    pass
                factory = capture.call_args.kwargs['factory']
                restored = pickle.loads(pickle.dumps(factory))
                self.assertEqual(restored.binding, binding)
                self.assertEqual(restored.target, self.target)
                self.assertIsInstance(restored(sdk.MODEL), sdk.NativeCapture)
            with self.assertRaises(RuntimeError):
                with self.backend.capture(self.target, 'n3'):
                    self.fail('Other model enabled')
        put(self.usb / 'devnum', '20')
        with self.assertRaises(ValueError):
            sdk.current_binding(self.root, self.target)

    def test_binding_drift_ambiguous_node_and_wrong_interface_block(self):
        with patch.object(sdk, 'runtime_available', return_value=True):
            for relative, value in [('bInterfaceNumber', '01'), ('bInterfaceProtocol', '01'),
                                    ('ep_82/wMaxPacketSize', '0040')]:
                path = self.interface / relative
                old = path.read_bytes()
                put(path, value)
                self.assertFalse(self.backend.snapshot()[0]['capture_available'])
                with self.assertRaises(ValueError):
                    sdk.current_binding(self.root, self.target)
                put(path, old)
            put(self.hid / 'hidraw/hidraw48/dev', '240:48')
            self.assertFalse(self.backend.snapshot()[0]['capture_available'])
            with self.assertRaises(ValueError):
                sdk.current_binding(self.root, self.target)

    def test_ownership_unknown_or_shared_fails_closed(self):
        proc = Path(self.tmp) / 'proc'
        fd = proc / '99999999/fd/4'
        fd.parent.mkdir(parents=True)
        fd.symlink_to('/dev/hidraw47')
        binding = sdk.current_binding(self.root, self.target)
        with self.assertRaisesRegex(RuntimeError, 'owner'):
            sdk.assert_unowned(binding, proc)
        fd.unlink()
        sdk.assert_unowned(binding, proc)
        with patch.object(Path, 'iterdir', side_effect=PermissionError('unknown ownership')):
            with self.assertRaises(PermissionError):
                sdk.assert_unowned(binding, proc)


def fake_sdk():
    events = SimpleNamespace(**{
        name: make_dataclass(name, [('device', object), (field, int)] +
                             ([('direction', int)] if name == 'KnobTurn' else []))
        for name, field in [('ButtonPress', 'key'), ('ButtonRelease', 'key'), ('KnobPress', 'knob'),
                            ('KnobRelease', 'knob'), ('KnobTurn', 'knob')]})
    protocol = SimpleNamespace(
        build_init_packet=lambda: b'i' * 1025,
        build_brightness_packet=lambda brightness: b'b' * 1025 if brightness == 50 else b'bad',
        build_clear_packet=lambda: b'c' * 1025,
        build_flush_packet=lambda: b'f' * 1025,
        build_keep_alive_packet=lambda: b'k' * 1025,
        parse_input=MagicMock())
    handles, calls = [], []

    class Transport:
        def __init__(self):
            self._device = None
            self._path = None
            self.raw = None

        @property
        def is_open(self):
            return self._device is not None

        def open(self):
            self._path = self._find_path()
            handle = MagicMock()
            handle.get_report_descriptor.return_value = REPORT
            handle.write.side_effect = len
            handles.append(handle)
            self._device = handle

        def read(self, timeout_ms=100):
            calls.append(('read', timeout_ms))
            return self.raw

    class Device:
        def __init__(self, *, transport, brightness, auto_reconnect):
            calls.append(('construct', brightness, auto_reconnect))
            self.transport = transport

        def open(self):
            calls.append('open')
            for phase in range(2):
                self.transport.open()
                for packet in self.transport.plan[phase * 4:phase * 4 + 4]:
                    self.transport.write(packet)
                if phase == 0:
                    self.transport.close()

        def keep_alive(self):
            calls.append('keep_alive')
            self.transport.write(protocol.build_keep_alive_packet())

        def close(self):
            calls.append('close')
            self.transport.close()
        # Deliberately no start/callback/display/shutdown APIs.

    return SimpleNamespace(device=Device, transport=Transport, protocol=protocol, events=events,
                           handles=handles, calls=calls)


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.sdk = fake_sdk()
        self.binding = {'node': '/dev/fake-selected-hidraw', 'usbfs': '/dev/fake-selected-usbfs'}
        self.enterContext(patch.object(sdk, '_load_sdk', return_value=self.sdk))
        self.current = self.enterContext(patch.object(sdk, 'current_binding', return_value=self.binding))
        self.owners = self.enterContext(patch.object(sdk, 'assert_unowned'))
        self.enterContext(patch.object(sdk, 'REPORT_SHA256', digest(REPORT)))
        self.now = 100.0
        self.stderr = io.StringIO()
        self.enterContext(patch.object(sdk.sys, 'stderr', self.stderr))
        self.enterContext(patch.object(sdk.time, 'monotonic', side_effect=lambda: self.now))
        self.capture = sdk.NativeCapture('/fake-sysfs', TARGET, self.binding, '/fake-runtime')

    def test_sdk_lifecycle_keepalive_sync_parser_order_and_close_only(self):
        self.assertEqual(self.stderr.getvalue(), '')
        self.assertTrue(self.capture.open())
        self.assertEqual(self.stderr.getvalue().splitlines(), [
            'AKP03E preview keep_alive completed',
            'AKP03E preview SDK ready; physical input unverified'])
        self.assertEqual(self.sdk.calls[:3], [('construct', 50, False), 'open', 'keep_alive'])
        self.assertEqual(self.capture.transport.opens, 2)
        self.assertEqual(self.capture.transport.writes, 9)
        self.assertEqual([h.write.call_count for h in self.sdk.handles], [4, 5])
        self.sdk.handles[0].close.assert_called_once()
        cases = [(self.sdk.events.ButtonPress(self.capture.device, 0),
                  {'kind': 'button', 'control': 'button_1', 'state': 1}, 0x01, 1),
                 (self.sdk.events.ButtonRelease(self.capture.device, 8),
                  {'kind': 'button', 'control': 'button_9', 'state': 0}, 0x31, 0),
                 (self.sdk.events.KnobPress(self.capture.device, 2),
                  {'kind': 'button', 'control': 'knob_3', 'state': 1}, 0x34, 1),
                 (self.sdk.events.KnobRelease(self.capture.device, 1),
                  {'kind': 'button', 'control': 'knob_2', 'state': 0}, 0x35, 0),
                 (self.sdk.events.KnobTurn(self.capture.device, 0, -1),
                  {'kind': 'rotate', 'control': 'knob_1', 'delta': -1}, 0x90, 255),
                 (None, None, 0, 0)]
        for event, expected, action, state in cases:
            self.capture.transport.raw = bytes([int(event is not None)]) + bytes(8) + bytes([action, state]) + bytes(501)
            self.sdk.protocol.parse_input.return_value = event
            self.assertEqual(self.capture.read(), expected)
            self.sdk.protocol.parse_input.assert_called_with(self.capture.transport.raw, device=self.capture.device)
        self.assertEqual(self.sdk.calls.count(('read', 10)), len(cases))
        self.now = 114.99
        self.capture.read()
        self.assertEqual(self.sdk.calls.count('keep_alive'), 1)
        self.assertEqual(self.stderr.getvalue().count('keep_alive completed'), 1)
        self.now = 115
        self.capture.read()
        self.assertEqual(self.sdk.calls.count('keep_alive'), 2)
        self.capture.close(notify=False)
        self.capture.close()
        self.assertEqual(self.sdk.calls.count('close'), 1)
        self.assertEqual(self.stderr.getvalue().splitlines(), [
            'AKP03E preview keep_alive completed',
            'AKP03E preview SDK ready; physical input unverified',
            'AKP03E preview keep_alive completed'])
        self.sdk.handles[1].close.assert_called_once()
        with self.assertRaises(RuntimeError):
            self.capture.open()

    def test_malformed_raw_report_rejected_before_sdk_parser(self):
        for raw in (b'\x01' + bytes(10),
                    bytes([1]) + bytes(8) + bytes([1, 2]) + bytes(501),
                    bytes([1]) + bytes(8) + bytes([0xff, 0]) + bytes(501)):
            with self.subTest(length=len(raw)):
                capture = sdk.NativeCapture('/fake-sysfs', TARGET, self.binding, '/fake-runtime')
                capture.open()
                capture.transport.raw = raw
                self.sdk.protocol.parse_input.reset_mock()
                self.sdk.protocol.parse_input.return_value = self.sdk.events.ButtonPress(capture.device, 0)
                try:
                    with self.assertRaises(ValueError):
                        capture.read()
                    self.sdk.protocol.parse_input.assert_not_called()
                    self.assertTrue(capture.failed)
                    with self.assertRaises(RuntimeError):
                        capture.read()
                finally:
                    capture.close()

    def test_sdk_raw_event_disagreement_is_terminal(self):
        self.capture.open()
        self.capture.transport.raw = bytes([1]) + bytes(8) + bytes([1, 1]) + bytes(501)
        self.sdk.protocol.parse_input.return_value = self.sdk.events.ButtonPress(self.capture.device, 1)
        with self.assertRaisesRegex(ValueError, 'disagrees'):
            self.capture.read()
        self.assertTrue(self.capture.failed)
        self.capture.close()

    def test_drift_read_failure_is_terminal_no_reopen(self):
        self.capture.open()
        self.current.return_value = {**self.binding, 'node': '/dev/replacement'}
        with self.assertRaisesRegex(RuntimeError, 'binding changed'):
            self.capture.read()
        self.current.return_value = self.binding
        with self.assertRaises(RuntimeError):
            self.capture.read()
        with self.assertRaises(RuntimeError):
            self.capture.open()
        self.capture.close()
        self.assertEqual(len(self.sdk.handles), 2)

    def test_bad_typed_event_and_direction_fail_closed(self):
        for event in [self.sdk.events.ButtonPress(None, True), self.sdk.events.ButtonPress(None, 9),
                      self.sdk.events.KnobTurn(None, 3, -1), self.sdk.events.KnobTurn(None, 0, 0), object()]:
            with self.subTest(event=event), self.assertRaises(ValueError):
                sdk.convert_event(event, self.sdk.events)

    def test_short_write_no_retry_and_cleanup_uncertainty_sticky(self):
        self.capture.open()
        handle = self.sdk.handles[-1]
        handle.write.side_effect = None
        handle.write.return_value = 1024
        self.now = 115
        with self.assertRaisesRegex(RuntimeError, 'Short'):
            self.capture.read()
        self.assertEqual(handle.write.call_count, 6)
        with self.assertRaises(RuntimeError):
            self.capture.read()
        self.assertEqual(handle.write.call_count, 6)
        self.assertEqual(self.stderr.getvalue().count('keep_alive completed'), 1)
        handle.close.side_effect = OSError('private cleanup error')
        with self.assertRaises(OSError):
            self.capture.close()
        with self.assertRaisesRegex(RuntimeError, 'unconfirmed'):
            self.capture.close()
        handle.close.assert_called_once()

    def test_startup_binding_drift_closes_without_second_open(self):
        def binding(root, target):
            if self.sdk.handles:
                return {**self.binding, 'node': '/dev/replacement'}
            return self.binding
        self.current.side_effect = binding
        with self.assertRaisesRegex(RuntimeError, 'binding changed'):
            self.capture.open()
        self.capture.close()
        self.assertEqual(len(self.sdk.handles), 1)
        self.sdk.handles[0].write.assert_not_called()
        self.sdk.handles[0].close.assert_called_once()
        with self.assertRaises(RuntimeError):
            self.capture.open()

    def test_native_descriptor_mismatch_and_unapproved_write_block(self):
        with patch.object(sdk, 'REPORT_SHA256', '0' * 64):
            with self.assertRaisesRegex(RuntimeError, 'descriptor mismatch'):
                self.capture.open()
        self.capture.close()
        self.sdk.handles[0].write.assert_not_called()
        transport = sdk.exact_transport(self.sdk, lambda **kwargs: self.binding)
        transport.open()
        with self.assertRaisesRegex(RuntimeError, 'outside approved'):
            transport.write(b'x' * 1025)
        with self.assertRaises(RuntimeError):
            transport.open()
        transport.close()


if __name__ == '__main__':
    unittest.main()
