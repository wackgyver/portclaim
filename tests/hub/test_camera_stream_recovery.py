"""Corrupt hardware frames must not tear down an otherwise healthy camera lease.

Synthetic JPEGs, fake capture/socket and a controlled clock; no live devices.
Network frame validation and the existing lease deadlines remain strict.
"""
import io
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "hub"))
import server
import webcam
from proto.mjpeg import Mode, frame_header
from tests.common.test_camera import jpeg


class StreamRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.clock = 0.0
        self.capture = MagicMock()
        self.factory = MagicMock()
        self.factory.return_value.__enter__.return_value = self.capture
        self.camera = webcam.Camera(MagicMock(), self.factory, lambda: self.clock)
        self.claim = self.camera.claim({"client_id": "test", "mode": {}}, "192.0.2.20")
        self.handler = server.Handler.__new__(server.Handler)
        self.handler.connection = MagicMock()
        self.handler.client_address = ("192.0.2.20", 12345)
        self.handler.headers = {webcam.mjpeg.LEASE_HEADER: self.claim["lease"]}
        self.handler.wfile = io.BytesIO()
        self.handler.send_response = MagicMock()
        self.handler.send_header = MagicMock()
        self.handler.end_headers = MagicMock()
        self.handler._json = MagicMock()
        self.log = io.StringIO()

    def run_stream(self):
        with patch.object(server, "REG", SimpleNamespace(camera=self.camera)), patch.object(
                server.sys, "stderr", self.log), patch.object(self.camera, "touch", wraps=self.camera.touch) as touch:
            self.handler._camera_stream()
        self.factory.assert_called_once()
        self.factory.return_value.__exit__.assert_called_once()
        self.assertIsNone(self.camera.route())
        self.assertFalse(self.camera.stream_lock.locked())
        return touch

    def test_bad_frames_before_and_between_good_frames_are_never_forwarded(self):
        frame = jpeg()
        invalid = [b"not-a-jpeg", frame[:-2], frame + b"\0", frame + frame,
                   jpeg(Mode(640, 480, 30))]
        frames = iter([*invalid, frame, *invalid, frame])
        def read():
            try:
                return next(frames)
            except StopIteration:
                self.clock += 4  # Expire the stream after its last successful write.
                return None
        self.capture.read.side_effect = read
        touch = self.run_stream()
        self.assertEqual(touch.call_count, 2)
        self.handler.send_response.assert_called_once_with(200)
        self.handler._json.assert_not_called()
        self.assertEqual(self.handler.wfile.getvalue(),
                         frame_header(len(frame), 1) + frame + b"\r\n" +
                         frame_header(len(frame), 2) + frame + b"\r\n")
        # At most a first-drop warning and final count, not per-frame log spam.
        self.assertEqual(len(self.log.getvalue().splitlines()), 2)
        self.assertIn("10 invalid MJPEG frames", self.log.getvalue())
        self.assertNotIn(self.claim["lease"], self.log.getvalue())
        self.assertNotIn("not-a-jpeg", self.log.getvalue())

    def test_continuously_bad_startup_frames_do_not_extend_pending_lease(self):
        def read():
            self.clock += 1
            return b"bad"
        self.capture.read.side_effect = read
        touch = self.run_stream()
        self.assertEqual(self.capture.read.call_count, 5)
        touch.assert_not_called()
        self.handler.send_response.assert_not_called()
        self.assertEqual(self.handler._json.call_args.args[0], 503)
        self.assertEqual(self.handler.wfile.getvalue(), b"")

    def test_continuously_bad_stream_frames_do_not_extend_streaming_lease(self):
        count = 0
        def read():
            nonlocal count
            count += 1
            if count == 1:
                return jpeg()
            self.clock += 1
            return b"bad"
        self.capture.read.side_effect = read
        touch = self.run_stream()
        self.assertEqual(self.capture.read.call_count, 4)
        touch.assert_called_once()
        self.handler._json.assert_not_called()  # Never append JSON to a started multipart response.
        frame = jpeg()
        self.assertEqual(self.handler.wfile.getvalue(), frame_header(len(frame), 1) + frame + b"\r\n")

    def test_capture_errors_still_end_stream_without_reopening_device(self):
        self.capture.read.side_effect = [jpeg(), OSError("unplugged")]
        touch = self.run_stream()
        touch.assert_called_once()
        self.assertEqual(self.capture.read.call_count, 2)
        self.handler._json.assert_not_called()

    def test_capture_value_errors_are_not_mistaken_for_bad_frame_validation(self):
        self.capture.read.side_effect = ValueError("capture setup failure")
        touch = self.run_stream()
        touch.assert_not_called()
        self.assertEqual(self.capture.read.call_count, 1)
        self.assertEqual(self.handler._json.call_args.args[0], 503)

    def test_socket_timeout_is_not_retried_or_counted_as_a_valid_frame(self):
        self.capture.read.return_value = jpeg()
        self.handler.wfile = MagicMock()
        self.handler.wfile.write.side_effect = TimeoutError("slow reader")
        touch = self.run_stream()
        touch.assert_not_called()
        self.assertEqual(self.capture.read.call_count, 1)
        self.handler._json.assert_not_called()
