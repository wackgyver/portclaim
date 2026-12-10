"""Typed output protocol/client tests; no device I/O."""
import base64
import io
import json
import unittest
from unittest.mock import Mock, patch

from client.common import control_surface as client
from proto import control_surface as wire
from tests.common.test_control_surface_client import Response, snapshot


def jpeg(size=None):
    from PIL import Image
    stream = io.BytesIO()
    Image.new('RGB', (64, 64), 'black').save(stream, format='JPEG')
    data = stream.getvalue()
    if size is not None:
        padding = size - len(data)
        assert padding >= 4
        data = data[:2] + b'\xff\xef' + (padding - 2).to_bytes(2, 'big') + bytes(padding - 4) + data[2:]
    return base64.b64encode(data).decode('ascii')


class OutputContractTests(unittest.TestCase):
    def test_allowlist_bounds_and_boolean_brightness(self):
        valid = [{'op': 'clear'}, {'op': 'brightness', 'value': 0},
                 {'op': 'brightness', 'value': 100}, {'op': 'images', 'images': {}},
                 {'op': 'images', 'images': {str(n): jpeg(4096) for n in range(1, 7)}}]
        for command in valid:
            self.assertEqual(wire.validate_output(command), command)
            body = {'lease': 'a' * 64, 'command': command}
            self.assertLess(len(json.dumps(body).encode()), wire.MAX_OUTPUT)
        invalid = [None, [], {}, {'op': 'raw', 'packet': '00'}, {'op': 'sleep'},
                   {'op': 'firmware'}, {'op': 'clear', 'boot': True},
                   {'op': ['clear']}, {'op': 'images', 'images': {'7': jpeg()}},
                   {'op': 'images', 'images': {'1': 'x' * 5465}},
                   {'op': 'images', 'images': {'1': 'not JPEG'}},
                   {'op': 'images', 'images': {'1': jpeg(4097)}},
                   {'op': 'images', 'images': {str(n): jpeg() for n in range(1, 8)}}]
        invalid += [{'op': 'brightness', 'value': value}
                    for value in (True, False, -1, 101, 1.0, '50', None)]
        for command in invalid:
            with self.subTest(command=str(command)[:80]), self.assertRaises(ValueError):
                wire.validate_output(command)

    def test_client_validates_before_request_and_strict_ack_no_retry(self):
        c = client.SurfaceClient('http://fixture.test', 'test-token')
        c._opener = Mock()
        with self.assertRaises(ValueError):
            c.output('a' * 64, {'op': 'brightness', 'value': True})
        c._opener.open.assert_not_called()
        for response in ({'applied': True}, {'applied': 1}, {'applied': False},
                         {'applied': True, 'extra': 1}, None):
            c._opener.reset_mock()
            c._opener.open.return_value = Response(json.dumps(response).encode())
            if response == {'applied': True} and type(response['applied']) is bool:
                self.assertEqual(c.output('a' * 64, {'op': 'clear'}), response)
            else:
                with self.assertRaises(client.SurfaceError):
                    c.output('a' * 64, {'op': 'clear'})
            c._opener.open.assert_called_once()
            req = c._opener.open.call_args.args[0]
            self.assertEqual(req.full_url, c.origin + '/v1/control-surfaces/output')
            self.assertEqual(json.loads(req.data), {'lease': 'a' * 64, 'command': {'op': 'clear'}})
            self.assertEqual(dict((k.lower(), v) for k, v in req.header_items())[
                wire.SESSION_HEADER.lower()], c.session)
        fork = c.fork()
        self.assertEqual(fork.session, c.session)
        self.assertIsNot(fork._opener, c._opener)

    def test_uncertain_response_latches_output_client(self):
        c = client.SurfaceClient('http://fixture.test', 'test-token')
        with patch.object(c, '_json', side_effect=client.SurfaceError('unconfirmed')):
            with self.assertRaises(client.SurfaceError):
                c.output('a' * 64, {'op': 'clear'})
        self.assertTrue(c._opener.cancelled)
        with patch.object(client, '_resolve') as resolve:
            with self.assertRaises(client.SurfaceError):
                c.output('a' * 64, {'op': 'brightness', 'value': 0})
            resolve.assert_not_called()

    def test_snapshot_additive_old_and_new(self):
        old = snapshot(schema=3, model='akp03e_v2')
        self.assertEqual(client.validate_snapshot(old), old)
        new = {**old, 'output': wire.OUTPUT_CAPABILITIES}
        self.assertEqual(client.validate_snapshot(new), new)
        with self.assertRaises(client.SurfaceError):
            client.validate_snapshot({**old, 'output': {'n3': ['raw']}})


if __name__ == '__main__':
    unittest.main()
