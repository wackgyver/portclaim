"""Mocked Tk/HTTP Bluetooth tests: no display, network or Bluetooth hardware."""
import os
import queue
import threading
import unittest
from unittest.mock import create_autospec, patch

from client import bluetooth_ui as ui
from client.common.bluetooth import BluetoothClient, BluetoothError, OutcomeUnknown
from tests.common.test_bluetooth import ADAPTER, ADDRESS, DEVICE, adapter, device, operation, snapshot
from tests.common.test_storage_ui import Variable, Widget

OTHER_ADAPTER = "/org/bluez/hci1"
OTHER_DEVICE = ADAPTER + "/dev_66_55_44_33_22_11"


class BluetoothUITests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(ui.tk, "Toplevel", Widget))
        self.enterContext(patch.object(ui.tk, "StringVar", Variable))
        for name in ("Frame", "Label", "Entry", "Button", "Treeview", "Scrollbar"):
            self.enterContext(patch.object(ui.ttk, name, Widget))
        self.enterContext(patch.dict(os.environ, {"USB_LOOM_TOKEN": "test-token"}))
        self.factory = self.enterContext(patch.object(ui, "BluetoothClient", autospec=True))
        self.client = create_autospec(BluetoothClient, instance=True)
        self.factory.return_value = self.client
        self.client.snapshot.return_value = snapshot()
        self.client.action.return_value = operation()
        self.now = 100.0
        self.enterContext(patch.object(ui.time, "monotonic", side_effect=lambda: self.now))
        self.app = ui.BluetoothWindow(None, "http://hub.test:8080")
        self.addCleanup(self.app.close)

    def poll(self):
        self.app.window.callbacks.pop(self.app._after_id)()

    def finish(self):
        worker = self.app._thread
        self.assertIsNotNone(worker)
        worker.join(timeout=2)  # Test harness only; production Tk never joins.
        self.assertFalse(worker.is_alive())
        self.poll()

    def refresh(self, value=None):
        if value is not None:
            self.client.snapshot.return_value = value
        self.app._refresh()
        self.finish()

    def select(self, path=DEVICE):
        self.app.devices_tree.selection_set(path)
        self.app._select_device()

    def enabled(self, widget):
        return widget.options["state"] == "normal"

    def test_constructor_no_network_and_initial_refresh_available(self):
        self.factory.assert_not_called()
        self.client.snapshot.assert_not_called()
        self.client.action.assert_not_called()
        self.assertTrue(self.enabled(self.app.refresh_btn))
        self.assertFalse(self.enabled(self.app.scan_btn))
        self.assertEqual(len(self.app._session), 32)
        self.now += 100
        self.poll()
        self.factory.assert_not_called()
        self.assertIn("headset audio", ui.AUDIO_NOTICE)

    def test_session_is_random_per_window_and_hub_frozen(self):
        second = ui.BluetoothWindow(None, "https://second.test")
        self.addCleanup(second.close)
        self.assertNotEqual(self.app._session, second._session)
        self.refresh()
        self.factory.assert_called_once_with("http://hub.test:8080", "test-token", self.app._session)
        self.assertEqual(self.app._hub, "http://hub.test:8080")

    def test_invalid_url_never_displays_credentials_or_contacts_hub(self):
        app = ui.BluetoothWindow(None, "http://user:secret@hub?token=secret")
        try:
            self.assertIsNone(app._hub)
            self.assertNotIn("secret", app.status_var.get())
            app._refresh()
            self.factory.assert_not_called()
            self.assertFalse(self.enabled(app.refresh_btn))
        finally:
            app.close()

    def test_missing_token_is_actionable_and_initial_refresh_stays_available(self):
        self.factory.side_effect = BluetoothError("Set USB_LOOM_TOKEN to use hub Bluetooth control.")
        self.app._refresh()
        self.assertIn("USB_LOOM_TOKEN", self.app.status_var.get())
        self.assertTrue(self.enabled(self.app.refresh_btn))
        self.assertIsNone(self.app._thread)

    def test_snapshot_never_starts_scan_pair_or_connect(self):
        self.refresh(snapshot(devices=[device(paired=True)]))
        self.assertEqual(self.app._adapter, ADAPTER)
        self.assertIsNone(self.app._device)
        self.select()
        self.client.action.assert_not_called()
        self.assertTrue(self.enabled(self.app.action_buttons["connect"]))
        self.now += 0.99
        self.poll()
        self.assertEqual(self.client.snapshot.call_count, 1)
        self.now += 0.01
        self.poll()
        self.finish()
        self.assertEqual(self.client.snapshot.call_count, 2)
        self.client.action.assert_not_called()

    def test_multiple_adapters_require_explicit_choice_and_filter_by_path(self):
        second = device(path=OTHER_ADAPTER + "/dev_00", adapter_path=OTHER_ADAPTER)
        self.refresh(snapshot(adapters=[adapter(), adapter(OTHER_ADAPTER, "FF:EE:DD:CC:BB:AA")], devices=[device(), second]))
        self.assertIsNone(self.app._adapter)
        self.assertFalse(self.enabled(self.app.scan_btn))
        self.assertFalse(self.app.devices_tree.rows)
        self.app._action("scan")
        self.client.action.assert_not_called()
        self.app.adapters_tree.selection_set(OTHER_ADAPTER)
        self.app._select_adapter()
        self.assertEqual(tuple(self.app.devices_tree.rows), (second["id"],))
        self.app._action("scan")
        self.finish()
        self.client.action.assert_called_once_with("scan", adapter=OTHER_ADAPTER, adapter_address="FF:EE:DD:CC:BB:AA")

    def test_powered_off_disables_all_mutations(self):
        self.refresh(snapshot(adapters=[adapter(powered=False)]))
        self.select()
        self.assertIn("powered off", self.app.status_var.get())
        self.assertFalse(self.enabled(self.app.scan_btn))
        for action in ("scan", "pair", "connect", "disconnect", "forget"):
            self.app._action(action)
        self.client.action.assert_not_called()

    def test_device_names_are_not_identifiers_and_trust_alone_is_not_saved(self):
        first = device(trusted=True)
        self.refresh(snapshot(devices=[first, device(OTHER_DEVICE, paired=True, bonded=True, trusted=True)]))
        self.assertEqual(self.app.devices_tree.rows[DEVICE][2:4], ("No", "Yes"))
        self.select(OTHER_DEVICE)
        self.assertFalse(self.enabled(self.app.action_buttons["pair"]))
        self.assertTrue(self.enabled(self.app.action_buttons["connect"]))
        self.app._action("connect")
        self.finish()
        self.client.action.assert_called_once_with("connect", adapter=ADAPTER, adapter_address=ADDRESS, device=OTHER_DEVICE)

    def test_connect_requires_paired_and_pair_does_not_retry_trusted_paired_device(self):
        self.refresh()
        self.select()
        self.app._action("connect")
        self.client.action.assert_not_called()
        self.refresh(snapshot(devices=[device(paired=True, bonded=True, trusted=True)]))
        self.app._action("pair")
        self.client.action.assert_not_called()

    def test_connect_available_while_connected_for_missing_profile_recovery(self):
        self.refresh(snapshot(devices=[device(paired=True, connected=True)]))
        self.select()
        self.assertTrue(self.enabled(self.app.action_buttons["connect"]))
        self.client.action.assert_not_called()
        self.app._action("connect")
        self.finish()
        self.client.action.assert_called_once_with("connect", adapter=ADAPTER, adapter_address=ADDRESS, device=DEVICE)

    def test_pair_and_save_allows_explicit_retry_after_partial_trust_failure(self):
        self.refresh()
        self.select()
        self.client.action.return_value = operation(state="error")
        self.app._action("pair")
        self.finish()
        self.refresh(snapshot(devices=[device(paired=True, bonded=True, trusted=False)],
                              op=operation(state="error")))
        self.assertTrue(self.enabled(self.app.action_buttons["pair"]))
        self.assertEqual(self.client.action.call_count, 1)  # Never an automatic retry.
        self.app._action("pair")
        self.finish()
        self.assertEqual(self.client.action.call_count, 2)
        self.client.action.assert_called_with("pair", adapter=ADAPTER, adapter_address=ADDRESS, device=DEVICE)

    def test_saved_presentation_requires_pairing_and_verified_persistent_bond(self):
        for paired, bonded, trusted, label in (
                (True, None, False, "Paired; not verified saved"),
                (True, False, True, "Paired; not verified saved"),
                (True, True, False, "Yes"),
                (True, True, True, "Yes"),
                (False, True, True, "No")):
            with self.subTest(paired=paired, bonded=bonded, trusted=trusted):
                self.refresh(snapshot(devices=[device(paired=paired, bonded=bonded, trusted=trusted)]))
                self.assertEqual(self.app.devices_tree.rows[DEVICE][2:4], (label, "Yes" if trusted else "No"))
        self.client.action.assert_not_called()

    def test_selection_pinned_through_running_operation_and_prompt(self):
        self.refresh(snapshot(devices=[device(), device(OTHER_DEVICE)]))
        self.select()
        self.app._action("pair")
        self.select(OTHER_DEVICE)
        self.assertEqual(self.app._device, DEVICE)
        self.assertEqual(self.app.devices_tree.selection(), (DEVICE,))
        self.finish()
        self.select(OTHER_DEVICE)
        self.assertEqual(self.app._device, DEVICE)
        self.assertIn("11:22:33:44:55:66", self.app.target_var.get())
        self.app.adapters_tree.selection_set(())
        self.app._select_adapter()
        self.assertEqual(self.app.adapters_tree.selection(), (ADAPTER,))
        self.client.action.assert_called_once_with("pair", adapter=ADAPTER, adapter_address=ADDRESS, device=DEVICE)

    def test_adapter_address_change_clears_selection_no_retargeting(self):
        self.refresh()
        self.select()
        self.refresh(snapshot(adapters=[adapter(address="00:00:00:00:00:01")]))
        self.assertIsNone(self.app._adapter)
        self.assertIsNone(self.app._device)
        self.assertIn("identity changed", self.app.status_var.get())
        self.assertFalse(self.enabled(self.app.scan_btn))
        self.app._action("pair")
        self.client.action.assert_not_called()

    def test_removed_device_selection_not_replaced_by_same_name(self):
        self.refresh()
        self.select()
        self.refresh(snapshot(devices=[device(OTHER_DEVICE)]))
        self.assertIsNone(self.app._device)
        self.assertFalse(self.enabled(self.app.action_buttons["pair"]))

    def test_forget_and_disconnect_have_inline_pinned_confirmation(self):
        for action in ("forget", "disconnect"):
            with self.subTest(action=action):
                self.refresh(snapshot(devices=[device(paired=True, connected=True), device(OTHER_DEVICE, paired=True)]))
                self.select()
                self.client.action.reset_mock()
                self.app._action(action)
                self.client.action.assert_not_called()
                self.assertIn("Hub input may be interrupted", self.app.prompt_var.get())
                self.assertIn("11:22:33:44:55:66", self.app.prompt_var.get())
                self.assertTrue(self.enabled(self.app.yes_btn))
                self.select(OTHER_DEVICE)
                self.assertEqual(self.app._device, DEVICE)
                self.now += 2
                previous = self.client.snapshot.call_count
                self.poll()  # Nonblocking confirmation, but don't change its inventory.
                self.assertEqual(self.client.snapshot.call_count, previous)
                self.app._respond("no")
                self.client.action.assert_not_called()
                self.app._action(action)
                self.client.action.return_value = operation(action=action, state="done")
                self.app._respond("yes")
                self.finish()
                self.client.action.assert_called_once_with(action, adapter=ADAPTER, adapter_address=ADDRESS, device=DEVICE)

    def test_other_session_busy_blocks_mutation_but_not_refresh_or_foreign_cancel(self):
        self.refresh(snapshot(busy=True))
        self.select()
        self.assertTrue(self.enabled(self.app.refresh_btn))
        self.assertFalse(self.enabled(self.app.scan_btn))
        self.assertFalse(self.enabled(self.app.cancel_btn))
        self.app._action("pair")
        self.app._cancel()
        self.client.action.assert_not_called()

    def show_prompt(self, kind="confirm", value=None):
        prompt = {"id": "prompt-1", "kind": kind, "message": "Check device"}
        if value is not None:
            prompt["value"] = value
        self.refresh(snapshot(busy=True, op=operation(prompt=prompt)))
        return prompt

    def test_confirm_prompt_yes_no_exact_contract_and_no_duplicate_answer(self):
        prompt = self.show_prompt(value="123456")
        self.assertIn("123456", self.app.prompt_var.get())
        self.client.action.assert_not_called()
        self.assertTrue(self.enabled(self.app.yes_btn))
        self.assertFalse(self.enabled(self.app.input_entry))
        self.client.action.return_value = operation(prompt=prompt)
        self.app._respond("yes")
        self.finish()
        self.client.action.assert_called_once_with("answer", operation="op-1", prompt="prompt-1", response="yes")
        self.assertFalse(self.enabled(self.app.yes_btn))
        self.app._respond("no")
        self.assertEqual(self.client.action.call_count, 1)

    def test_service_confirmation_displays_uuid_before_answer(self):
        uuid = "00001124-0000-1000-8000-00805f9b34fb"
        self.show_prompt(value=uuid)
        self.assertIn(uuid, self.app.prompt_var.get())
        self.assertTrue(self.enabled(self.app.yes_btn))
        self.client.action.assert_not_called()
        self.app._respond("no")
        self.finish()
        self.client.action.assert_called_once_with("answer", operation="op-1", prompt="prompt-1", response="no")

    def test_pin_and_passkey_inline_validation_and_input_cleared(self):
        for kind, bad, good in (("pin", "\t", "abcd 1234"), ("passkey", "١٢٣", "000123")):
            with self.subTest(kind=kind):
                self.show_prompt(kind)
                self.app._answered_prompt = None
                self.client.action.reset_mock()
                self.assertTrue(self.enabled(self.app.submit_btn))
                self.app.input_var.set(bad)
                self.app._answer()
                self.client.action.assert_not_called()
                self.app.input_var.set(good)
                self.app._answer()
                self.assertEqual(self.app.input_var.get(), "")
                self.finish()
                self.client.action.assert_called_once_with("answer", operation="op-1", prompt="prompt-1", response=good)

    def test_display_prompt_informational_only_and_cancel_own_operation(self):
        self.show_prompt("display", "123456")
        self.assertIn("123456", self.app.prompt_var.get())
        for widget in (self.app.yes_btn, self.app.no_btn, self.app.submit_btn, self.app.input_entry):
            self.assertFalse(self.enabled(widget))
        self.app._answer("123456")
        self.client.action.assert_not_called()
        self.app._cancel()
        self.finish()
        self.client.action.assert_called_once_with("cancel", operation="op-1")

    def test_operation_error_never_triggers_repair_or_auto_connect(self):
        self.refresh()
        self.select()
        self.client.action.return_value = operation(state="error")
        self.app._action("pair")
        self.finish()
        self.assertIn("error", self.app.status_var.get())
        self.assertFalse(self.enabled(self.app.action_buttons["pair"]))
        self.now += 1
        self.client.snapshot.return_value = snapshot(op=operation(state="error"))
        self.poll()
        self.finish()
        self.assertEqual(self.client.action.call_count, 1)

    def test_timeout_requires_explicit_refresh_no_post_retry(self):
        self.refresh()
        self.select()
        self.client.action.side_effect = OutcomeUnknown("Timed out; Refresh.")
        self.app._action("pair")
        self.finish()
        self.assertTrue(self.app._unknown)
        self.assertIn("outcome unknown", self.app.status_var.get())
        self.assertTrue(self.enabled(self.app.refresh_btn))
        self.app._action("pair")
        self.now += 100
        self.poll()
        self.assertEqual(self.client.action.call_count, 1)
        self.assertEqual(self.client.snapshot.call_count, 1)
        self.refresh(snapshot(busy=True, op=operation()))
        self.assertFalse(self.app._unknown)
        self.assertTrue(self.app._running())
        self.assertFalse(self.enabled(self.app.action_buttons["pair"]))
        self.assertEqual(self.client.action.call_count, 1)

    def test_unknown_answer_reconciles_only_on_refresh_and_never_resends(self):
        prompt = self.show_prompt("pin")
        self.client.action.side_effect = OutcomeUnknown("Response lost")
        self.app.input_var.set("1234")
        self.app._answer()
        self.finish()
        self.assertTrue(self.app._unknown)
        self.assertFalse(self.enabled(self.app.submit_btn))
        self.refresh(snapshot(busy=True, op=operation(prompt=prompt)))
        self.assertFalse(self.app._unknown)
        self.assertTrue(self.enabled(self.app.submit_btn))
        self.assertEqual(self.app.input_var.get(), "")
        self.assertEqual(self.client.action.call_count, 1)

    def test_close_after_unknown_answer_uses_expiry_not_another_mutation(self):
        self.show_prompt("pin")
        self.client.action.side_effect = OutcomeUnknown("Response lost")
        self.app.input_var.set("1234")
        self.app._answer()
        self.finish()
        self.app.close()
        self.assertEqual(self.client.action.call_count, 1)

    def test_malformed_post_response_unknown_and_snapshot_failure_revokes_readiness(self):
        self.refresh()
        self.select()
        self.client.action.return_value = {"bad": "value"}
        self.app._action("pair")
        self.finish()
        self.assertTrue(self.app._unknown)
        self.client.snapshot.side_effect = BluetoothError("Refresh required")
        self.app._refresh()
        self.finish()
        self.assertTrue(self.app._unknown)
        self.assertFalse(self.app._ready)
        self.assertIn("outcome unknown", self.app.status_var.get())

    def test_malformed_snapshot_never_enables_actions(self):
        self.refresh({"enabled": True})
        self.assertFalse(self.app._ready)
        self.assertFalse(self.enabled(self.app.scan_btn))
        self.assertIn("Invalid Bluetooth response", self.app.status_var.get())

    def test_worker_single_flight_and_late_result_after_close_has_no_tk_access(self):
        entered, release = threading.Event(), threading.Event()

        def blocked():
            entered.set()
            self.assertTrue(release.wait(2))
            return snapshot()

        self.client.snapshot.side_effect = blocked
        self.app._refresh()
        worker = self.app._thread
        try:
            self.assertTrue(entered.wait(2))
            self.app._refresh()
            self.app._action("scan")
            self.poll()
            self.assertEqual(self.client.snapshot.call_count, 1)
            self.app.close()  # Must not wait for release.
            self.assertTrue(worker.is_alive())
            self.assertTrue(self.app.window.destroyed)
        finally:
            release.set()
            worker.join(2)
        self.app._poll()  # Late result must not touch destroyed widgets.
        self.client.action.assert_not_called()

    def test_stale_generation_is_discarded(self):
        self.app._events.put_nowait((self.app._generation - 1, True, snapshot()))
        self.poll()
        self.assertIsNone(self.app._snapshot)
        self.assertIsNone(self.app._completion)
        self.assertTrue(self.app._events.empty())

    def test_completion_waits_for_actual_worker_exit(self):
        class StillAlive:
            alive = True

            def is_alive(self):
                return self.alive

        worker = StillAlive()
        self.app._thread = worker
        self.app._request_kind = "snapshot"
        self.app._events.put_nowait((self.app._generation, True, snapshot()))
        self.poll()
        self.assertIsNone(self.app._snapshot)
        self.assertIs(self.app._thread, worker)
        self.app._refresh()
        self.client.snapshot.assert_not_called()
        worker.alive = False
        self.poll()
        self.assertIsNotNone(self.app._snapshot)
        self.assertIsNone(self.app._thread)

    def test_close_idle_known_operation_cancels_only_own_asynchronously(self):
        self.show_prompt("display", "123456")
        completed = threading.Event()
        calls = []

        def cancel(action, **fields):
            calls.append((action, fields, threading.get_ident()))
            completed.set()
            return operation(state="cancelled")

        self.client.action.side_effect = cancel
        self.app.close()
        self.assertTrue(completed.wait(2))
        self.assertEqual(calls[0][:2], ("cancel", {"operation": "op-1"}))
        self.assertNotEqual(calls[0][2], threading.get_ident())
        self.app.close()  # Idempotent and no Tk access after destroy.
        self.assertEqual(len(calls), 1)

    def test_close_without_own_operation_does_not_cancel(self):
        self.refresh(snapshot(busy=True))
        self.app.close()
        self.client.action.assert_not_called()

    def close_destroyed_parent(self):
        with patch.object(self.app.input_var, 'set', side_effect=ui.tk.TclError('interpreter destroyed')), \
                patch.object(self.app.window, 'after_cancel', side_effect=ui.tk.TclError('parent destroyed')), \
                patch.object(self.app.window, 'destroy', side_effect=ui.tk.TclError('parent destroyed')):
            self.app.close()
        self.assertTrue(self.app._closed)
        self.assertIsNone(self.app._after_id)
        self.app.close()

    def test_parent_destroyed_before_idle_cleanup(self):
        self.close_destroyed_parent()
        self.client.action.assert_not_called()

    def test_parent_destroyed_while_prompt_pending(self):
        self.show_prompt('display', '123456')
        with patch.object(ui.threading.Thread, 'start') as start:
            self.close_destroyed_parent()
        start.assert_called_once()  # Best-effort cancellation, no Tk access in worker.

    def test_parent_destroyed_while_refresh_in_flight(self):
        entered, release = threading.Event(), threading.Event()
        def blocked():
            entered.set()
            self.assertTrue(release.wait(2))
            return snapshot()
        self.client.snapshot.side_effect = blocked
        self.app._refresh()
        worker = self.app._thread
        try:
            self.assertTrue(entered.wait(2))
            self.close_destroyed_parent()
        finally:
            release.set()
            worker.join(2)
        self.app._poll()
        self.client.action.assert_not_called()

    def test_thread_start_failure_is_safe(self):
        with patch.object(ui.threading.Thread, "start", side_effect=RuntimeError("unavailable")):
            self.app._refresh()
        self.assertIsNone(self.app._thread)
        self.assertIn("No request sent", self.app.status_var.get())
        self.assertTrue(self.enabled(self.app.refresh_btn))
        self.client.snapshot.assert_not_called()

    def test_queue_is_bounded_and_display_strips_control_codes(self):
        self.assertEqual(self.app._events.maxsize, 1)
        self.app._events.put_nowait((0, False, "old"))
        with self.assertRaises(queue.Full):
            self.app._events.put_nowait((0, False, "old"))
        self.assertEqual(ui._display("abc\x00\u202e", 5), "abc  ")
        self.assertEqual(len(ui._display("a" * 10000)), 2048)


if __name__ == "__main__":
    unittest.main()
