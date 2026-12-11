"""First-class root controls; no Tk display, network, SDK or input devices."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from client import ui, surface_connection_ui
from tests.common.test_device_controls import CatalogWidget
from tests.common.test_storage_ui import Variable


def inventory(*, enabled=False, qualification=True, present=True, schema=1):
    return {'devices': ([{'kind': 'control-surface', 'adapters': ['control_surface'],
                          'vid': '6603', 'pid': '1002'}] if present else []), 'routes': {},
            'capabilities': {'control_surface': {'schema': schema, 'enabled': enabled,
                                                'qualification_required': qualification}}}


def entry(payload):
    labels, meta = ui.device_controls(payload)
    rows = [(label, meta[label]) for label in labels if meta[label]['adapter'] == 'control_surface']
    assert len(rows) == 1
    return rows[0]


class ProvenanceTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('git'), 'Git required for checkout byte-fidelity regression')
    def test_sdk_notices_survive_windows_style_checkout(self):
        root = Path(__file__).resolve().parents[2]
        names = ('streamdock-sdk-LICENSE.txt', 'ajazz-akp03e-sdk-LICENSE.txt')
        # Only a disposable fixture repository; no edits to user/repository Git config.
        env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM='1')
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory) / 'source'
            fixture.mkdir()
            (fixture / 'docs').mkdir()
            for name in names:
                (fixture / 'docs' / name).write_bytes((root / 'docs' / name).read_bytes())
            if (root / '.gitattributes').exists():
                shutil.copyfile(root / '.gitattributes', fixture / '.gitattributes')
            def git(*args):
                return subprocess.run(['git', '-c', 'core.autocrlf=true', *args], cwd=fixture,
                                      env=env, check=True, capture_output=True, timeout=10)
            git('init', '--quiet')
            git('add', '--', 'docs')
            if (fixture / '.gitattributes').exists():
                git('add', '--', '.gitattributes')
            checkout = Path(directory) / 'checkout'
            checkout.mkdir()
            git('checkout-index', '--all', '--prefix=' + checkout.as_posix() + '/')
            for name in names:
                with self.subTest(notice=name):
                    self.assertEqual((checkout / 'docs' / name).read_bytes(),
                                     (root / 'docs' / name).read_bytes())

    def test_source_pin_and_reference_license_are_retained(self):
        from proto import control_surface as wire
        root = Path(__file__).resolve().parents[2]
        manifest = json.loads((root / 'docs/streamdock-sdk-source.json').read_text())
        self.assertEqual(manifest['revision'], wire.SDK_REVISION)
        self.assertEqual(manifest['license'], 'MIT')
        notice = (root / 'docs/streamdock-sdk-LICENSE.txt').read_bytes()
        original = b'MIT License\n' + notice.split(b'MIT License\n', 1)[1]
        self.assertEqual(hashlib.sha256(original).hexdigest(), manifest['files']['LICENSE']['sha256'])
        self.assertEqual(len(original), manifest['files']['LICENSE']['bytes'])


    def test_akp03e_source_pin_and_attribution_are_separate(self):
        from proto import control_surface as wire
        root = Path(__file__).resolve().parents[2]
        manifest = json.loads((root / 'docs/ajazz-akp03e-sdk-source.json').read_text())
        self.assertEqual(manifest['revision'], wire.SDK_REVISIONS['ajazz_akp03e'])
        self.assertEqual(manifest['license'], 'MIT')
        self.assertNotEqual(manifest['revision'], wire.SDK_REVISION)
        notice = (root / 'docs/ajazz-akp03e-sdk-LICENSE.txt').read_bytes()
        original = b'MIT License\n' + notice.split(b'MIT License\n', 1)[1]
        self.assertEqual(hashlib.sha256(original).hexdigest(), manifest['files']['LICENSE']['sha256'])
        self.assertEqual(len(original), manifest['files']['LICENSE']['bytes'])


class InventoryTests(unittest.TestCase):
    def test_qualification_is_distinct_from_presence_and_support(self):
        label, meta = entry(inventory())
        self.assertIn('candidate present', label)
        self.assertIn('connection unavailable', label)
        self.assertNotIn('qualification required', label)
        self.assertFalse(meta['available'])
        self.assertFalse(entry(inventory(enabled=True))[1]['available'])
        self.assertTrue(entry(inventory(enabled=True, qualification=False))[1]['available'])
        for payload in (inventory(schema=True), inventory(schema=2),
                        inventory(enabled='true', qualification=False),
                        inventory(enabled=True, qualification=False, present=False)):
            self.assertFalse(entry(payload)[1]['available'])
        self.assertIn('hub update required', entry({'devices': [], 'routes': {}})[0])
        self.assertIn('no recognized candidate', entry(inventory(present=False))[0])
        self.assertIsNone(entry(None)[1]['present'])
        self.assertIn('hub offline', entry(None)[0])
        failed = inventory()
        failed['devices'] = [{'kind': 'control-surface', 'available': False, 'adapters': []}]
        self.assertIsNone(entry(failed)[1]['present'])
        self.assertIn('inventory unavailable', entry(failed)[0])
        self.assertFalse(entry(failed)[1]['available'])


class RootPaneTests(unittest.TestCase):
    def setUp(self):
        app = self.app = ui.ReceiverApp.__new__(ui.ReceiverApp)
        app.root = CatalogWidget()
        app.pane_host = CatalogWidget(app.root)
        app.panes = {}
        app.hub_var = Variable(value='http://hub.test:27180')
        app.device_var = Variable()
        app.device_combo = CatalogWidget(app.root)
        app.claim_btn = CatalogWidget(app.root)
        app.minikey_editor = app.surface_editor = None
        app.minikey_quick_stop = CatalogWidget(app.root)
        app._surface_opened = False
        app._device_meta = ui.device_controls(inventory())[1]
        app.device_var.set(entry(inventory())[0])
        for module, names in ((ui.tk, ('Canvas',)),
                              (ui.ttk, ('Frame', 'Label', 'Button', 'Scrollbar'))):
            for name in names:
                self.enterContext(patch.object(module, name, CatalogWidget))
        app._build_surface_pane()
        app.hub_var.trace_add('write', app._surface_hub_changed)
        self.factory = self.enterContext(patch.object(surface_connection_ui, 'SurfaceConnection', autospec=True))
        self.factory.return_value.window = Mock()

    def test_first_selection_inert_and_never_generic_or_bulk_claim(self):
        app = self.app
        with patch.object(ui.claim, 'request') as request, patch.object(ui.claim, '_register_and_claim') as claim:
            app._show_pane()
            app._show_pane()
            app._claim_selected()
        self.factory.assert_called_once_with(app.surface_host, 'http://hub.test:27180')
        request.assert_not_called()
        claim.assert_not_called()
        self.assertNotIn('control_surface', ui.claim.CONNECT)
        self.assertNotIn('control_surface', ui.claim.DEFAULT_PORTS)
        self.factory.return_value.toggle.assert_not_called()
        self.assertEqual(app.claim_btn.options['state'], 'disabled')

    def test_hub_change_freezes_existing_editor_and_reopen_is_explicit(self):
        app = self.app
        app._show_pane()
        editor = self.factory.return_value
        app.hub_var.set('other.test')
        editor.set_receiver_hub.assert_called_once_with('http://other.test:27180')
        app._stop_deck_input()
        editor.stop.assert_called_once()
        app._close_surface_editor()
        editor.close.assert_called_once()
        app._show_pane()
        self.assertEqual(self.factory.call_count, 2)  # Rebuilt panel stays inert.
        self.factory.return_value.toggle.assert_not_called()
        self.factory.assert_called_with(app.surface_host, 'http://other.test:27180')

    def test_offline_refresh_keeps_editor_stop_and_selection(self):
        app = self.app
        app._show_pane()
        with patch.object(ui.claim, 'request', side_effect=OSError('offline')):
            app._refresh_devices()
        self.assertEqual(app._selected_adapter(), 'control_surface')
        self.factory.return_value.stop.assert_not_called()
        self.factory.return_value.close.assert_not_called()
        self.factory.return_value.toggle.assert_not_called()
        self.assertEqual(app.minikey_quick_stop.options['state'], 'normal')
        self.assertIn('hub offline', app.device_var.get())
        self.assertFalse(hasattr(app, 'surface_inventory'))
        self.assertFalse(hasattr(app, 'surface_open'))
        self.assertEqual(self.factory.call_count, 1)

    def test_advisory_capability_change_does_not_disconnect_owned_relay(self):
        self.app._show_pane()
        for payload in (inventory(enabled=True, qualification=False), inventory(), None):
            with patch.object(ui.claim, 'request', return_value=payload):
                self.app._refresh_devices()
        self.factory.return_value.stop.assert_not_called()
        self.factory.return_value.close.assert_not_called()
        self.factory.return_value.toggle.assert_not_called()

    def test_one_failed_editor_stop_does_not_prevent_the_other(self):
        app = self.app
        app.minikey_editor = Mock()
        app.minikey_editor._stop_media.side_effect = RuntimeError('fixture')
        app.status = CatalogWidget(app.root)
        app._show_pane()
        app._stop_deck_input()
        self.factory.return_value.stop.assert_called_once()
        self.assertIn('Stop incomplete', app.status.options['text'])

    def test_shared_quick_stop_remains_enabled_for_either_editor(self):
        app = self.app
        app.minikey_editor = Mock()
        app._show_pane()
        app._stop_deck_input()
        app.minikey_editor._stop_media.assert_called_once()
        self.factory.return_value.stop.assert_called_once()
        app._close_surface_editor()
        self.assertEqual(app.minikey_quick_stop.options['state'], 'normal')
        app.minikey_editor = None
        app._update_deck_stop()
        self.assertEqual(app.minikey_quick_stop.options['state'], 'disabled')


if __name__ == '__main__':
    unittest.main()
