"""Exercise import isolation in fresh interpreters, with hardware packages denied."""
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]


class ImportBoundaryTests(unittest.TestCase):
    def probe(self, code):
        result = subprocess.run([sys.executable, "-c", code], cwd=ROOT,
                                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                                text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_all_common_modules_are_driver_and_desktop_free(self):
        self.probe('''
import importlib, importlib.abc, pkgutil, sys
class Deny(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, *args):
        if fullname.split('.')[0] in {'ctypes', 'tkinter', 'evdev', 'libevdev', 'vgamepad', 'gi', 'pystray', 'StreamDock', 'ajazz_akp03e', 'pyudev', 'hid', 'usb'} or fullname.startswith(('client.windows', 'client.linux')):
            raise AssertionError('Forbidden common dependency: ' + fullname)
sys.meta_path.insert(0, Deny())
import client.common
for module in pkgutil.iter_modules(client.common.__path__, 'client.common.'):
    importlib.import_module(module.name)
''')

    def test_platform_probe_never_imports_other_os_or_opens_devices(self):
        self.probe('''
import importlib.abc, json, socket, ssl, subprocess, sys, tempfile, tkinter, urllib.request
from pathlib import Path
wrong = 'client.linux' if sys.platform == 'win32' else 'client.windows'
class Deny(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, *args):
        if fullname.startswith(wrong) or fullname.split('.')[0] in {'vgamepad', 'evdev', 'libevdev', 'gi', 'pystray'}:
            raise AssertionError('Forbidden platform import: ' + fullname)
def denied(*args, **kwargs):
    raise AssertionError('Probe attempted device/network/process/window I/O')
sys.meta_path.insert(0, Deny())
socket.socket = subprocess.Popen = tkinter.Tk = urllib.request.urlopen = denied
from client.receiver_app import cli
with tempfile.TemporaryDirectory() as d:
    report = Path(d) / 'report.json'
    assert cli(['--check-platform', str(report)]) == 0
    info = json.loads(report.read_text())
    assert not info['driver_imported'] and info['ui_imported']
    assert not info['linux_backend_imported' if sys.platform == 'win32' else 'windows_backend_imported']
''')

    def test_surface_editor_import_and_client_construction_are_inert(self):
        self.probe('''
import importlib.abc, socket, ssl, subprocess, sys, tkinter, urllib.request
class Deny(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, *args):
        if fullname.split('.')[0] in {'StreamDock', 'ajazz_akp03e', 'pyudev', 'hid', 'usb', 'evdev', 'libevdev', 'vgamepad', 'gi'} or fullname.startswith(('client.windows', 'client.linux', 'hub.')):
            raise AssertionError('Surface imported a native/backend dependency: ' + fullname)
def denied(*args, **kwargs):
    raise AssertionError('Surface import/constructor performed I/O')
sys.meta_path.insert(0, Deny())
socket.socket = subprocess.Popen = tkinter.Tk = urllib.request.urlopen = denied
import client.control_surface_ui
import client.surface_connection_ui
from client.common.control_surface import SurfaceClient
SurfaceClient('http://127.0.0.1:9', 'public-fixture-token')
assert not any(name.startswith('StreamDock') for name in sys.modules)
''')

    def test_hub_surface_imports_have_no_native_sdk_or_transport_io(self):
        self.probe('''
import importlib.abc, os, socket, ssl, subprocess, sys
class Deny(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, *args):
        if fullname.split('.')[0] in {'StreamDock', 'ajazz_akp03e', 'hid', 'usb', 'pyudev', 'PIL', 'ctypes'}:
            raise AssertionError('Hub surface imported a native dependency: ' + fullname)
def denied(*args, **kwargs):
    raise AssertionError('Hub surface import/qualification performed I/O')
sys.meta_path.insert(0, Deny())
os.open = socket.socket = subprocess.Popen = denied
from hub import control_surface, control_surface_control, control_surface_worker, control_surface_akp03e
for model in control_surface.wire.MODELS:
    try: control_surface_worker.WorkerCapture(model)
    except control_surface_worker.QualificationRequired: pass
    else: raise AssertionError('Unqualified model opened')
try: control_surface_akp03e.blocked_transport_factory(allow_native=True)
except control_surface_akp03e.QualificationRequired: pass
else: raise AssertionError('Unqualified transport opened')
''')

    def test_original_entrypoint_help_commands(self):
        for command in ('receiver_app.py', 'claim.py', 'trackpad_sink.py', 'mic_sink.py', 'xbox_sink.py', 'webcam_sink.py'):
            with self.subTest(command=command):
                result = subprocess.run([sys.executable, str(ROOT / 'client' / command), '--help'],
                                        cwd=ROOT.parent, text=True, capture_output=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('usage:', result.stdout)
