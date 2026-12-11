"""Fake media state/control tests; never touch an actual microphone or camera."""
import copy
import unittest
from unittest.mock import Mock

from client.linux.audio_gate import InjectionGate
from client.linux.media_controls import Controls


class Camera:
    def __init__(self):
        self.start = Mock(side_effect=self.starting)
        self.stop = Mock(side_effect=self.stopping)
        self.value = dict(state='off', busy=False, frames=0, last_frame=0, error='')

    def starting(self, *args):
        self.value.update(state='preparing', busy=True)

    def stopping(self):
        if self.value['busy']:
            self.value['state'] = 'stopping'

    def snapshot(self):
        return dict(self.value)


class MediaTests(unittest.TestCase):
    def setUp(self):
        self.now = 10.0
        self.gate = InjectionGate(lambda: self.now)
        self.gate.attach()
        self.camera = Camera()
        self.factory = Mock(return_value=self.camera)
        self.hub = Mock()
        self.mic = dict(schema=1, revision=4, route=None,
                        capture=dict(state='off', last_frame_age=None))
        self.hub.microphone.side_effect = lambda: copy.deepcopy(self.mic)
        self.hub.camera_route.return_value = None
        self.client_factory = Mock(return_value=self.hub)
        self.controls = Controls(camera_factory=self.factory, token=lambda: 'test-only',
            gate=self.gate, client_factory=self.client_factory, clock=lambda: self.now)
        self.controls.configure('http://hub.invalid', '192.0.2.1', 'receiver')

    def poll(self):
        self.controls.poll()
        return self.controls.snapshot()

    def state(self, device='microphone'):
        return self.controls.snapshot()['devices'][device]['state']

    def live_mic(self):
        self.mic.update(route=dict(client_id='receiver', dest_host='192.0.2.1', dest_port=27183),
                        capture=dict(state='live', last_frame_age=.01))
        self.gate.opened()
        self.gate.forwarded()
        self.poll()

    def command(self, device='microphone', mode='toggle', **overrides):
        snap = self.controls.snapshot()
        message = dict(op='set', device=device, mode=mode, request_id='a' * 32,
                       expected_revision=snap['revision'], instance=snap['instance'])
        message.update(overrides)
        return message

    def test_constructor_and_status_inert(self):
        self.controls.handle({'op': 'status'})
        self.client_factory.assert_not_called()
        self.factory.assert_not_called()
        self.assertFalse(self.gate.snapshot()['blocked'])

    def test_status_poll_is_read_only_even_after_external_route_cut(self):
        self.gate.opened()
        self.poll()
        self.assertEqual(self.state(), 'stopping')
        self.assertFalse(self.gate.snapshot()['blocked'])
        self.hub.set_microphone.assert_not_called()

    def test_live_requires_both_forwarding_and_fresh_local_injection(self):
        self.live_mic()
        self.assertEqual(self.state(), 'live')
        self.now += .8
        self.assertNotEqual(self.state(), 'live')
        self.gate.forwarded()
        self.mic['capture']['last_frame_age'] = 1.0
        self.poll()
        self.assertNotEqual(self.state(), 'live')

    def test_camera_live_requires_frames_written_and_not_stale(self):
        self.controls.camera = self.camera
        self.camera.value.update(state='streaming', busy=True, last_frame=self.now, frames=1)
        self.assertEqual(self.state('camera'), 'live')
        self.now += .8
        self.assertEqual(self.state('camera'), 'unavailable')
        self.camera.value['state'] = 'stopping'
        self.assertEqual(self.state('camera'), 'stopping')

    def test_stop_cuts_locally_before_remote_operation_and_waits_for_cleanup(self):
        self.live_mic()
        result = self.controls.handle(self.command(mode='stop'))
        self.assertTrue(result['accepted'])
        self.assertTrue(self.gate.snapshot()['blocked'])
        self.hub.set_microphone.assert_not_called()
        self.mic.update(route=None, capture=dict(state='stopping', last_frame_age=.02))
        self.hub.set_microphone.return_value = copy.deepcopy(self.mic)
        self.controls.step()
        self.hub.set_microphone.assert_called_once_with('stop', 4, 'receiver', '192.0.2.1:27183')
        self.assertEqual(self.state(), 'stopping')
        self.mic['capture']['state'] = 'off'
        self.poll()
        self.assertEqual(self.state(), 'stopping')
        self.gate.closed()
        self.assertEqual(self.state(), 'off')

    def test_start_is_not_live_until_frames_and_never_destroys_virtual_mic(self):
        self.gate.cut()
        self.poll()
        self.assertTrue(self.controls.handle(self.command(mode='start'))['accepted'])
        self.assertEqual(self.state(), 'starting')
        self.mic.update(route=dict(client_id='receiver', dest_host='192.0.2.1', dest_port=27183),
                        capture=dict(state='starting', last_frame_age=None))
        self.hub.set_microphone.return_value = copy.deepcopy(self.mic)
        self.controls.step()
        self.assertFalse(self.gate.snapshot()['blocked'])
        self.assertEqual(self.state(), 'starting')
        self.assertTrue(self.gate.snapshot()['owned'])
        self.live_mic()
        self.assertEqual(self.state(), 'live')

    def test_other_owner_is_not_stopped_or_stolen(self):
        self.live_mic()
        self.mic['route']['client_id'] = 'another'
        self.poll()
        self.assertEqual(self.state(), 'in_use')
        for mode in ('toggle', 'start', 'stop'):
            msg = self.command(mode=mode, request_id={'toggle': 'a', 'start': 'b', 'stop': 'c'}[mode] * 32)
            self.assertFalse(self.controls.handle(msg)['accepted'])
        self.assertFalse(self.gate.snapshot()['blocked'])
        self.hub.set_microphone.assert_not_called()

    def test_stale_revision_instance_duplicate_busy_and_expired_gestures(self):
        self.poll()
        self.assertFalse(self.controls.handle(self.command(expected_revision=-1))['accepted'])
        self.assertFalse(self.controls.handle(self.command(instance='old', request_id='b'*32))['accepted'])
        msg = self.command(request_id='c'*32)
        self.assertTrue(self.controls.handle(msg)['accepted'])
        self.assertFalse(self.controls.handle(msg)['accepted'])
        self.assertFalse(self.controls.handle(self.command(mode='start', request_id='d'*32))['accepted'])
        self.now += .8
        self.controls.step()
        self.hub.set_microphone.assert_not_called()
        self.assertEqual(self.state(), 'error')

    def test_config_change_invalidates_pending_gesture(self):
        self.poll()
        self.controls.handle(self.command())
        self.controls.configure('http://different.invalid', '192.0.2.2', 'receiver')
        self.controls.step()
        self.hub.set_microphone.assert_not_called()

    def test_lost_write_is_not_replayed_and_does_not_resume_local_injection(self):
        self.gate.cut()
        self.poll()
        self.controls.handle(self.command())
        self.hub.set_microphone.side_effect = OSError('simulated lost response')
        self.controls.step()
        self.controls.step()
        self.assertEqual(self.hub.set_microphone.call_count, 1)
        self.assertTrue(self.gate.snapshot()['blocked'])
        self.assertEqual(self.state(), 'error')

    def test_unknown_toggle_and_duplicate_start_refused(self):
        self.assertFalse(self.controls.handle(self.command())['accepted'])
        self.poll()
        self.controls.handle(self.command(request_id='b'*32))
        self.assertFalse(self.controls.handle(self.command(mode='start', request_id='c'*32))['accepted'])

    def test_camera_uses_shared_controller_and_requested_mode(self):
        self.poll()
        self.controls.configure('http://hub.invalid', '192.0.2.1', 'receiver', 640, 480)
        self.poll()
        self.controls.handle(self.command(device='camera'))
        self.controls.step()
        self.factory.assert_called_once()
        args = self.camera.start.call_args.args
        self.assertEqual(args[:3], ('http://hub.invalid', 'test-only', 'receiver'))
        self.assertEqual((args[3].width, args[3].height, args[3].fps), (640, 480, 30))
        self.assertEqual(self.state('camera'), 'starting')

    def test_camera_other_receiver_and_read_failure_not_off(self):
        self.hub.camera_route.return_value = {'client_id': 'another'}
        self.poll()
        self.assertEqual(self.state('camera'), 'in_use')
        self.assertFalse(self.controls.handle(self.command(device='camera'))['accepted'])
        self.hub.camera_route.side_effect = OSError()
        self.poll()
        self.assertEqual(self.state('camera'), 'unavailable')

    def test_invalid_extra_fields_and_enums_rejected(self):
        self.poll()
        for extra in ({'hub': 'http://other.invalid'}, {'mode': 'shell'}, {'device': 'all'},
                      {'request_id': ''}, {'expected_revision': True}):
            with self.assertRaises(ValueError):
                self.controls.handle(self.command(**extra))

    def test_camera_stop_is_immediate_even_during_another_operation(self):
        self.controls.camera = self.camera
        self.camera.value.update(state='streaming', busy=True, last_frame=self.now)
        self.controls.inflight = True
        result = self.controls.handle(self.command(device='camera', mode='stop'))
        self.assertTrue(result['accepted'])
        self.camera.stop.assert_called_once()
        self.now += 2
        self.assertEqual(self.state('camera'), 'stopping')

    def test_configuration_change_during_start_never_resumes_old_gate(self):
        self.gate.cut()
        self.poll()
        self.controls.handle(self.command(mode='start'))
        def changed(*args):
            self.controls.configure('http://new.invalid', '192.0.2.2', 'receiver')
            return copy.deepcopy(self.mic)
        self.hub.set_microphone.side_effect = changed
        self.controls.step()
        self.assertTrue(self.gate.snapshot()['blocked'])
        self.assertEqual(self.state(), 'error')

    def test_initial_start_blocks_injection_before_sending_request(self):
        self.poll()
        self.assertFalse(self.gate.snapshot()['blocked'])
        self.controls.handle(self.command(mode='start'))
        def uncertain(*args):
            self.assertTrue(self.gate.snapshot()['blocked'])
            raise OSError('response lost')
        self.hub.set_microphone.side_effect = uncertain
        self.controls.step()
        self.assertTrue(self.gate.snapshot()['blocked'])
        self.hub.set_microphone.assert_called_once()

    def test_shutdown_during_start_never_resumes_gate(self):
        self.poll()
        self.controls.handle(self.command(mode='start'))
        def closing(*args):
            self.controls.close()
            return copy.deepcopy(self.mic)
        self.hub.set_microphone.side_effect = closing
        self.controls.step()
        self.assertTrue(self.gate.snapshot()['blocked'])

    def test_legacy_gui_claim_can_explicitly_resume_after_managed_stop(self):
        from client.ui import ReceiverApp
        from client import claim
        from unittest.mock import patch
        self.gate.cut()
        app = ReceiverApp.__new__(ReceiverApp)
        app.client_id = 'receiver'
        app.media_controls = self.controls
        def claimed(*args):
            self.assertTrue(self.gate.snapshot()['blocked'])
            return {'adapter': 'mic'}
        with patch.object(claim, '_register_and_claim', side_effect=claimed) as operation:
            app._route_change('mic', 'start', 'http://hub.invalid', '192.0.2.1')
        operation.assert_called_once_with('http://hub.invalid', 'receiver', 'mic', '192.0.2.1:27183')
        self.assertFalse(self.gate.snapshot()['blocked'])

    def test_legacy_uncertain_claim_does_not_resume_or_retry(self):
        operation = Mock(side_effect=OSError('lost response'))
        with self.assertRaises(OSError):
            self.controls.legacy_microphone('start', operation, 'http://hub.invalid', '192.0.2.1')
        operation.assert_called_once()
        self.assertTrue(self.gate.snapshot()['blocked'])

    def test_stop_cancels_camera_start_not_yet_sent(self):
        self.poll()
        self.controls.handle(self.command(device='camera', mode='start'))
        self.controls.handle(self.command(device='camera', mode='stop', request_id='b'*32))
        self.controls.step()
        self.factory.assert_not_called()
        self.assertEqual(self.state('camera'), 'off')

    def test_microphone_stop_preempts_pending_start(self):
        self.poll()
        self.controls.handle(self.command(mode='start'))
        self.assertTrue(self.controls.handle(self.command(mode='stop', request_id='b'*32))['accepted'])
        self.hub.set_microphone.return_value = copy.deepcopy(self.mic)
        self.controls.step()
        self.assertEqual([c.args[0] for c in self.hub.set_microphone.call_args_list], ['stop'])
        self.assertTrue(self.gate.snapshot()['blocked'])

    def test_microphone_stop_during_remote_start_never_resumes_and_stops_once(self):
        self.poll()
        self.controls.handle(self.command(mode='start'))
        def started(*args):
            self.assertTrue(self.controls.handle(self.command(mode='stop', request_id='b'*32))['accepted'])
            self.mic.update(revision=5, route=dict(client_id='receiver', dest_host='192.0.2.1', dest_port=27183),
                            capture=dict(state='starting', last_frame_age=None))
            return copy.deepcopy(self.mic)
        self.hub.set_microphone.side_effect = started
        self.controls.step()
        self.assertTrue(self.gate.snapshot()['blocked'])
        self.assertEqual(self.state(), 'stopping')
        self.hub.set_microphone.side_effect = None
        self.hub.set_microphone.return_value = copy.deepcopy(self.mic)
        self.controls.step()
        self.assertEqual([c.args[0] for c in self.hub.set_microphone.call_args_list], ['start', 'stop'])
        self.assertTrue(self.gate.snapshot()['blocked'])

    def test_poll_spanning_legacy_start_cannot_publish_old_off(self):
        def during_camera():
            self.controls.legacy_microphone('start', lambda: None, 'http://hub.invalid', '192.0.2.1')
            return None
        self.hub.camera_route.side_effect = during_camera
        self.controls.poll()
        self.assertNotEqual(self.state(), 'off')

    def test_confirmed_preflight_camera_failure_allows_explicit_retry_only(self):
        self.controls.camera = self.camera
        self.camera.value.update(state='error', busy=False, retry_safe=True)
        self.poll()
        self.assertFalse(self.controls.handle(self.command(device='camera'))['accepted'])
        self.assertTrue(self.controls.handle(self.command(device='camera', mode='start', request_id='b'*32))['accepted'])
        self.controls.step()
        self.camera.start.assert_called_once()

    def test_closed_controller_never_activates(self):
        self.poll()
        self.controls.close()
        self.assertFalse(self.controls.handle(self.command())['accepted'])
        self.hub.set_microphone.assert_not_called()


if __name__ == '__main__':
    unittest.main()
