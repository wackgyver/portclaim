"""Native boundary tests using fake HID handles, Pillow, and SDK-shaped methods."""
import base64
import io
import hashlib
import importlib
import json
import os
from pathlib import Path
import sys
from types import ModuleType
import unittest
from unittest.mock import patch

from hub import control_surface_sdk as sdk
from tests.hub.test_control_surface_native import fake_sdk, digest, REPORT, TARGET
from tests.common.test_control_surface_output import jpeg


def display_sdk():
    fake = fake_sdk()
    p = fake.protocol
    p.build_brightness_packet = lambda value: bytes([value]) + b'b' * 1024
    p.build_image_announce_packet = lambda key, size: bytes([key]) + size.to_bytes(2, 'big') + b'a' * 1022
    p.build_image_chunk = lambda data: b'\0' + data.ljust(1024, b'\0')
    class Device(fake.device):
        def set_key_image(self, key, data):
            self.transport.write(p.build_image_announce_packet(key, len(data)))
            for n in range(0, len(data), 1024):
                self.transport.write(p.build_image_chunk(data[n:n + 1024]))
            self.transport.write(p.build_flush_packet())

        def set_brightness(self, value):
            self.transport.write(p.build_brightness_packet(value))

        def clear_all_images(self):
            self.transport.write(p.build_clear_packet())
            self.transport.write(p.build_flush_packet())
    fake.device = Device
    return fake


