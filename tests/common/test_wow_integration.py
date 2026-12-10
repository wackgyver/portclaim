"""Offline WoW deck integration: no game files, input devices or audio."""
import base64
import io
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from proto import control_surface as wire
from client.common import wow_session, wow_icons
from client.common.control_surface import SurfaceError
from client.common.control_surface_receiver import Receiver
from client.linux import wow_input

real_extract_icons = wow_icons.extract_icons


def jpeg(size=(64, 64)):
    from PIL import Image
    out = io.BytesIO()
    Image.new('RGB', size, (24, 100, 160)).save(out, format='JPEG')
    return base64.b64encode(out.getvalue()).decode('ascii')


class ProfileTests(unittest.TestCase):
    def test_schema_one_remains_media_only(self):
        p = wire.default_profile('akp03e_v2')
        self.assertEqual(wire.validate_profile(p), p)
        p['bindings']['button_1'] = 'wow.macro.1'
        with self.assertRaises(ValueError): wire.validate_profile(p)

    def test_fixed_board_and_explicit_single_dial(self):
        p = wire.default_wow_profile()
        self.assertFalse(any(a == 'wow.dictate' for a in p['bindings'].values()))
        p['bindings']['knob_3.press'] = 'wow.dictate'
        self.assertEqual(wire.validate_profile(p), p)
        p['bindings']['knob_1.press'] = 'wow.dictate'
        with self.assertRaises(ValueError): wire.validate_profile(p)
        p = wire.default_wow_profile(); p['bindings']['button_1'] = 'wow.macro.2'
        with self.assertRaises(ValueError): wire.validate_profile(p)
        p = wire.default_wow_profile(); p['bindings']['knob_1.left'] = 'wow.dictate'
        with self.assertRaises(ValueError): wire.validate_profile(p)

    def test_profile_bounds_and_model(self):
        p = wire.default_wow_profile(); p['wow']['macros'][0] = '\n'
        with self.assertRaises(ValueError): wire.validate_profile(p)
        p = wire.default_wow_profile(); p['wow']['install_root'] = 'x' * 2049
        with self.assertRaises(ValueError): wire.validate_profile(p)
        p = wire.default_wow_profile(); p['model'] = 'n3'
        with self.assertRaises(ValueError): wire.validate_profile(p)

    def test_images_bound_headers_slots_and_dimensions(self):
        good = {str(n): jpeg() for n in range(1, 7)}
        self.assertEqual(wire.validate_images(good), good)
        for bad in ({'7': jpeg()}, {'1': '/9j/2Q=='}, {'1': jpeg((60, 60))},
                    {'1': '!' * 30}, {'1': 'a' * 6000}, {'1': base64.b64encode(b'not jpeg').decode()}):
            with self.subTest(bad=list(bad)), self.assertRaises(ValueError):
                wire.validate_images(bad)

    def test_action_router_one_press_not_hold_or_release(self):
        p = wire.default_wow_profile(); p['bindings']['knob_2.press'] = 'wow.dictate'
        router = wire.ActionRouter(p)
        event = {'kind': 'button', 'control': 'button_1', 'state': 1}
        self.assertEqual(router.accept(event), 'wow.macro.1')
        self.assertIsNone(router.accept(event))
        self.assertIsNone(router.accept({**event, 'state': 0}))
        self.assertEqual(router.accept({**event, 'control': 'knob_2'}), 'wow.dictate')


class PrepareTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(wow_session.sys, 'platform', 'linux'))
        self.scan = self.enterContext(patch.object(wow_session.wow, 'scan_macros', return_value={}))
        self.resolve = self.enterContext(patch.object(wow_session.wow, 'resolve_macros', return_value=[None] * 6))
        self.verify = self.enterContext(patch.object(wow_session.wow, 'verify_addon'))
        self.extract = self.enterContext(patch.object(wow_icons, 'extract_icons'))
        self.keys = self.enterContext(patch.object(wow_input, 'require_function_keys'))
        self.p = wire.default_wow_profile()

    def test_mapped_keymap_hold_precedes_claim_and_icon_work(self):
        self.keys.side_effect = ValueError('keymap not verified')
        with self.assertRaisesRegex(SurfaceError, 'keymap not verified'):
            wow_session.prepare(self.p, False)
        self.extract.assert_not_called()

    def test_observe_no_addon_activation_or_sink_or_icons_when_empty(self):
        self.assertEqual(wow_session.prepare(self.p, True), ([None] * 6, {}))
        self.verify.assert_not_called(); self.extract.assert_not_called()

    def test_mapped_preflight_rejects_stale_export(self):
        self.verify.side_effect = ValueError('stale; apply and reload')
        with self.assertRaisesRegex(SurfaceError, 'stale'):
            wow_session.prepare(self.p, False)
        self.extract.assert_not_called()

    def test_images_only_no_game_account_payload(self):
        self.resolve.return_value = [{'icon': 123}] + [None] * 5
        with tempfile.TemporaryDirectory() as d:
            image = Path(d) / '123.jpg'; image.write_bytes(base64.b64decode(jpeg()))
            self.extract.return_value = {'icons': {'123': {'jpeg': str(image)}}, 'missing': []}
            records, images = wow_session.prepare(self.p, False)
        self.assertEqual(list(images), ['1'])
        self.verify.assert_called_once()
        self.assertEqual(wow_session.sink_factory(records)().enabled, {'wow.macro.1'})

    def test_icon_timeout_and_invalid_ids_are_safe_errors(self):
        for ids in ([True], [0], [[]], list(range(1, 66))):
            with self.assertRaises(ValueError): real_extract_icons('/not-needed', ids)
        import subprocess
        with tempfile.TemporaryDirectory() as d, patch.object(wow_icons.subprocess, 'run', side_effect=subprocess.TimeoutExpired('fake', 45)):
            with self.assertRaisesRegex(ValueError, 'timed out'):
                real_extract_icons(d, [123])


class ReceiverPreparationTests(unittest.TestCase):
    def setUp(self):
        from tests.common.test_control_surface_client import TARGET, LEASE, snapshot
        self.target = TARGET
        self.client, self.sink = Mock(), Mock()
        self.client.snapshot.return_value = snapshot(model='akp03e_v2', schema=3, capture_available=True)
        self.client.claim.return_value = LEASE
        self.client.release.return_value = {'released': True}
        self.client.stream.return_value = io.BytesIO()
        self.enterContext(patch.object(wow_session, 'prepare', return_value=([None] * 6, {})))
        self.factory = self.enterContext(patch.object(wow_session, 'sink_factory', return_value=Mock(return_value=self.sink)))

    def test_effective_keyboard_failure_is_before_hub_claim(self):
        self.sink.prepare.side_effect = ValueError('effective map rejected')
        r = Receiver(self.client, self.target, wire.default_wow_profile(), observe_only=False)
        r.start(); r.thread.join(2)
        self.assertFalse(r.thread.is_alive())
        self.client.claim.assert_not_called()
        self.sink.close.assert_called_once()
        self.assertIn('effective map rejected', r.status()[0])

    def test_wow_observe_has_no_neutral_keyboard(self):
        r = Receiver(self.client, self.target, wire.default_wow_profile(), observe_only=True)
        r.start(); r.thread.join(2)
        self.assertFalse(r.thread.is_alive())
        self.factory.return_value.assert_not_called()
        self.sink.prepare.assert_not_called()
        self.client.claim.assert_called_once()

    def test_stop_cleanup_cannot_race_keyboard_preparation(self):
        entered, go, cleanup_entered = threading.Event(), threading.Event(), threading.Event()
        r = Receiver(self.client, self.target, wire.default_wow_profile(), observe_only=False)
        def prepare(**kwargs):
            self.assertTrue(r.inject_lock.locked())
            self.assertIs(kwargs['stop_event'], r.stop_event)
            entered.set()
            self.assertTrue(go.wait(2))
        self.sink.prepare.side_effect = prepare
        r.start()
        try:
            self.assertTrue(entered.wait(1))
            r.stop()
            def cleanup():
                cleanup_entered.set()
                r._close_local(1)
            closer = threading.Thread(target=cleanup)
            closer.start(); self.assertTrue(cleanup_entered.wait(1))
            self.sink.close.assert_not_called()
        finally:
            go.set(); r.thread.join(2)
        closer.join(2)
        self.assertFalse(r.thread.is_alive() or closer.is_alive())
        self.client.claim.assert_not_called()
        self.sink.close.assert_called_once()
        self.assertFalse(r.cleanup_failed)


