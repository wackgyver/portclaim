import json
from pathlib import Path
import sys
import tempfile
import unittest

from tools import install_opendeck as installer


class ProviderInstallTests(unittest.TestCase):
    def test_install_is_explicit_inert_and_preserves_venv_path(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            python = root / 'private venv/python'
            python.parent.mkdir()
            python.symlink_to(sys.executable)
            dest = root / installer.PLUGIN
            installer.install(installer.ROOT, python, dest)
            manifest = json.loads((dest / 'manifest.json').read_text())
            self.assertEqual(manifest['DeviceNamespace'], 'pc')
            self.assertEqual(manifest['Actions'], [])
            launcher = (dest / 'run').read_text()
            self.assertIn(str(python), launcher)
            self.assertIn('unset LD_LIBRARY_PATH LD_PRELOAD PYTHONHOME', launcher)
            self.assertNotIn('USB_LOOM_TOKEN', launcher)
            self.assertEqual((dest / 'run').stat().st_mode & 0o777, 0o700)
            before = (dest / 'run').read_bytes()
            with self.assertRaises(ValueError):
                installer.install(installer.ROOT, python, dest)
            self.assertEqual((dest / 'run').read_bytes(), before)

    def test_missing_runtime_does_not_create_destination(self):
        with tempfile.TemporaryDirectory() as root:
            dest = Path(root) / 'plugin'
            with self.assertRaises(ValueError):
                installer.install(installer.ROOT, Path(root) / 'missing-python', dest)
            self.assertFalse(dest.exists())
