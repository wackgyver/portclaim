"""Disposable abstract sockets only; never connects to the installed receiver."""
import json
import socket
import threading
import time
import unittest
import uuid
from unittest.mock import Mock, patch
from client.linux import media_ipc as ipc


class MediaIpcTests(unittest.TestCase):
    def setUp(self):
        self.endpoint = '\0portclaim-test-' + uuid.uuid4().hex
        self.handler = Mock(return_value={'schema': 1, 'ok': True})
        self.server = ipc.Server(self.handler, endpoint=self.endpoint)
        self.server.start()
        self.addCleanup(self.server.close)

    def test_same_uid_single_request_and_response(self):
        self.assertEqual(ipc.request({'op': 'status'}, endpoint=self.endpoint), {'schema': 1, 'ok': True})
        self.handler.assert_called_once_with({'op': 'status'})

    def test_duplicate_keys_extra_line_and_oversize_never_reach_handler(self):
        for raw in (b'{"op":"status","op":"set"}\n', b'{}\n{}\n', b'x' * 4097):
            with socket.socket(socket.AF_UNIX) as sock:
                sock.connect(self.endpoint)
                sock.sendall(raw)
                sock.shutdown(socket.SHUT_WR)
                sock.settimeout(1)
                try:
                    self.assertEqual(sock.recv(4096), b'')
                except ConnectionResetError:
                    pass
        self.handler.assert_not_called()

    def test_peer_check_fail_closed(self):
        with patch.object(ipc, 'check_peer', side_effect=ValueError('foreign UID')):
            with self.assertRaises(ValueError):
                ipc.request({'op': 'status'}, endpoint=self.endpoint)
        self.handler.assert_not_called()

    def test_stalled_sender_deadline_does_not_block_next_client_forever(self):
        with socket.socket(socket.AF_UNIX) as sock:
            sock.connect(self.endpoint)
            sock.sendall(b'{')
            time.sleep(.55)
        self.assertEqual(ipc.request({'op': 'status'}, endpoint=self.endpoint)['schema'], 1)

    def test_existing_listener_is_not_evicted(self):
        other = ipc.Server(self.handler, endpoint=self.endpoint)
        with self.assertRaises(OSError):
            other.start()
        self.assertTrue(ipc.request({'op': 'status'}, endpoint=self.endpoint)['ok'])

    def test_no_write_retry_after_handler_applied_and_reply_lost(self):
        applied = []
        def lost(value):
            applied.append(value)
            raise ValueError('simulated response failure')
        self.server.handler = lost
        with self.assertRaises((ValueError, OSError)):
            ipc.request({'op': 'set'}, endpoint=self.endpoint)
        self.assertEqual(applied, [{'op': 'set'}])


if __name__ == '__main__':
    unittest.main()
