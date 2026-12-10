"""Optional helper installation uses temporary homes; no desktop actions."""
from pathlib import Path
import subprocess
import tempfile
import unittest
from tools import install_opendeck_dials as installer


class DialInstallTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name) / 'home with spaces'

    def test_dry_run_has_no_writes(self):
        paths = installer.install(self.home, dry_run=True)
        self.assertEqual(len(paths), 2)
        self.assertFalse(self.home.exists())

    def test_install_copies_only_helper_and_launcher_and_help_is_inert(self):
        paths = installer.install(self.home)
        control, launcher = paths
        self.assertEqual(control.read_bytes(), (installer.ROOT / 'integrations/omarchy/opendeck_dial_control.py').read_bytes())
        self.assertEqual(control.stat().st_mode & 0o777, 0o600)
        self.assertEqual(launcher.stat().st_mode & 0o777, 0o700)
        self.assertEqual(control.parent.stat().st_mode & 0o777, 0o700)
        self.assertIn('unset LD_LIBRARY_PATH LD_PRELOAD PYTHONHOME PYTHONPATH', launcher.read_text())
        self.assertIn('/usr/bin/python3 -I -B', launcher.read_text())
        env = {'HOME': str(self.home), 'PATH': '/usr/bin:/bin', 'PYTHONDONTWRITEBYTECODE': '1'}
        result = subprocess.run([str(launcher), '--help'], env=env, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('no HID access', result.stdout)
        self.assertFalse((self.home / '.config').exists())
        self.assertFalse((self.home / '.local/state').exists())
        self.assertEqual(sorted(p for p in self.home.rglob('*') if p.is_file()), sorted(paths))

    def test_existing_install_or_launcher_is_never_replaced(self):
        paths = installer.install(self.home)
        before = {p: p.read_bytes() for p in paths}
        for dry in (True, False):
            with self.assertRaisesRegex(ValueError, 'exists'):
                installer.install(self.home, dry_run=dry)
        self.assertEqual(before, {p: p.read_bytes() for p in paths})

    def test_existing_launcher_does_not_create_library(self):
        launcher = self.home / '.local/bin/opendeck-dial-control'
        launcher.parent.mkdir(parents=True)
        launcher.write_text('preserve existing command')
        with self.assertRaises(ValueError):
            installer.install(self.home)
        self.assertEqual(launcher.read_text(), 'preserve existing command')
        self.assertFalse((self.home / '.local/lib').exists())

    def test_dangling_destination_symlink_is_refused(self):
        library = self.home / '.local/lib/opendeck/dial-controls'
        library.parent.mkdir(parents=True)
        library.symlink_to(self.home / 'absent')
        with self.assertRaises(ValueError):
            installer.install(self.home)
        self.assertTrue(library.is_symlink())
        self.assertFalse((self.home / '.local/bin').exists())

    def test_source_symlink_missing_source_and_relative_home_refused(self):
        source = Path(self.temp.name) / 'source'
        helper = source / 'integrations/omarchy/opendeck_dial_control.py'
        helper.parent.mkdir(parents=True)
        helper.symlink_to(installer.ROOT / 'integrations/omarchy/opendeck_dial_control.py')
        with self.assertRaises(ValueError):
            installer.install(self.home, source=source)
        with self.assertRaises(ValueError):
            installer.install(self.home, source=source / 'absent')
        with self.assertRaises(ValueError):
            installer.install(Path('relative'))
        self.assertFalse(self.home.exists())


if __name__ == '__main__':
    unittest.main()
