"""Fake widgets enforce main-thread-only access; no display/network/OS input."""
import os
import threading
import unittest
from unittest.mock import Mock, patch

from client import control_surface_ui as ui
from client.common import control_surface_receiver as receiver
from proto import control_surface as wire
from tests.common.test_control_surface_client import snapshot
from tests.common.test_storage_ui import Variable, Widget as BaseWidget


class Widget(BaseWidget):
    def __init__(self, parent=None, **kwargs):
        super().__init__(parent, **kwargs)
        self.children = []
        if parent:
            parent.children.append(self)

    def winfo_children(self):
        self.check()
        return [child for child in self.children if not child.destroyed]

    create_window = yview_moveto = BaseWidget.noop

    def bbox(self, *_):
        self.check()
        return (0, 0, 530, 900)


class SurfaceUITests(unittest.TestCase):
    def setUp(self):
        for module, names in ((ui.tk, ('Canvas', 'Text')),
                              (ui.ttk, ('Frame', 'Label', 'Button', 'Combobox', 'Scrollbar'))):
            for name in names:
                self.enterContext(patch.object(module, name, Widget))
        self.enterContext(patch.object(ui.tk, 'StringVar', Variable))
        self.enterContext(patch.dict(os.environ, {'USB_LOOM_TOKEN': 'private-token'}))
        self.factory = self.enterContext(patch.object(ui, 'SurfaceClient', autospec=True))
        self.factory.return_value.snapshot.return_value = snapshot(available=False, qualified=False)
        self.receivers = self.enterContext(patch.object(ui, 'Receiver', autospec=True))
        self.receivers.return_value.thread = Mock()
        self.receivers.return_value.thread.is_alive.return_value = True
        self.load = self.enterContext(patch.object(ui, 'load_profile'))
        self.save = self.enterContext(patch.object(ui, 'save_profile'))
        self.app = ui.SurfaceEditor(None, 'http://hub.test:27180')
        self.addCleanup(self.app.close)

    def poll(self):
        self.app.window.callbacks.pop(self.app._after_id)()

    def finish(self):
        result = self.app._events.get(timeout=2)
        self.app._events.put_nowait(result)
        self.poll()

    def inspect(self, value=None):
        if value is not None:
            self.factory.return_value.snapshot.return_value = value
        self.app._inspect()
        self.finish()

    def test_constructor_idle_inert_and_compact_all_none(self):
        self.poll()
        self.factory.assert_not_called()
        self.receivers.assert_not_called()
        self.load.assert_not_called()
        self.save.assert_not_called()
        self.assertEqual(self.app._profile(), wire.default_profile())
        self.assertEqual(self.app.target.get(), '')
        self.assertLessEqual(self.app.canvas.options['width'], 560)
        self.assertLessEqual(self.app.canvas.options['height'], 250)
        self.assertEqual(self.app.start_btn.options['state'], 'disabled')
        self.assertIn('separate image slots', self.app.description.get())
        for model in wire.MODELS:
            self.app.model.set(model)
            self.app._template_changed()
            self.assertEqual(self.app._profile(), wire.default_profile(model))
        self.factory.assert_not_called()

    @unittest.skipUnless(ui.sys.platform == 'linux', 'Linux-only OpenDeck provider')
    def test_opendeck_is_explicit_independent_of_legacy_template(self):
        value = snapshot(model='akp03e_v2', schema=3, qualified=False, capture_available=True)
        value['output'] = wire.OUTPUT_CAPABILITIES
        with patch.object(ui, 'RelayReceiver', autospec=True) as factory:
            factory.return_value.thread = Mock()
            factory.return_value.thread.is_alive.return_value = True
            self.inspect(value)
            self.app._start_opendeck()
            factory.assert_not_called()
            self.app.target.set('6-1')
            self.app._changed()
            self.assertEqual(self.app.model.get(), 'n3')
            self.assertEqual(self.app.deck_btn.options['state'], 'normal')
            self.app._start_opendeck()
            factory.return_value.start.assert_called_once()
            self.receivers.assert_not_called()  # No legacy receiver/input sink.
            self.assertEqual(self.app.start_btn.options['state'], 'disabled')
            self.app.stop()
            factory.return_value.stop.assert_called()

    @unittest.skipUnless(ui.sys.platform == 'linux', 'Linux-only OpenDeck provider')
    def test_opendeck_requires_updated_hub_and_open_is_inert(self):
        self.inspect(snapshot(model='akp03e_v2', schema=3, qualified=False, capture_available=True))
        self.app.target.set('6-1')
        self.app._changed()
        with patch.object(ui, 'RelayReceiver') as relay, patch.object(ui.subprocess, 'Popen') as popen:
            self.app._start_opendeck()
            relay.assert_not_called()
            self.app._open_opendeck()
            popen.assert_called_once()
            self.assertNotIn('USB_LOOM_TOKEN', popen.call_args.kwargs['env'])
            self.receivers.assert_not_called()
            relay.assert_not_called()

    def test_disabled_inspection_is_async_and_never_autoselects(self):
        self.app.set_inventory_available(False)
        self.assertEqual(self.app.inspect_btn.options['state'], 'normal')
        self.inspect()
        self.assertEqual(self.app.target.get(), '')
        self.assertIn('6-1', self.app._devices)
        self.assertIn('unavailable', self.app.inventory.get())
        self.app.target.set('6-1')
        self.app._changed()
        self.app._start(True)
        self.app._start(False)
        self.receivers.assert_not_called()
        self.assertEqual(self.app.stop_btn.options['state'], 'normal')
        self.app.set_inventory_available(True)
        self.assertEqual(self.app.target.get(), '')

    def test_target_model_available_and_qualified_all_required(self):
        for value in (snapshot(available=False), snapshot(qualified=False), snapshot(model='n1'),
                      dict(snapshot(), busy=True)):
            self.inspect(value)
            self.app.target.set('6-1')
            self.app._changed()
            self.app._start(False)
            self.receivers.assert_not_called()
        self.inspect(snapshot())
        self.app._start(True)
        self.receivers.assert_not_called()  # Still no automatic target.
        self.app.target.set('6-1')
        self.app._changed()
        self.assertEqual(self.app.start_btn.options['state'], 'normal')
        self.app._start(True)
        self.assertTrue(self.receivers.call_args.kwargs['observe_only'])
        self.assertEqual(self.receivers.call_args.args[1],
                         {'connection_id': '6-1', 'generation': 'a' * 64})
        self.receivers.return_value.start.assert_called_once()

    def test_akp03e_template_is_explicit_and_never_qualifies_candidate(self):
        self.inspect(snapshot(model='akp03e_v2', schema=2, available=False, qualified=False))
        self.assertEqual(self.app.target.get(), '')
        self.assertEqual(self.app.model.get(), 'n3')  # No automatic template switch.
        self.app.target.set('6-1')
        self.app._changed()
        self.assertIn('does not match', self.app.inventory.get())
        self.app.model.set('akp03e_v2')
        self.app._template_changed()
        self.assertIn('AJAZZ AKP03E rev.2', self.app.description.get())
        self.assertEqual(len(self.app._bindings), 18)
        self.assertNotIn('does not match', self.app.inventory.get())
        self.assertIn('0300:3002', self.app.inventory.get())
        self.assertEqual(self.app.observe_btn.options['state'], 'disabled')
        self.assertEqual(self.app.start_btn.options['state'], 'disabled')
        self.app._start(True)
        self.app._start(False)
        self.receivers.assert_not_called()

    def test_preview_activates_without_claiming_qualification_or_autoselecting(self):
        self.inspect(snapshot(model='akp03e_v2', schema=3, qualified=False, capture_available=True))
        self.assertEqual(self.app.target.get(), '')
        self.receivers.assert_not_called()
        self.app.model.set('akp03e_v2')
        self.app._template_changed()
        self.app.target.set('6-1')
        self.app._changed()
        self.assertIn('Preview enabled; controls unverified', self.app.inventory.get())
        self.assertNotIn('Qualified by hub', self.app.inventory.get())
        self.assertEqual(self.app.observe_btn.options['state'], 'normal')
        self.assertEqual(self.app.start_btn.options['state'], 'normal')
        self.app._start(True)
        self.assertTrue(self.receivers.call_args.kwargs['observe_only'])
        self.assertIn('SDK startup', self.app.status.get())

    def test_distinct_action_button_passes_explicit_mode(self):
        self.inspect(snapshot())
        self.app.target.set('6-1')
        self.app._changed()
        self.app._bindings['knob_1.right'].set(wire.ACTIONS['volume_up'])
        self.app.start_btn.options['command']()
        self.assertIs(self.receivers.call_args.kwargs['observe_only'], False)
        self.assertEqual(self.receivers.call_args.args[2]['bindings']['knob_1.right'], 'volume_up')

    def test_worker_never_owns_tk_or_blocks_inspection_call(self):
        with patch.object(ui.threading, 'Thread') as factory:
            self.app._inspect()
            target = factory.call_args.kwargs['target']
            contents = [cell.cell_contents for cell in target.__closure__]
            self.assertNotIn(self.app, contents)
            self.assertEqual(set(target.__code__.co_freevars), {'events', 'cancel', 'revision', 'client'})
        self.factory.return_value.snapshot.assert_not_called()
        self.app.close()
        target()
        self.factory.return_value.snapshot.assert_not_called()

    def test_hub_change_during_async_inspect_discards_late_result(self):
        entered, go = threading.Event(), threading.Event()
        def slow():
            entered.set()
            self.assertTrue(go.wait(2))
            return snapshot()
        self.factory.return_value.snapshot.side_effect = slow
        self.app._inspect()
        self.assertTrue(entered.wait(1))
        active = self.app._receiver = Mock(thread=None)
        active.status.return_value = ('stopped', 0)
        active.drain.return_value = []
        self.app.set_receiver_hub('http://other.test')
        active.stop.assert_called_once()
        go.set()
        self.finish()
        self.assertEqual(self.app._devices, {})
        self.assertEqual(self.app.target.get(), '')
        self.assertEqual(self.app.inspect_btn.options['state'], 'disabled')
        self.app.set_receiver_hub('http://hub.test:27180')
        self.app._inspect()
        self.app._start(False)
        self.factory.return_value.snapshot.assert_called_once()
        self.receivers.assert_not_called()
        self.app.model.set('n1')
        self.app._template_changed()
        self.assertEqual(self.app._profile()['model'], 'n1')

    def test_profile_or_gate_change_rejects_late_inspection(self):
        for change in (lambda: self.app._changed(), lambda: self.app.set_inventory_available(False)):
            with patch.object(ui.threading, 'Thread') as thread:
                self.app._inspect()
                work = thread.call_args.kwargs['target']
            change()
            work()
            self.finish()
            self.assertEqual(self.app._devices, {})
            self.assertIn('Stale', self.app.inventory.get())

    def test_import_export_explicit_cancel_and_invalid_import_safe(self):
        with patch.object(ui.filedialog, 'askopenfilename', return_value=''):
            self.app._load()
        self.load.assert_not_called()
        original = self.app._profile()
        self.load.side_effect = ValueError('private')
        with patch.object(ui.filedialog, 'askopenfilename', return_value='/fake/profile.json'):
            self.app._load()
        self.assertEqual(self.app._profile(), original)
        self.assertNotIn('private', self.app.status.get())
        self.load.side_effect = None
        self.load.return_value = wire.default_profile('n4pro')
        with patch.object(ui.filedialog, 'askopenfilename', return_value='/fake/profile.json'):
            self.app._load()
        self.assertEqual(self.app._profile()['model'], 'n4pro')
        with patch.object(ui.filedialog, 'asksaveasfilename', return_value='/fake/export.json'):
            self.app._save()
        self.save.assert_called_once_with(wire.default_profile('n4pro'), '/fake/export.json')
        self.factory.assert_not_called()

    def test_invalid_private_hub_never_displayed(self):
        app = ui.SurfaceEditor(None, 'http://user:private-secret@hub')
        try:
            self.assertIsNone(app._hub)
            self.assertNotIn('private-secret', app.inventory.get())
            self.assertEqual(app.inspect_btn.options['state'], 'disabled')
            self.assertEqual(app._profile(), wire.default_profile())
        finally:
            app.close()

    def test_close_cancels_callbacks_stops_receiver_without_network_wait(self):
        r = self.app._receiver = Mock()
        before = self.app._after_id
        self.app.close()
        self.app.close()
        r.stop.assert_called_once()
        r.thread.join.assert_not_called()
        self.assertNotIn(before, self.app.window.callbacks)
        self.assertTrue(self.app.window.destroyed)
        self.app._poll()  # No access to destroyed widgets.

    def test_close_during_inspection_no_worker_tk_or_orphan_callback(self):
        with patch.object(ui.threading, 'Thread') as thread:
            self.app._inspect()
            work = thread.call_args.kwargs['target']
        self.app.close()
        work()
        self.assertTrue(self.app._events.empty())
        self.app._poll()
        self.factory.return_value.snapshot.assert_not_called()

    def test_mapped_cleanup_lock_survives_editor_close_reopen(self):
        failed = Mock(observe_only=False, cleanup_failed=True)
        with receiver._ACTIVE_LOCK:
            receiver._ACTIVE.add(failed)
        try:
            self.inspect(snapshot())
            self.app.target.set('6-1')
            self.app._changed()
            self.assertEqual(self.app.observe_btn.options['state'], 'normal')
            self.assertEqual(self.app.start_btn.options['state'], 'disabled')
            self.assertIn('unconfirmed', self.app.action_gate_status.get())
            self.app._start(False)
            self.receivers.assert_not_called()
            self.app.close()
            self.app = ui.SurfaceEditor(None, 'http://hub.test:27180')
            self.addCleanup(self.app.close)
            self.inspect(snapshot())
            self.app.target.set('6-1')
            self.app._changed()
            self.app._start(False)
            self.receivers.assert_not_called()
            self.assertIn('unconfirmed', self.app.action_gate_status.get())
            self.assertEqual(self.app.stop_btn.options['state'], 'normal')
            self.app.model.set('n1')
            self.app._template_changed()
            self.assertEqual(self.app._profile()['model'], 'n1')
            self.assertIn(failed, receiver._ACTIVE)
        finally:
            with receiver._ACTIVE_LOCK:
                receiver._ACTIVE.discard(failed)

    def test_close_and_hub_change_cancel_owned_inspection_client(self):
        self.inspect(snapshot())
        self.app.set_receiver_hub('http://other.test')
        self.factory.return_value.cancel.assert_called_once()
        self.app.close()
        self.assertEqual(self.factory.return_value.cancel.call_count, 2)

    def test_parent_metadata_event_reset_and_dark_colors_preserved(self):
        self.inspect(snapshot())
        self.app.target.set('6-1')
        self.app._changed()
        self.assertIn('Fake surface', self.app.inventory.get())
        self.assertIn('6602:1000', self.app.inventory.get())
        self.assertIn('Fake qualification only', self.app.inventory.get())
        self.app._lines.append('old event')
        self.app._show_events = True
        self.app._changed()
        self.assertFalse(self.app._show_events)
        self.assertEqual(list(self.app._lines), [])
        self.assertEqual(self.app.canvas.options['bg'], '#181a1e')
        self.assertEqual(self.app.output.options['bg'], '#1c1e24')

    def test_event_viewer_is_bounded(self):
        self.app._show_events = True
        r = self.app._receiver = Mock(thread=None)
        r.status.return_value = ('observing', 100)
        r.drain.return_value = [{'kind': 'pulse', 'control': 'button_1'}] * 100
        self.poll()
        self.poll()
        self.assertEqual(len(self.app._lines), 100)
        self.assertEqual(len(self.app.output.text.splitlines()), 100)


if __name__ == '__main__':
    unittest.main()
