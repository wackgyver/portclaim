"""Fake USB only. No native SDK import, real descriptor or device operation."""
import base64
import unittest
from unittest.mock import patch

from proto import control_surface as wire
from tests.common.test_wow_integration import jpeg
from tests.hub import test_control_surface_native as baseline


class ImageCaptureTests(unittest.TestCase):
    def setUp(self):
        baseline.CaptureTests.setUp(self)
        p = self.sdk.protocol
        p.build_image_announce_packet = lambda key, length: (bytes([key]) + length.to_bytes(4, 'big')).ljust(1025, b'A')
        p.build_image_chunk = lambda data: b'\0' + data.ljust(1024, b'\0')
        self.sent = []
        sent = self.sent
        def set_key_image(device, key, data):
            sent.append((key, data))
            device.transport.write(p.build_image_announce_packet(key, len(data)))
            for n in range(0, len(data), 1024):
                device.transport.write(p.build_image_chunk(data[n:n + 1024]))
            device.transport.write(p.build_flush_packet())
        self.sdk.device.set_key_image = set_key_image

    def test_six_images_once_then_keepalive_no_reconnect(self):
        encoded = jpeg()
        self.capture.images = wire.validate_images({str(n): encoded for n in range(1, 7)})
        self.capture.open()
        self.assertEqual([key for key, _ in self.sent], list(range(6)))
        self.assertTrue(all(blob == base64.b64decode(encoded) for _, blob in self.sent))
        self.assertEqual(self.capture.transport.writes, 27)
        self.assertEqual(self.capture.transport.opens, 2)
        self.now = 116; self.capture.read()
        self.assertEqual(self.capture.transport.writes, 28)
        self.assertEqual(len(self.sent), 6)
        self.capture.close()

    def test_decode_all_images_before_any_usb_open(self):
        from PIL import Image
        original = Image.open
        calls = []
        def decoder(*args, **kwargs):
            calls.append(1)
            if len(calls) == 2:
                raise ValueError('fake malformed image')
            return original(*args, **kwargs)
        self.capture.images = {'1': jpeg(), '2': jpeg()}
        with patch.object(Image, 'open', side_effect=decoder), self.assertRaisesRegex(ValueError, 'malformed'):
            self.capture.open()
        self.assertEqual(self.sdk.handles, [])
        self.assertEqual(self.sdk.calls, [])
        self.capture.close()

    def test_short_image_write_is_terminal_no_retry(self):
        original = self.sdk.device.set_key_image
        def fail(device, key, data):
            device.transport._device.write.side_effect = lambda data: len(data) - 1
            original(device, key, data)
        self.sdk.device.set_key_image = fail
        self.capture.images = {'1': jpeg()}
        with self.assertRaisesRegex(RuntimeError, 'Short'):
            self.capture.open()
        self.assertEqual(self.capture.transport.writes, 9)
        self.assertEqual(len(self.sent), 1)
        with self.assertRaises(RuntimeError): self.capture.open()
        self.assertEqual(len(self.sent), 1)
        self.capture.close()


if __name__ == '__main__':
    unittest.main()