class NativeOutputTests(unittest.TestCase):
    def setUp(self):
        self.fake = display_sdk()
        self.binding = {'node': '/dev/fake-no-device', 'usbfs': '/dev/fake-no-usb'}
        self.enterContext(patch.object(sdk, '_load_sdk', return_value=self.fake))
        self.enterContext(patch.object(sdk, 'current_binding', return_value=self.binding))
        self.enterContext(patch.object(sdk, 'assert_unowned'))
        self.enterContext(patch.object(sdk, 'REPORT_SHA256', digest(REPORT)))
        self.enterContext(patch.object(sdk.sys, 'stderr', io.StringIO()))
        self.capture = sdk.NativeCapture('/fake', TARGET, self.binding, '/fake')
        self.addCleanup(self.capture.close)

    @unittest.skipUnless(os.environ.get('PORTCLAIM_TEST_AKP03E_SOURCE'), 'retained SDK source not selected')
    def test_retained_pinned_sdk_methods_and_builders_with_fake_transport(self):
        root = Path(os.environ['PORTCLAIM_TEST_AKP03E_SOURCE'])
        manifest = json.loads((Path(__file__).resolve().parents[2] /
                               'docs/ajazz-akp03e-sdk-source.json').read_text())
        self.assertEqual(manifest['revision'], sdk.wire.AKP03E_SDK_REVISION)
        for name in ('_device', '_protocol', '_events', '_constants'):
            relative = f'src/ajazz_akp03e/{name}.py'
            self.assertEqual(hashlib.sha256((root / relative).read_bytes()).hexdigest(),
                             manifest['files'][relative]['sha256'])
        # Bypass package metadata and native transport imports entirely. Actual
        # pinned high-level methods/builders execute against fake handles only.
        package = ModuleType('ajazz_akp03e')
        package.__path__ = [str(root / 'src/ajazz_akp03e')]
        transport = ModuleType('ajazz_akp03e._transport')
        transport.AKP03ETransport = self.fake.transport
        transport.HIDTransport = object
        with patch.dict(sys.modules, {'ajazz_akp03e': package, 'ajazz_akp03e._transport': transport}):
            device = importlib.import_module('ajazz_akp03e._device')
            self.fake.device = device.AKP03E
            self.fake.protocol = importlib.import_module('ajazz_akp03e._protocol')
            self.fake.events = importlib.import_module('ajazz_akp03e._events')
            with patch.object(device, 'WAKE_DELAY', 0):
                self.capture.open()
            for n in range(3):
                for _ in range(n + 1):
                    self.capture._keep_alive()
                for command in ({'op': 'images', 'images': {str(i): jpeg(4096) for i in range(1, 7)}},
                                {'op': 'brightness', 'value': n * 50}, {'op': 'clear'}):
                    self.assertEqual(self.capture.output(command), {'applied': True})
            self.assertFalse(self.capture.failed)
            self.assertEqual(self.capture.transport.plan_index, len(self.capture.transport.plan))
            self.capture.close()

    def test_not_ready_and_dynamic_plans_after_arbitrary_keepalives(self):
        with self.assertRaises(RuntimeError):
            self.capture.output({'op': 'clear'})
        self.assertEqual(self.fake.handles, [])
        self.capture.open()
        p = self.fake.protocol
        image = jpeg(4096)
        data = base64.b64decode(image)
        for repetitions in (0, 1, 3, 8):
            for _ in range(repetitions):
                self.capture._keep_alive()
            before = self.fake.handles[-1].write.call_count
            for command in ({'op': 'images', 'images': {'1': image, '6': image}},
                            {'op': 'brightness', 'value': 0}, {'op': 'clear'},
                            {'op': 'brightness', 'value': 100}):
                self.assertEqual(self.capture.output(command), {'applied': True})
                self.assertEqual(self.capture.transport.plan_index, len(self.capture.transport.plan))
                self.assertLessEqual(len(self.capture.transport.plan), 36)
            packets = [call.args[0] for call in self.fake.handles[-1].write.call_args_list[before:]]
            expected = []
            for key in (0, 5):
                expected += [p.build_image_announce_packet(key, len(data))]
                expected += [p.build_image_chunk(data[n:n + 1024]) for n in range(0, len(data), 1024)]
                expected += [p.build_flush_packet()]
            expected += [p.build_brightness_packet(0), p.build_clear_packet(), p.build_flush_packet(),
                         p.build_brightness_packet(100)]
            self.assertEqual(packets, expected)

    def test_decode_all_images_before_any_command_write(self):
        self.capture.open()
        good = jpeg()
        data = base64.b64decode(good)
        sos = data.index(b'\xff\xda')
        # Valid bounded header, but incomplete scan header/data for the native decoder.
        malformed = data[:sos + 5] + b'\0' * 12 + b'\xff\xd9'
        encoded = base64.b64encode(malformed).decode()
        command = {'op': 'images', 'images': {'1': good, '2': encoded}}
        sdk.wire.validate_output(command)  # Main hub's pure header check is not full decode.
        before = self.fake.handles[-1].write.call_count
        with self.assertRaises((ValueError, OSError)):
            self.capture.output(command)
        self.assertEqual(self.fake.handles[-1].write.call_count, before)
        with self.assertRaises(RuntimeError):
            self.capture.output({'op': 'clear'})
        self.assertEqual(self.fake.handles[-1].write.call_count, before)

    def test_short_native_output_write_latches_no_retry(self):
        self.capture.open()
        handle = self.fake.handles[-1]
        before = handle.write.call_count
        handle.write.side_effect = lambda packet: len(packet) - 1
        with self.assertRaisesRegex(RuntimeError, 'Short'):
            self.capture.output({'op': 'clear'})
        self.assertEqual(handle.write.call_count, before + 1)  # No flush after uncertain clear.
        for command in ({'op': 'clear'}, {'op': 'brightness', 'value': 50}):
            with self.assertRaises(RuntimeError):
                self.capture.output(command)
        with self.assertRaises(RuntimeError):
            self.capture.read()
        self.assertEqual(handle.write.call_count, before + 1)

    def test_incomplete_sdk_method_and_raw_write_rejected(self):
        self.capture.open()
        self.capture.device.clear_all_images = lambda: None
        before = self.fake.handles[-1].write.call_count
        with self.assertRaisesRegex(RuntimeError, 'Incomplete'):
            self.capture.output({'op': 'clear'})
        self.assertEqual(self.fake.handles[-1].write.call_count, before)
        with self.assertRaises(ValueError):
            self.capture.transport.plan_output({'op': 'raw', 'data': '00'})

    def test_transport_does_not_admit_arbitrary_volatile_or_persistent_packets(self):
        self.capture.open()
        before = self.fake.handles[-1].write.call_count
        with self.assertRaisesRegex(RuntimeError, 'outside approved'):
            self.capture.transport.write(self.fake.protocol.build_clear_packet())
        self.assertEqual(self.fake.handles[-1].write.call_count, before)
        self.assertTrue(self.capture.transport.failed)


if __name__ == '__main__':
    unittest.main()
