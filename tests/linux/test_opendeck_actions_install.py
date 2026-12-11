import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools import install_opendeck_actions as installer


class ControlsInstallTests(unittest.TestCase):
    def test_inert_source_linked_install_preserves_runtime_and_does_not_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / 'private venv/python'
            runtime.parent.mkdir()
            runtime.symlink_to(sys.executable)
            destination = root / installer.PLUGIN
            with patch('subprocess.Popen', side_effect=AssertionError('must not launch')):
                self.assertEqual(installer.install(installer.ROOT, runtime, destination), destination)
            manifest = json.loads((destination / 'manifest.json').read_text())
            self.assertEqual(len(manifest['Actions']), 2)
            self.assertNotIn('DeviceNamespace', manifest)
            launcher = (destination / 'run').read_text()
            self.assertIn('exec ' + shlex.quote(str(runtime)) + ' -B -m client.linux.opendeck_actions', launcher)
            self.assertIn('export PYTHONPATH=' + shlex.quote(str(installer.ROOT)), launcher)
            self.assertIn('unset USB_LOOM_TOKEN LD_LIBRARY_PATH LD_PRELOAD', launcher)
            self.assertNotIn('opendeck_provider', launcher)
            self.assertNotIn('client.ui', launcher)
            self.assertEqual((destination / 'run').stat().st_mode & 0o777, 0o700)
            for name in installer.ASSETS:
                self.assertEqual((destination / name).read_bytes(),
                                 (installer.ROOT / 'integrations/opendeck-actions' / name).read_bytes())
                self.assertEqual((destination / name).stat().st_mode & 0o777, 0o600)
            with self.assertRaises(ValueError):
                installer.install(installer.ROOT, runtime, destination)
            self.assertEqual((destination / 'run').read_text(), launcher)

    def test_missing_runtime_or_source_does_not_create_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            destination = root / 'plugin'
            for source, runtime in ((installer.ROOT, root / 'missing'), (root, sys.executable)):
                with self.assertRaises(ValueError):
                    installer.install(source, runtime, destination)
                self.assertFalse(destination.exists())

    def test_rejects_existing_and_dangling_symlinks_and_symlink_parent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            actual = root / 'actual'
            actual.mkdir()
            for target in (actual, root / 'missing'):
                link = root / 'plugin'
                link.symlink_to(target)
                with self.assertRaises(ValueError):
                    installer.install(installer.ROOT, sys.executable, link)
                self.assertTrue(link.is_symlink())
                link.unlink()
            (root / 'parent').symlink_to(actual)
            with self.assertRaises(ValueError):
                installer.install(installer.ROOT, sys.executable, root / 'parent/plugin')
            self.assertEqual(list(actual.iterdir()), [])

    def test_partial_write_failure_cleans_only_new_plugin(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            destination = root / 'plugin'
            sentinel = root / 'other-plugin'
            sentinel.write_text('preserve')
            original = Path.open
            def failing(path, *args, **kwargs):
                if path.name == 'property-inspector.html' and args == ('xb',):
                    raise OSError('fake disk error')
                return original(path, *args, **kwargs)
            with patch.object(Path, 'open', failing), self.assertRaises(OSError):
                installer.install(installer.ROOT, sys.executable, destination)
            self.assertFalse(destination.exists())
            self.assertEqual(sentinel.read_text(), 'preserve')

    def test_launcher_strips_token_and_loader_flags_without_starting_plugin(self):
        # Execute only a fake runtime with a wholly synthetic environment; never
        # start OpenDeck, PortClaim, hardware, or an IPC connection.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / "fake 'runtime'"
            runtime.write_text('#!/bin/sh\n'
                               'test -z "${USB_LOOM_TOKEN+x}" || exit 21\n'
                               'test -z "${LD_LIBRARY_PATH+x}" || exit 22\n'
                               'test -z "${LD_PRELOAD+x}" || exit 23\n'
                               'test -z "${PYTHONHOME+x}" || exit 24\n'
                               'test "$PYTHONDONTWRITEBYTECODE" = 1 || exit 25\n'
                               'printf "%s\\n" "$@"\n')
            runtime.chmod(0o700)
            destination = root / 'plugin'
            installer.install(installer.ROOT, runtime, destination)
            result = subprocess.run([str(destination / 'run'), '-port', '12345'],
                                    env={'PATH': '/usr/bin:/bin', 'USB_LOOM_TOKEN': 'synthetic-test-token',
                                         'LD_LIBRARY_PATH': '/nonexistent-test-path', 'LD_PRELOAD': '',
                                         'PYTHONHOME': '/nonexistent-test-python'},
                                    capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines(),
                             ['-B', '-m', 'client.linux.opendeck_actions', '-port', '12345'])
            self.assertNotIn('synthetic-test-token', result.stdout + result.stderr)

    def test_cli_requires_explicit_runtime(self):
        with patch('sys.argv', ['installer']), patch('sys.stderr'), \
                patch.object(installer, 'install') as install:
            with self.assertRaises(SystemExit):
                installer.main()
            install.assert_not_called()
