"""Connect-only fake UI: no real network, app launch, input sink or device."""
import os
import threading
import unittest
from unittest.mock import Mock, patch

from client import surface_connection_ui as ui
from client.common.opendeck import STATES
from proto import control_surface as wire
from tests.common.test_control_surface_client import snapshot
from tests.common.test_control_surface_ui import Widget
from tests.common.test_storage_ui import Variable


def available():
    value = snapshot(model='akp03e_v2', schema=3, qualified=False, capture_available=True)
    value['output'] = wire.OUTPUT_CAPABILITIES
    return value


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        for name in ('Frame', 'Label', 'Button'):
            self.enterContext(patch.object(ui.ttk, name, Widget))
        self.enterContext(patch.object(ui.tk, 'StringVar', Variable))
        self.enterContext(patch.object(ui.sys, 'platform', 'linux'))
        self.enterContext(patch.dict(os.environ, {'USB_LOOM_TOKEN': 'private-test-token'}))
        self.enterContext(patch.object(ui, 'mapped_action_block_reason', return_value=''))
        self.factory = self.enterContext(patch.object(ui, 'SurfaceClient', autospec=True))
        self.factory.return_value.snapshot.return_value = available()
        self.relay = self.enterContext(patch.object(ui, 'RelayReceiver', autospec=True))
        self.relay.return_value.thread = Mock()
        self.relay.return_value.thread.is_alive.return_value = True
        self.relay.return_value.status.return_value = (STATES['active'], 43)
        self.app = ui.SurfaceConnection(None, 'http://hub.test:27180')
        self.addCleanup(self.app.close)

    def poll(self):
        self.app.window.callbacks.pop(self.app._after_id)()

    def finish(self):
        row = self.app._events.get(timeout=2)
        self.app._events.put_nowait(row)
        self.poll()

    def test_constructor_has_one_button_and_no_io_or_mapping_widgets(self):
        self.poll()
        self.factory.assert_not_called(); self.relay.assert_not_called()
        children = self.app.window.winfo_children()
        buttons = [w for w in children if 'command' in w.options]
        self.assertEqual([w.options['text'] for w in buttons], ['Connect'])
        text = ' '.join(w.options.get('text', '') for w in children)
        for unwanted in ('Inspect hub', 'profile', 'WoW', 'Import', 'Export', 'Open OpenDeck', 'Key 1'):
            self.assertNotIn(unwanted, text)
        self.assertIn('50%', text)
        self.assertIn('clears', text)

    def test_one_click_freshly_resolves_exact_unique_device_and_stays_connected(self):
        self.app.toggle(); self.finish()
        self.factory.return_value.snapshot.assert_called_once()
        self.relay.assert_called_once_with('http://hub.test:27180', 'private-test-token',
                                         {'connection_id': '6-1', 'generation': 'a' * 64})
        self.relay.return_value.start.assert_called_once()
        self.assertEqual(self.app.connect_btn.options['text'], 'Disconnect')
        self.assertEqual(self.app.status.get(), 'Connected to OpenDeck.')
        for _ in range(30):
            self.poll()
        self.factory.return_value.snapshot.assert_called_once()
        self.relay.return_value.stop.assert_not_called()
        self.relay.return_value.start.assert_called_once()

    def test_failed_preflight_never_claims_and_has_actionable_status(self):
        cases = []
        value = available(); value['busy'] = True; cases.append((value, 'already in use'))
        value = available(); value['devices'] = []; cases.append((value, 'No supported'))
        value = available(); value['devices'].append({**value['devices'][0], 'connection_id': '6-2'})
        cases.append((value, 'More than one'))
        value = available(); value.pop('output'); cases.append((value, 'two-way'))
        value = available(); value['available'] = False; value['reason'] = 'Surface output unconfirmed; inspect worker state'
        cases.append((value, 'Display update failed'))
        for value, expected in cases:
            self.factory.return_value.snapshot.return_value = value
            self.app.toggle(); self.finish()
            self.assertIn(expected, self.app.status.get())
            self.assertEqual(self.app.connect_btn.options['text'], 'Connect')
        self.relay.assert_not_called()

    def test_disconnect_waits_for_actual_terminal_receipt_and_does_not_reconnect(self):
        self.app.toggle(); self.finish()
        self.app.toggle()
        self.assertEqual(self.app.status.get(), 'Disconnecting…')
        self.relay.return_value.stop.assert_called_once()
        self.relay.return_value.status.return_value = (STATES['uncertain'], 43)
        self.relay.return_value.thread.is_alive.return_value = False
        self.poll()
        self.assertIn('unconfirmed', self.app.status.get())
        for _ in range(10):
            self.poll()
        self.relay.return_value.start.assert_called_once()
        self.assertEqual(self.app.connect_btn.options['text'], 'Connect')
        self.factory.return_value.snapshot.assert_called_once()

    def test_cancel_during_discovery_discards_result_without_activation(self):
        entered, finish = threading.Event(), threading.Event()
        def wait():
            entered.set(); self.assertTrue(finish.wait(2)); return available()
        self.factory.return_value.snapshot.side_effect = wait
        self.app.toggle(); self.assertTrue(entered.wait(1))
        self.app.stop(); finish.set(); self.finish()
        self.factory.return_value.cancel.assert_called_once()
        self.relay.assert_not_called()
        self.assertEqual(self.app.status.get(), 'Disconnected.')

    def test_discovery_thread_never_owns_tk_and_close_does_not_wait(self):
        with patch.object(ui.threading, 'Thread') as thread:
            self.app.toggle()
            work = thread.call_args.kwargs['target']
        self.assertNotIn('self', work.__code__.co_freevars)
        self.app.close(); work()
        self.app._poll()
        self.factory.return_value.snapshot.assert_not_called()
        self.relay.assert_not_called()
        self.assertTrue(self.app.window.destroyed)

    def test_hub_change_cancels_without_retargeting_existing_owner(self):
        self.app.toggle(); self.finish()
        self.app.set_receiver_hub('http://other.test')
        self.relay.return_value.stop.assert_called_once()
        self.relay.return_value.thread.is_alive.return_value = False
        self.relay.return_value.status.return_value = (STATES['stopped'], 0)
        self.poll(); self.app.toggle()
        self.assertIn('Hub address changed', self.app.status.get())
        self.relay.assert_called_once()
        self.assertEqual(self.app.connect_btn.options['state'], 'disabled')

    def test_invalid_hub_and_legacy_cleanup_gate_do_not_create_clients(self):
        with patch.object(ui, 'mapped_action_block_reason', return_value='unconfirmed'):
            self.app.toggle()
        self.assertIn('cleanup', self.app.status.get())
        self.factory.assert_not_called()
        other = ui.SurfaceConnection(None, 'http://user:private-secret@hub')
        try:
            other.toggle()
            self.assertNotIn('private-secret', other.status.get())
            self.assertEqual(other.connect_btn.options['state'], 'disabled')
            self.factory.assert_not_called()
        finally:
            other.close()


if __name__ == '__main__':
    unittest.main()
