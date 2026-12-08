"""Synthetic regressions for model-scoped UVC padding; never open real devices."""
import io
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "hub"))
import v4l2_capture as v4l2
from proto import mjpeg
from tests.common.test_camera import jpeg, multipart


CAMERA_ID = ("32E6", "9221")


def frame_modulo(remainder, mode=None):
    frame = jpeg(mode)
    return frame[:-2] + b"x" * ((remainder - len(frame)) % 8) + frame[-2:]


class WordAlignedCameraTests(unittest.TestCase):
    def normalize(self, raw, usb_id=CAMERA_ID):
        return v4l2.strip_mjpeg_alignment_padding(raw, usb_id=usb_id)

    def test_exact_one_zero_word_padding_for_each_even_buffer_length(self):
        for remainder in (1, 3, 5, 7):
            with self.subTest(remainder=remainder):
                frame = frame_modulo(remainder)
                raw = frame + b"\0"
                self.assertEqual(len(raw) % 2, 0)
                self.assertEqual(self.normalize(raw), frame)
                mjpeg.validate_jpeg(self.normalize(raw), mjpeg.Mode())

    def test_new_normalization_requires_both_vendor_and_product(self):
        for identity in (None, ("0C45", "6366"), ("32E6", "9222"), ("1234", "9221")):
            for remainder in (1, 3, 5):
                with self.subTest(identity=identity, remainder=remainder):
                    raw = frame_modulo(remainder) + b"\0"
                    self.assertEqual(self.normalize(raw, identity), raw)
                    with self.assertRaises(ValueError):
                        mjpeg.validate_jpeg(raw, mjpeg.Mode())

    def test_unpadded_frames_are_unchanged(self):
        for remainder in range(8):
            frame = frame_modulo(remainder)
            self.assertEqual(self.normalize(frame), frame)

    def test_existing_eight_byte_alignment_stays_supported(self):
        for identity in (None, CAMERA_ID, ("0C45", "6366")):
            for remainder in range(8):
                with self.subTest(identity=identity, remainder=remainder):
                    frame = frame_modulo(remainder)
                    self.assertEqual(self.normalize(frame + b"\0" * (-len(frame) % 8), identity), frame)

    def test_odd_buffers_long_nonzero_or_missing_eoi_trailers_are_unchanged(self):
        frame = frame_modulo(0)
        variants = (frame + b"\0", frame + b"\0" * 2, frame + b"\0" * 8,
                    frame + b"\0" * 64, frame + b"garbage\0",
                    frame_modulo(1) + b"\x01", frame[:-2] + b"\0" * 2)
        for raw in variants:
            with self.subTest(length=len(raw), suffix=raw[-8:]):
                self.assertEqual(self.normalize(raw), raw)
                with self.assertRaises(ValueError):
                    mjpeg.validate_jpeg(self.normalize(raw), mjpeg.Mode())

    def test_normalization_never_bypasses_jpeg_validation(self):
        variants = (frame_modulo(1) + frame_modulo(0),
                    frame_modulo(1, mjpeg.Mode(640, 480)),
                    frame_modulo(1).replace(b"\xff\xc0", b"\xff\xc2"),
                    b"\xff\xd8" + b"x" * (mjpeg.MAX_FRAME + 1) + b"\xff\xd9")
        for frame in variants:
            with self.subTest(length=len(frame)):
                self.assertEqual(len(frame) % 2, 1)
                self.assertEqual(self.normalize(frame + b"\0"), frame)
                with self.assertRaises(ValueError):
                    mjpeg.validate_jpeg(self.normalize(frame + b"\0"), mjpeg.Mode())

    def test_wire_parser_still_rejects_every_padded_frame(self):
        for remainder in (1, 3, 5, 7):
            frame = frame_modulo(remainder)
            with self.subTest(remainder=remainder):
                raw = frame + b"\0"
                with self.assertRaises(ValueError):
                    mjpeg.FrameReader(io.BytesIO(multipart(raw)), mjpeg.Mode()).read()
                self.assertEqual(mjpeg.FrameReader(io.BytesIO(multipart(self.normalize(raw))),
                                                  mjpeg.Mode()).read(), frame)

    def test_failed_initial_identity_verification_never_opens(self):
        source = SimpleNamespace(path="/dev/video0", vid=CAMERA_ID[0], pid=CAMERA_ID[1],
                                 verify=MagicMock(side_effect=OSError("source changed")))
        with patch.object(v4l2.os, "open") as opened, patch.object(
                v4l2.os, "close") as closed, patch.object(v4l2, "ioctl") as ioctl:
            with self.assertRaisesRegex(OSError, "source changed"):
                v4l2.Capture(source, mjpeg.Mode())
        opened.assert_not_called()
        closed.assert_not_called()
        ioctl.assert_not_called()

    def test_identity_change_after_open_closes_before_capture_setup(self):
        source = SimpleNamespace(path="/dev/video0", vid=CAMERA_ID[0], pid=CAMERA_ID[1],
                                 verify=MagicMock(side_effect=[None, OSError("source changed")]))
        with patch.object(v4l2.os, "open", return_value=123) as opened, patch.object(
                v4l2.os, "fstat", return_value=SimpleNamespace(
                    st_mode=0o20600, st_rdev=v4l2.os.makedev(81, 0))), patch.object(
                v4l2.os, "close") as closed, patch.object(v4l2, "ioctl") as ioctl:
            with self.assertRaisesRegex(OSError, "source changed"):
                v4l2.Capture(source, mjpeg.Mode())
        opened.assert_called_once()
        closed.assert_called_once_with(123)
        ioctl.assert_not_called()
        self.assertEqual(source.verify.call_count, 2)

    def test_capture_passes_verified_model_identity_and_requeues(self):
        frame = frame_modulo(1)
        raw = frame + b"\0"
        for identity, expected in ((CAMERA_ID, frame), (("0C45", "6366"), raw)):
            with self.subTest(identity=identity):
                source = SimpleNamespace(path="/dev/video0", vid=identity[0], pid=identity[1],
                                         verify=MagicMock())
                mapping = MagicMock()
                mapping.__len__.return_value = len(raw)
                mapping.__getitem__.side_effect = raw.__getitem__

                def fake_ioctl(fd, number, value, direction=3):
                    if number == 0:
                        value.driver = b"uvcvideo"
                        value.capabilities = 0x04000001
                    elif number == 9:
                        value.length = 4096
                        value.m.offset = value.index * 4096
                    elif number == 17:
                        value.index = 0
                        value.bytesused = len(raw)
                    return value

                with patch.object(v4l2.os, "open", return_value=123), patch.object(
                        v4l2.os, "fstat", return_value=SimpleNamespace(
                            st_mode=0o20600, st_rdev=v4l2.os.makedev(81, 0))), patch.object(
                        v4l2.os, "close") as close, patch.object(v4l2, "ioctl", side_effect=fake_ioctl) as ioctl, patch.object(
                        v4l2.mmap, "mmap", return_value=mapping), patch.object(
                        v4l2.select, "select", return_value=([123], [], [])):
                    with v4l2.Capture(source, mjpeg.Mode()) as capture:
                        self.assertEqual(capture.read(), expected)
                        self.assertEqual(ioctl.call_args.args[1], 15)
                    close.assert_called_once_with(123)
                self.assertEqual(source.verify.call_count, 2)


if __name__ == "__main__":
    unittest.main()