class SinkTests(unittest.TestCase):
    def setUp(self):
        self.device = Mock()
        self.native = Mock(return_value=self.device)
        self.enterContext(patch.dict('sys.modules', {'evdev': SimpleNamespace(UInput=self.native)}))
        self.guard = self.enterContext(patch.object(wow_input, 'require_function_keys'))
        self.keyboard_guard = Mock()
        self.keyboard_guard.registered.return_value = True
        self.enterContext(patch.object(wow_input.wow_keyboard, 'Guard', return_value=self.keyboard_guard))

    def test_default_keymap_hold_does_not_emit_or_create_keyboard(self):
        self.guard.side_effect = ValueError('keymap missing')
        sink = wow_input.Sink((1,), focus=lambda: 'wow')
        with self.assertRaisesRegex(ValueError, 'keymap'):
            sink.tap('wow.macro.1')
        self.native.assert_not_called()

    def test_inert_and_no_foreground_no_input(self):
        sink = wow_input.Sink((1,), focus=lambda: None)
        self.native.assert_not_called()
        sink.tap('wow.macro.1'); sink.tap('wow.dictate'); sink.close()
        self.native.assert_not_called()

    def test_fixed_single_press_release_no_enter_or_unassigned_slot(self):
        sink = wow_input.Sink((1,), focus=lambda: ('window', 42))
        sink.tap('wow.macro.2'); self.native.assert_not_called()
        sink.tap('wow.macro.1')
        self.assertEqual(self.device.write.call_args_list[0].args, (1, 183, 1))
        self.assertEqual(self.device.write.call_args_list[1].args, (1, 183, 0))
        self.assertNotIn(28, self.native.call_args.args[0][1])
        sink.close(); self.device.close.assert_called_once()

    def test_focus_change_between_check_and_press_prevents_press(self):
        focus = Mock(side_effect=['wow', None])
        sink = wow_input.Sink((1,), focus=focus); sink.tap('wow.macro.1')
        self.device.write.assert_not_called(); sink.close()

    def test_failed_press_attempts_release(self):
        self.device.write.side_effect = [OSError('fake'), None]
        sink = wow_input.Sink((1,), focus=lambda: 'wow')
        with self.assertRaises(OSError): sink.tap('wow.macro.1')
        self.assertEqual(self.device.write.call_args_list[-1].args, (1, 183, 0))
        self.device.write.side_effect = None; sink.close()

    def test_focus_uses_compositor_not_stale_xwayland_properties(self):
        guard = Mock()
        guard.active_window.return_value = {'address': '0x1', 'pid': 999, 'class': 'terminal', 'xwayland': False}
        self.assertIsNone(wow_input.wow_focus(guard))
        guard.active_window.side_effect = ValueError('guard failed')
        with self.assertRaisesRegex(ValueError, 'guard failed'):
            wow_input.wow_focus(guard)

    def test_neutral_preparation_and_close_emit_no_keys(self):
        sink = wow_input.Sink((1,), focus=lambda: 'wow')
        sink.prepare()
        self.keyboard_guard.preflight.assert_called_once()
        self.keyboard_guard.registered.assert_called_once()
        self.device.write.assert_not_called()
        sink.close()
        self.device.write.assert_not_called()
        self.device.syn.assert_not_called()

    def test_effective_map_failure_prevents_key_and_recreation(self):
        self.keyboard_guard.registered.side_effect = ValueError('wrong effective map')
        sink = wow_input.Sink((1,), focus=lambda: 'wow')
        with self.assertRaisesRegex(ValueError, 'effective map'):
            sink.prepare()
        self.device.write.assert_not_called()
        sink.close()
        with self.assertRaises(ValueError): sink.prepare()
        self.native.assert_called_once()

    def test_cancelled_preparation_opens_no_keyboard(self):
        stop = threading.Event(); stop.set()
        sink = wow_input.Sink((1,), focus=lambda: 'wow')
        with self.assertRaisesRegex(ValueError, 'cancelled'):
            sink.prepare(stop_event=stop)
        self.native.assert_not_called()

    def test_receiver_cleanup_clears_private_voice_snapshot(self):
        receiver = Receiver.__new__(Receiver)
        receiver.inject_lock = threading.Lock(); receiver.lock = threading.Lock()
        receiver._voice = ('draft', 'SYNTHETIC PRIVATE TEST')
        receiver.cleanup_failed = False; receiver.sink = Mock()
        self.assertTrue(receiver._close_local())
        self.assertEqual(receiver.voice_snapshot(), ('closed', ''))


if __name__ == '__main__':
    unittest.main()
