"""First-class device controls without display, network, profiles, or drivers."""
import unittest
from unittest.mock import Mock, patch

from client import ui, minikey_ui
from tests.common.test_storage_ui import Variable, Widget


def inventory(*, schema=2, enabled=True, present=True):
    # Three HID interfaces still mean one selectable physical device category.
    return {"devices": ([{"vid": "1189", "pid": "8890", "adapters": [], "kind": "hid"}] * 3
                        if present else []),
            "routes": {}, "capabilities": {"minikey": {"schema": schema, "enabled": enabled}}}


def mini(payload):
    labels, meta = ui.device_controls(payload)
    matches = [label for label in labels if meta[label]["adapter"] == "minikey"]
    assert len(matches) == 1
    return matches[0], meta[matches[0]]


class InventoryTests(unittest.TestCase):
    def test_old_hub_empty_adapters_still_shows_present_mini(self):
        payload = inventory()
        del payload["capabilities"]
        label, meta = mini(payload)
        self.assertIn("present", label)
        self.assertIn("hub update required", label)
        self.assertTrue(meta["present"])
        self.assertFalse(meta["available"])
        self.assertIn("hub update required", mini(inventory(schema=1))[0])

    def test_disabled_available_and_absent_are_independent(self):
        label, meta = mini(inventory(enabled=False))
        self.assertIn("present — disabled on hub", label)
        self.assertFalse(meta["available"])
        label, meta = mini(inventory())
        self.assertIn("present — inspect to use", label)
        self.assertTrue(meta["available"])
        self.assertNotIn("compatible", label)
        label, meta = mini(inventory(present=False))
        self.assertIn("not on hub", label)
        self.assertFalse(meta["present"])
        self.assertFalse(meta["available"])
        self.assertIn("not on hub — disabled on hub", mini(inventory(present=False, enabled=False))[0])

    def test_adapter_name_alone_cannot_establish_physical_presence(self):
        payload = inventory(present=False)
        payload['devices'] = [{'adapters': ['minikey'], 'vid': '0000', 'pid': '0000'}]
        self.assertFalse(mini(payload)[1]['present'])

    def test_unknown_or_malformed_capability_never_grants_availability(self):
        for cap in (None, [], {}, {'schema': True, 'enabled': True}, {'schema': 2, 'enabled': 'true'}):
            payload = inventory()
            payload['capabilities']['minikey'] = cap
            self.assertFalse(mini(payload)[1]['available'])

    def test_offline_is_unknown_not_missing_and_keeps_catalog(self):
        label, meta = mini(None)
        self.assertIn("unknown — hub offline", label)
        self.assertIsNone(meta["present"])
        self.assertFalse(meta["online"])
        self.assertFalse(meta["available"])
        self.assertEqual(len(ui.device_controls(None)[0]), len(ui.SUPPORTED))

    def test_poll_uses_only_existing_inventory_get_and_clears_stale_data(self):
        app = ui.ReceiverApp.__new__(ui.ReceiverApp)
        app.hub_var = Variable(value='hub.test')
        with patch.object(ui.claim, 'request', return_value=inventory()) as request:
            labels, meta = app._inventory()
            request.assert_called_once_with('http://hub.test:27180', 'GET', '/v1/devices')
        self.assertEqual(len(app._last_devices), 3)
        for failure in (OSError('offline'), SystemExit('offline')):
            with patch.object(ui.claim, 'request', side_effect=failure) as request:
                labels, meta = app._inventory()
                request.assert_called_once()
            self.assertEqual(app._last_devices, [])
            self.assertTrue(all(not value['online'] for value in meta.values()))
            self.assertIn('minikey', [value['adapter'] for value in meta.values()])


class StyleTests(unittest.TestCase):
    def test_readonly_fields_keep_dark_contrast_in_clam(self):
        app = ui.ReceiverApp.__new__(ui.ReceiverApp)
        app.root = Mock()
        with patch.object(ui.ttk, 'Style') as factory:
            app._build_style()
        mapping = next(call.kwargs for call in factory.return_value.map.call_args_list
                       if call.args == ('TCombobox',))
        self.assertIn(('readonly', ui.ROW), mapping['fieldbackground'])
        self.assertIn(('readonly', ui.FG), mapping['foreground'])
        app.root.option_add.assert_any_call('*TCombobox*Listbox.foreground', ui.FG)


class CatalogWidget(Widget):
    pack_forget = Widget.noop

    def __setitem__(self, key, value):
        self.options[key] = value

    def create_window(self, *args, **kwargs):
        return 1

    def bbox(self, *args):
        return (0, 0, 600, 800)

    itemconfigure = Widget.noop


