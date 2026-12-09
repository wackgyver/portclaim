"""Mocked integrated mapper UI; no display, network, profiles or hardware."""
import os
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from client import minikey_ui as ui
from client.ui import ReceiverApp
from proto.minikey import ACTIONS, MiniKeyError, default_profile
from tests.common.test_storage_ui import Variable, Widget
from tests.common.test_minikey import snapshot


class MiniKeyUITests(unittest.TestCase):
    def setUp(self):
        for module, names in ((ui.tk, ("Toplevel", "Text")),
                              (ui.ttk, ("Frame", "Label", "Button", "Combobox", "Scrollbar"))):
            for name in names:
                self.enterContext(patch.object(module, name, Widget))
        self.enterContext(patch.object(ui.tk, "StringVar", Variable))
        self.enterContext(patch.dict(os.environ, {"USB_LOOM_TOKEN": "test-token"}))
        self.factory = self.enterContext(patch.object(ui, "MiniKeyClient", autospec=True))
        self.factory.return_value.snapshot.return_value = snapshot()
        self.load = self.enterContext(patch.object(ui, "load_profile"))
        self.save = self.enterContext(patch.object(ui, "save_profile"))
        self.app = ui.MiniKeyWindow(None, "http://hub.test:27180")
        self.addCleanup(self.app.close)

    def poll(self):
        self.app.window.callbacks.pop(self.app._after_id)()

    def finish(self):
        # Completion signal is the bounded queue, not a Tk callback from the worker.
        result = self.app._events.get(timeout=2)
        self.app._events.put_nowait(result)
        self.poll()

    def test_constructor_and_idle_do_no_io(self):
        self.factory.assert_not_called()
        self.load.assert_not_called()
        self.save.assert_not_called()
        self.poll()
        self.factory.assert_not_called()
        self.assertEqual(self.app.apply_btn.options["state"], "disabled")
        self.app._apply()
        self.factory.assert_not_called()

    def test_offline_preview_never_enables_apply_or_contacts_hub(self):
        self.app.variant.set("report3")
        self.app._preview()
        self.assertIn("01 12 b6", self.app.output.text)
        self.assertIn('"programming_allowed": false', self.app.output.text)
        self.assertEqual(self.app.apply_btn.options["state"], "disabled")
        self.factory.assert_not_called()
        self.save.assert_not_called()

    def test_change_invalidates_preview_and_invalid_variant_never_leaves_stale_packets(self):
        self.app.variant.set("report3")
        self.app._preview()
        self.app._changed()
        self.assertNotIn("01 12 b6", self.app.output.text)
        self.app.variant.set("report0")
        self.app.layer.set("2")
        self.app._preview()
        self.assertEqual(self.app.output.text, "No valid preview.")
        self.assertIn("no layer selector", self.app.status.get())

    def test_local_save_load_and_preset_are_explicit(self):
        profile = default_profile()
        profile["bindings"]["button_1"] = "mute"
        self.load.return_value = profile
        self.app._load()
        self.assertEqual(self.app._bindings["button_1"].get(), ACTIONS["mute"])
        self.app._save()
        self.save.assert_called_once_with(profile)
        self.app._preset()
        self.assertEqual(self.app._profile(), default_profile())
        self.assertEqual(self.save.call_count, 1)
        self.factory.assert_not_called()

    def test_bad_load_leaves_editor_unchanged(self):
        before = self.app._profile()
        self.load.side_effect = MiniKeyError("bad file")
        self.app._load()
        self.assertEqual(self.app._profile(), before)
        self.assertIn("bad file", self.app.status.get())

    def test_inspection_is_single_explicit_get_and_never_selects_variant(self):
        self.app._inspect()
        self.app._inspect()
        self.finish()
        self.factory.assert_called_once_with("http://hub.test:27180", "test-token")
        self.factory.return_value.snapshot.assert_called_once()
        self.assertIn("No MINI", self.app.inventory.get())
        self.assertEqual(self.app.variant.get(), "unverified")
        self.assertEqual(self.app.apply_btn.options["state"], "disabled")
        self.poll()
        self.factory.return_value.snapshot.assert_called_once()

    def test_old_hub_error_does_not_affect_offline_editor(self):
        self.factory.return_value.snapshot.side_effect = MiniKeyError("Hub update required")
        self.app._inspect()
        self.finish()
        self.assertIn("Hub update", self.app.inventory.get())
        self.app._preview()
        self.assertIn('"frames": []', self.app.output.text)

    def test_close_during_read_never_touches_destroyed_widgets(self):
        started, finish = threading.Event(), threading.Event()
        def read():
            started.set()
            self.assertTrue(finish.wait(2))
            return snapshot()
        self.factory.return_value.snapshot.side_effect = read
        self.app._inspect()
        self.assertTrue(started.wait(1))
        self.app.close()
        finish.set()
        self.app._events.get(timeout=2)
        self.app._poll()
        self.app.close()
        self.assertTrue(self.app.window.destroyed)

    def test_worker_closure_never_owns_tk_window_or_variables(self):
        with patch.object(ui.threading, "Thread") as factory:
            self.app._inspect()
            target = factory.call_args.kwargs["target"]
            self.assertEqual(set(target.__code__.co_freevars), {"fn", "events", "kind", "revision", "cancel", "args", "kwargs", "started"})
            self.assertNotIn(self.app, [cell.cell_contents for cell in target.__closure__])

    def test_close_tolerates_parent_interpreter_already_destroyed(self):
        with patch.object(self.app.window, "after_cancel", side_effect=ui.tk.TclError("destroyed")), \
                patch.object(self.app.window, "destroy", side_effect=ui.tk.TclError("destroyed")):
            self.app.close()
            self.app.close()
        self.assertTrue(self.app._closed)
        self.assertIsNone(self.app._after_id)

    def arm(self):
        self.app._devices = {'6-1': {'connection_id':'6-1', 'generation':'a'*64}}
        self.app._capabilities = {'apply_available':True, 'forwarding_available':True}
        self.app.target.set('6-1')
        self.app.variant.set('report3')
        profile = self.app._profile()
        proposal = {'operation':'b'*64, 'profile_sha256':'c'*64, 'target':self.app._selected(),
                    'profile':profile, 'total':15, 'expires_in':60}
        self.factory.return_value.prepare.return_value = proposal
        self.factory.return_value.apply.return_value = {'operation':'b'*64, 'profile_sha256':'c'*64,
                                                       'state':'reports-sent', 'completed':15, 'total':15}
        return proposal

    def test_prepare_requires_confirmation_and_apply_consumes_proposal(self):
        self.arm()
        self.app._prepare(); self.finish()
        self.factory.return_value.apply.assert_not_called()
        self.assertEqual(self.app.apply_btn.options['state'], 'normal')
        with patch.object(ui.messagebox, 'askyesno', return_value=False):
            self.app._apply()
        self.factory.return_value.apply.assert_not_called()
        with patch.object(ui.messagebox, 'askyesno', return_value=True) as confirm:
            self.app._apply(); self.finish()
        self.assertIn('NO configuration backup or verified rollback', confirm.call_args.args[1])
        self.factory.return_value.apply.assert_called_once_with('b'*64, 'c'*64, accept_no_backup=True)
        self.app._apply()
        self.assertEqual(self.factory.return_value.apply.call_count, 1)

    def test_profile_or_target_changes_invalidate_confirmation(self):
        self.arm(); self.app._prepare(); self.finish()
        self.app._bindings['button_1'].set(ACTIONS['mute'])
        with patch.object(ui.messagebox, 'askyesno') as ask:
            self.app._apply()
        ask.assert_not_called(); self.factory.return_value.apply.assert_not_called()
        self.assertIsNone(self.app._prepared)

    def test_expiry_rechecked_after_modal_confirmation(self):
        self.arm(); self.app._prepare(); self.finish()
        def delay(*args, **kwargs):
            self.app._prepared['until'] = time.monotonic()-1
            return True
        with patch.object(ui.messagebox, 'askyesno', side_effect=delay):
            self.app._apply()
        self.factory.return_value.apply.assert_not_called()
        self.assertIn('expired during', self.app.status.get())

    def test_queue_delay_does_not_extend_prepare_deadline(self):
        proposal = self.arm()
        self.app._events.put(('prepare', self.app._revision, time.monotonic()-120, proposal, None))
        self.poll()
        self.assertEqual(self.app.apply_btn.options['state'], 'disabled')

    def test_inspection_never_selects_single_device_automatically(self):
        self.arm()
        response = {**snapshot(), 'schema':2, 'apply_available':True, 'forwarding_available':True,
                    'busy':False, 'last_apply':None, 'devices':list(self.app._devices.values())}
        self.factory.return_value.snapshot.return_value = response
        self.app._inspect(); self.finish()
        self.assertEqual(self.app.target.get(), '')
        self.assertEqual(self.app.prepare_btn.options['state'], 'disabled')

    def test_closed_window_cancels_not_yet_started_worker(self):
        self.arm()
        with patch.object(ui.threading, 'Thread') as factory:
            self.app._prepare()
            target = factory.call_args.kwargs['target']
            self.app.close(); target()
        self.factory.return_value.prepare.assert_not_called()

    def test_embedded_editor_constructor_and_close_are_local_only(self):
        app = ui.MiniKeyEditor(None, 'http://hub.test:27180')
        try:
            self.assertEqual(app.target.get(), '')
            app._preview()
            self.factory.assert_not_called()
            self.load.assert_not_called()
            self.save.assert_not_called()
            media = app._media = Mock()
            app.close()
            media.stop.assert_called_once()
            self.assertTrue(app.window.destroyed)
        finally:
            app.close()

    def test_hub_change_revokes_proposal_and_blocks_direct_calls_but_not_stop(self):
        self.arm(); self.app._prepare(); self.finish()
        client = self.factory.return_value
        client.reset_mock()
        self.app.set_receiver_hub('http://other.test')
        self.assertEqual(self.app._hub, 'http://hub.test:27180')
        self.assertIsNone(self.app._prepared)
        self.assertEqual(self.app.target.get(), '')
        self.assertIn('Close/reopen', self.app.origin_status.get())
        self.app._inspect(); self.app._prepare(); self.app._apply(); self.app._start_media()
        self.assertEqual(client.mock_calls, [])
        media = self.app._media = Mock()
        self.app._stop_media()
        media.stop.assert_called_once()
        self.app._preview()
        self.assertIn('OFFLINE CANDIDATE', self.app.output.text)
        self.app.set_receiver_hub('http://hub.test:27180')
        self.assertTrue(self.app._hub_changed)  # No temporary-change loophole.

    def test_hub_change_during_confirmation_cannot_apply(self):
        self.arm(); self.app._prepare(); self.finish()
        def changed(*args, **kwargs):
            self.app.set_receiver_hub('http://other.test')
            return True
        with patch.object(ui.messagebox, 'askyesno', side_effect=changed):
            self.app._apply()
        self.factory.return_value.apply.assert_not_called()

    def test_late_inspect_result_cannot_restore_changed_hub_targets(self):
        self.arm()
        response = {**snapshot(), 'devices': list(self.app._devices.values())}
        revision = self.app._revision
        self.app.set_receiver_hub('http://other.test')
        self.app._events.put(('inspect', revision, time.monotonic(), response, None))
        self.poll()
        self.assertEqual(self.app._devices, {})
        self.assertEqual(self.app.target.get(), '')
        self.assertEqual(self.app.inspect_btn.options['state'], 'disabled')

    def test_inventory_loss_revokes_live_controls_without_stopping_media(self):
        self.arm(); self.app._prepare(); self.finish()
        media = self.app._media = Mock()
        self.app.set_inventory_available(False)
        self.assertIsNone(self.app._prepared)
        self.assertEqual(self.app._capabilities, {})
        self.assertEqual(self.app.target.get(), '')
        self.assertEqual(self.app.stop_btn.options['state'], 'normal')
        media.stop.assert_not_called()
        self.app.set_inventory_available(True)
        self.assertEqual(self.app.prepare_btn.options['state'], 'disabled')
        self.assertEqual(self.app.start_btn.options['state'], 'disabled')

    def test_disabled_hub_can_still_be_inspected_without_enabling_operations(self):
        self.arm()
        devices = list(self.app._devices.values())
        self.app.set_inventory_available(False)
        self.factory.return_value.snapshot.return_value = {
            **snapshot(), 'schema': 2, 'devices': devices, 'apply_available': False,
            'forwarding_available': False, 'busy': False, 'last_apply': None}
        self.app._inspect(); self.finish()
        self.assertIn('6-1', self.app._devices)
        self.assertIn('operations disabled', self.app.inventory.get())
        self.app.target.set('6-1'); self.app._controls()
        self.assertEqual(self.app.prepare_btn.options['state'], 'disabled')
        self.assertEqual(self.app.start_btn.options['state'], 'disabled')
        self.app.set_inventory_available(True)
        self.assertEqual(self.app.target.get(), '')
        self.assertEqual(self.app._devices, {})
        self.assertEqual(self.app.prepare_btn.options['state'], 'disabled')

    def test_inventory_loss_during_confirmation_cannot_apply(self):
        self.arm(); self.app._prepare(); self.finish()
        def revoked(*args, **kwargs):
            self.app.set_inventory_available(False)
            return True
        with patch.object(ui.messagebox, 'askyesno', side_effect=revoked):
            self.app._apply()
        self.factory.return_value.apply.assert_not_called()
        self.assertIsNone(self.app._prepared)

    def test_late_prepare_after_hub_change_cannot_restore_proposal(self):
        proposal = self.arm()
        revision = self.app._revision
        self.app.set_receiver_hub('http://other.test')
        self.app._events.put(('prepare', revision, time.monotonic(), proposal, None))
        self.poll()
        self.assertIsNone(self.app._prepared)
        self.assertEqual(self.app.apply_btn.options['state'], 'disabled')

    def test_failed_inspect_clears_previous_targets_and_capabilities(self):
        self.arm()
        self.factory.return_value.snapshot.side_effect = MiniKeyError('Offline')
        self.app._inspect(); self.finish()
        self.assertEqual(self.app._capabilities, {})
        self.assertEqual(self.app.target.get(), '')
        self.assertEqual(self.app.prepare_btn.options['state'], 'disabled')
        self.assertEqual(self.app.start_btn.options['state'], 'disabled')

    def test_invalid_hub_is_not_displayed_and_offline_still_works(self):
        app = ui.MiniKeyWindow(None, "http://user:secret@hub")
        try:
            self.assertIsNone(app._hub)
            self.assertEqual(app.inspect_btn.options["state"], "disabled")
            app._inspect()
            self.assertNotIn("secret", app.inventory.get())
            app._preview()
            self.factory.assert_not_called()
        finally:
            app.close()


