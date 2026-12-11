"""Real bounded loopback HTTP + local IPC, fake capture/player/camera only."""
from http.server import ThreadingHTTPServer
from pathlib import Path
import socket
import sys
import threading
import unittest
import uuid
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'hub'))
import server as hub_server
from client.linux.audio_gate import InjectionGate
from client.linux.media_controls import Controls
from client.linux.media_ipc import Server, request


class MediaFlowTests(unittest.TestCase):
    def setUp(self):
        self.registry = hub_server.Registry()
        self.registry.camera = Mock()
        self.registry.camera.route.return_value = None
        self.patches = [patch.object(hub_server, 'REG', self.registry),
                        patch.object(hub_server, 'DEFAULT_TOKEN', 'test-only'),
                        patch.object(hub_server.Handler, 'log_message')]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.http = ThreadingHTTPServer(('127.0.0.1', 0), hub_server.Handler)
        self.http_thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.http_thread.start()
        self.addCleanup(self.close_http)
        self.gate = InjectionGate()
        self.gate.attach()
        self.controls = Controls(camera_factory=Mock(side_effect=AssertionError('unexpected camera open')),
                                 token=lambda: 'test-only', gate=self.gate)
        self.controls.configure(f'http://127.0.0.1:{self.http.server_port}', '192.0.2.1', 'test-receiver')
        self.endpoint = '\0portclaim-e2e-' + uuid.uuid4().hex
        self.ipc = Server(self.controls.handle, endpoint=self.endpoint)
        self.ipc.start()
        self.addCleanup(self.ipc.close)

    def close_http(self):
        self.http.shutdown()
        self.http.server_close()
        self.http_thread.join(2)

    def status(self):
        return request({'op': 'status'}, endpoint=self.endpoint)

    def action(self, mode):
        snap = self.status()
        return request(dict(op='set', device='microphone', mode=mode, request_id=uuid.uuid4().hex,
                            instance=snap['instance'], expected_revision=snap['revision']), endpoint=self.endpoint)

    def test_screen_status_start_live_stop_off_without_other_routes(self):
        self.registry.claim('ta320', dict(client_id='keep', dest='192.0.2.4:27182'))
        before = self.registry.route('ta320')
        self.controls.poll()
        self.assertEqual(self.status()['devices']['microphone']['state'], 'off')
        self.assertTrue(self.action('toggle')['accepted'])
        self.controls.step()
        self.assertEqual(self.status()['devices']['microphone']['state'], 'starting')
        attempt, route = self.registry.microphone.begin()
        fake_socket = Mock()
        fake_socket.sendto.side_effect = lambda packet, dest: len(packet)
        self.registry.microphone.forward(attempt, fake_socket, b'fake-PCM', ('192.0.2.1', 27183))
        self.gate.opened()
        self.gate.forwarded()
        self.controls.poll()
        self.assertEqual(self.status()['devices']['microphone']['state'], 'live')
        self.assertTrue(self.action('toggle')['accepted'])
        self.assertTrue(self.gate.snapshot()['blocked'])
        self.controls.step()
        self.assertEqual(self.status()['devices']['microphone']['state'], 'stopping')
        self.registry.microphone.finish(attempt, reaped=True)
        self.gate.closed()
        self.controls.poll()
        snap = self.status()
        self.assertEqual(snap['devices']['microphone']['state'], 'off')
        self.assertNotIn('test-only', str(snap))
        self.assertNotIn('192.0.2.1', str(snap))
        self.assertEqual(self.registry.route('ta320'), before)

    def test_route_replaced_between_observation_and_stop_fails_without_touching_new_owner(self):
        self.registry.claim('mic', dict(client_id='test-receiver', dest='192.0.2.1:27183'))
        self.controls.poll()
        self.assertTrue(self.action('stop')['accepted'])
        self.registry.claim('mic', dict(client_id='another', dest='192.0.2.2:27183'))
        self.controls.step()
        self.assertEqual(self.registry.route('mic')['client_id'], 'another')
        self.assertEqual(self.status()['devices']['microphone']['state'], 'error')
        self.assertTrue(self.gate.snapshot()['blocked'])


if __name__ == '__main__':
    unittest.main()
