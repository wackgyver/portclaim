"""Validate the unpacked, OS-isolated artifact without installing it."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from tools import package_linux


class PackageTests(unittest.TestCase):
    def test_reproducible_archive_and_isolated_entrypoint(self):
        self.assertTrue(os.access(package_linux.ROOT / 'deploy/install-receiver.sh', os.X_OK))
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            first = package_linux.build(package_linux.ROOT, root / 'one.tar.gz')
            second = package_linux.build(package_linux.ROOT, root / 'two.tar.gz')
            self.assertEqual(first.read_bytes(), second.read_bytes())
            with tarfile.open(first) as archive:
                names = archive.getnames()
                for expected in ('client/linux/camera.py', 'client/common/camera.py', 'client/webcam_sink.py',
                                 'proto/mjpeg.py', 'docs/webcam.md', 'deploy/linux/packages-camera.arch.txt',
                                 'client/storage_ui.py', 'client/common/storage.py',
                                 'proto/storage_wire.py', 'docs/storage.md',
                                 'client/minikey_ui.py', 'client/common/minikey.py',
                                 'client/common/minikey_receiver.py', 'client/linux/minikey.py',
                                 'proto/minikey.py', 'proto/minikey_media.py', 'docs/minikey.md',
                                 'client/bluetooth_ui.py', 'client/common/bluetooth.py', 'docs/bluetooth.md',
                                 'client/control_surface_ui.py', 'client/surface_connection_ui.py',
                                 'client/common/control_surface.py',
                                 'client/common/control_surface_receiver.py', 'proto/control_surface.py',
                                 'docs/control-surfaces.md', 'docs/streamdock-sdk-source.json',
                                 'docs/streamdock-sdk-LICENSE.txt', 'docs/ajazz-akp03e-sdk-source.json',
                                 'docs/ajazz-akp03e-sdk-LICENSE.txt',
                                 'client/linux/wow_keyboard.py', 'client/linux/wow_voice.py',
                                 'integrations/wow/PortClaimDeck/PortClaimDeck.lua',
                                 'integrations/wow/PortClaimDeck/PortClaimDeck.toc',
                                 'integrations/omarchy/portclaim-wow.xkb', 'docs/wow-deck.md',
                                 'client/common/opendeck.py', 'client/linux/opendeck_provider.py',
                                 'tools/install_opendeck.py', 'integrations/opendeck/manifest.json',
                                 'integrations/opendeck/icon.svg', 'integrations/opendeck/requirements.txt',
                                 'docs/opendeck.md', 'docs/omarchy-dials.md', 'docs/opendeck-controls.md',
                                 'client/common/media_control.py', 'client/linux/media_controls.py',
                                 'client/linux/media_ipc.py', 'client/linux/audio_gate.py',
                                 'client/linux/opendeck_actions.py', 'tools/install_opendeck_actions.py',
                                 'integrations/opendeck-actions/manifest.json',
                                 'integrations/opendeck-actions/property-inspector.html',
                                 'integrations/opendeck-actions/icons/microphone-live.svg',
                                 'integrations/opendeck-actions/icons/camera-off.svg',
                                 'tools/install_opendeck_dials.py',
                                 'integrations/omarchy/opendeck_dial_control.py'):
                    self.assertIn('portclaim-linux/' + expected, names)
                self.assertFalse(any('/windows/' in n or n.endswith('.dll') or '/test_' in n for n in names))
                self.assertFalse(any('/hub/' in n or n.endswith('/storage-unmount-command') for n in names),
                                 'privileged hub helpers must not enter the receiver artifact')
                # Extract only our own verified, relative regular-file members.
                for member in archive.getmembers():
                    self.assertTrue(member.isfile())
                    self.assertNotIn('..', Path(member.name).parts)
                    target = root / member.name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(archive.extractfile(member).read())
            script = root / 'portclaim-linux/client/receiver_app.py'
            report = root / 'report.json'
            env = {**os.environ, 'USB_LOOM_TP_BACKEND': 'native', 'PYTHONDONTWRITEBYTECODE': '1',
                   'PYTHONPATH': '', 'PYTHONNOUSERSITE': '1'}
            run = subprocess.run([sys.executable, str(script), '--check-platform', str(report)],
                                 cwd=root, env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            result = json.loads(report.read_text())
            self.assertTrue(result['native_touchpad'])
            self.assertFalse(result['windows_backend_imported'])
            self.assertFalse(result['driver_imported'])
            self.assertEqual(result['camera_backend'], 'client.linux.camera')
            self.assertEqual(result['media_backend'], 'client.linux.minikey')