class PaneTests(unittest.TestCase):
    def setUp(self):
        self.app = ui.ReceiverApp.__new__(ui.ReceiverApp)
        app = self.app
        app.root = CatalogWidget()
        app.pane_host = CatalogWidget(app.root)
        app.panes = {key: CatalogWidget(app.pane_host) for key, _ in ui.SUPPORTED}
        app.hub_var = Variable(value='http://hub.test:27180')
        app.device_var = Variable()
        app.device_combo = CatalogWidget(app.root)
        app.claim_btn = CatalogWidget(app.root)
        app.minikey_editor = None
        app._minikey_opened = False
        app.minikey_quick_stop = CatalogWidget(app.root)
        for module, names in ((ui.tk, ('Canvas',)),
                              (ui.ttk, ('Frame', 'Label', 'Button', 'Scrollbar'))):
            for name in names:
                self.enterContext(patch.object(module, name, CatalogWidget))
        app._build_minikey_pane()
        self.factory = self.enterContext(patch.object(minikey_ui, 'MiniKeyEditor', autospec=True))
        self.factory.return_value.window = Mock()
        app.hub_var.trace_add('write', app._minikey_hub_changed)
        app._device_meta = ui.device_controls(inventory())[1]
        self.select('minikey')

    def select(self, adapter):
        label = next(label for label, value in self.app._device_meta.items() if value['adapter'] == adapter)
        self.app.device_var.set(label)

    def test_selecting_pane_constructs_only_editor_and_reuses_it(self):
        app = self.app
        with patch.object(ui.claim, '_register_and_claim') as claim, patch.object(ui.claim, 'request') as request:
            app._show_pane()
            self.select('webcam'); app._show_pane()
            self.select('minikey'); app._show_pane()
        self.factory.assert_called_once_with(app.minikey_host, 'http://hub.test:27180')
        editor = self.factory.return_value
        editor.set_inventory_available.assert_called_once_with(True)
        editor._inspect.assert_not_called()
        editor._start_media.assert_not_called()
        editor.close.assert_not_called()
        request.assert_not_called(); claim.assert_not_called()
        self.assertEqual(app.claim_btn.options['state'], 'disabled')

    def test_direct_generic_dispatch_cannot_activate_mini(self):
        with patch.object(ui.claim, '_register_and_claim') as claim, patch.object(ui.claim, 'request') as request:
            self.app._claim_selected()
        claim.assert_not_called(); request.assert_not_called(); self.factory.assert_not_called()
        self.assertNotIn('minikey', ui.claim.CONNECT)
        self.assertNotIn('minikey', ui.claim.DEFAULT_PORTS)

    def test_bulk_connect_dispatch_never_activates_mini(self):
        app = self.app
        app._busy = False
        app.client_id = 'test-receiver'
        app._dest_host = Mock(return_value='192.0.2.20')
        app.root.after = Mock()
        with patch.object(ui.claim, 'request', return_value={'routes': {}}), \
                patch.object(ui.claim, '_start_sidestick'), patch.object(ui.claim, '_start_xbox_sink'), \
                patch.object(ui.claim, '_register_and_claim') as register, \
                patch.object(ui.threading, 'Thread') as thread:
            app._toggle_connect()
            thread.call_args.kwargs['target']()
        self.assertEqual([call.args[2] for call in register.call_args_list], list(ui.claim.CONNECT))
        self.assertNotIn('minikey', [call.args[2] for call in register.call_args_list])
        self.factory.assert_not_called()

    def test_changed_hub_never_replaces_editor_and_close_reopen_is_explicit(self):
        app = self.app
        app._show_pane()
        editor = self.factory.return_value
        app.hub_var.set('other.test')
        editor.set_receiver_hub.assert_called_once_with('http://other.test:27180')
        app._stop_minikey_media()
        editor._stop_media.assert_called_once()
        app._close_minikey_editor()
        editor.close.assert_called_once()
        app._show_pane()
        self.assertEqual(self.factory.call_count, 1)  # Poll/selection cannot reopen a closed editor.
        self.assertIsNone(app.minikey_editor)
        app._open_minikey_editor()
        self.assertEqual(self.factory.call_count, 2)
        self.factory.assert_called_with(app.minikey_host, 'http://other.test:27180')

    def test_offline_refresh_preserves_selection_and_editor_not_stale_capability(self):
        app = self.app
        app._show_pane()
        editor = self.factory.return_value
        with patch.object(ui.claim, 'request', side_effect=OSError('offline')):
            app._refresh_devices()
        self.assertEqual(app._selected_adapter(), 'minikey')
        self.assertIn('unknown — hub offline', app.device_var.get())
        self.assertIn('unknown — hub offline', app.minikey_inventory.options['text'])
        editor.set_inventory_available.assert_called_with(False)
        editor.close.assert_not_called()
        self.assertEqual(self.factory.call_count, 1)
        self.assertEqual(app.minikey_quick_stop.options['state'], 'normal')

    def test_first_selection_offline_still_opens_offline_editor(self):
        self.app._device_meta = ui.device_controls(None)[1]
        self.select('minikey')
        self.app._show_pane()
        self.factory.assert_called_once()
        self.factory.return_value.set_inventory_available.assert_called_once_with(False)

    def test_generic_claim_unavailable_when_missing_or_offline(self):
        for payload in (inventory(present=False), None):
            self.app._device_meta = ui.device_controls(payload)[1]
            self.select('magictrackpad')
            self.app._show_pane()
            self.assertEqual(self.app.claim_btn.options['state'], 'disabled')


if __name__ == '__main__':
    unittest.main()