class IntegrationTests(unittest.TestCase):
    def test_window_reused_and_changed_hub_never_silently_retargets(self):
        app = SimpleNamespace(root=Mock(), minikey_window=None, hub_var=Mock())
        app.hub_var.get.return_value = "http://hub.test"
        with patch.object(ui, "MiniKeyWindow") as factory, patch("client.ui.messagebox.showwarning") as warning:
            ReceiverApp._open_minikey(app)
            ReceiverApp._open_minikey(app)
            factory.assert_called_once_with(app.root, "http://hub.test")
            app.hub_var.get.return_value = "http://other.test"
            ReceiverApp._open_minikey(app)
            warning.assert_called_once()
            self.assertEqual(factory.call_count, 1)
            self.assertEqual(app._minikey_hub, "http://hub.test")

    def test_mapper_close_failure_does_not_skip_existing_cleanup(self):
        app = SimpleNamespace(root=Mock(), minikey_window=Mock(), bluetooth_window=Mock(),
                              storage_window=Mock(_thread=None), camera=Mock(), desktop=Mock())
        app.minikey_window.close.side_effect = RuntimeError("synthetic failure")
        with patch("client.ui.sys.stderr"):
            self.assertEqual(ReceiverApp.run(app), 0)
        for window in (app.storage_window, app.camera, app.desktop):
            window.close.assert_called_once()

    def test_mapper_is_not_a_claim_or_bulk_connect_target(self):
        from client.common.claims import CONNECT, DEFAULT_PORTS
        from client.ui import SUPPORTED
        self.assertNotIn("minikey", CONNECT)
        self.assertNotIn("minikey", DEFAULT_PORTS)
        self.assertIn("minikey", dict(SUPPORTED))


if __name__ == "__main__":
    unittest.main()
