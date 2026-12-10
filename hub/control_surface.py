"""Cached USB inventory and explicit AKP03E preview capture.

A recognized VID/PID is not hardware qualification. Import/construction are inert;
inventory only reads cached metadata. SDK/native code belongs to a capture child.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sys

if Path(__file__).with_name('control_surface_protocol.py').is_file():
    import control_surface_protocol as wire
else:
    _ROOT = str(Path(__file__).resolve().parent.parent)
    if _ROOT not in sys.path:
        sys.path.insert(0, _ROOT)
    from proto import control_surface as wire

REASON = ('AKP03E preview: physical input unverified; not hardware qualified. '
          'Validated local SDK runtime unavailable.')


def _sdk():
    if __package__:
        from . import control_surface_sdk
    else:
        import control_surface_sdk
    return control_surface_sdk


def _text(path, limit=128):
    with path.open('rb') as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('Oversized USB metadata')
    return raw.decode('utf-8').strip()


class Backend:
    def __init__(self, root=Path('/sys/bus/usb/devices'), *, runtime_root=None):
        self.root = Path(root)
        self.runtime_root = (Path(__file__).parent / 'akp03e-sdk'
                             if runtime_root is None else Path(runtime_root))

    @property
    def available(self):
        return _sdk().runtime_available(self.runtime_root)

    @property
    def reason(self):
        return _sdk().PREVIEW_REASON if self.available else REASON

    def _identity(self, connection_id):
        wire.target({'connection_id': connection_id, 'generation': '0' * 64})
        path = self.root / connection_id
        before = path.stat()
        vid, pid = (int(_text(path / name, 8), 16) for name in ('idVendor', 'idProduct'))
        model = wire.model_for_usb(vid, pid)
        if model is None:
            raise ValueError('No matching SDK template')
        bus, address = (int(_text(path / name, 8)) for name in ('busnum', 'devnum'))
        if not (1 <= bus <= 255 and 1 <= address <= 127):
            raise ValueError('Invalid USB address')
        revision = _text(path / 'bcdDevice', 8)
        if len(revision) != 4 or any(c not in '0123456789abcdefABCDEF' for c in revision):
            raise ValueError('Invalid USB revision')
        with (path / 'descriptors').open('rb') as stream:
            descriptors = stream.read(16385)
        if not descriptors or len(descriptors) > 16384:
            raise ValueError('Invalid cached USB descriptors')
        try:
            product = _text(path / 'product', 256)
        except FileNotFoundError:
            product = wire.model_spec(model)['title']
        product = ''.join(c if c.isprintable() else ' ' for c in product)[:100]
        after = path.stat()
        if (before.st_ino, before.st_ctime_ns) != (after.st_ino, after.st_ctime_ns):
            raise ValueError('USB connection changed during inventory')
        generation = hashlib.sha256(json.dumps([
            connection_id, bus, address, before.st_ino, before.st_ctime_ns,
            vid, pid, revision, hashlib.sha256(descriptors).hexdigest(),
        ]).encode()).hexdigest()
        return {'connection_id': connection_id, 'generation': generation, 'model': model,
                'vid': f'{vid:04x}', 'pid': f'{pid:04x}', 'usb_revision': revision,
                'product': product, 'qualified': False, 'capture_available': False}

    def identity(self, connection_id):
        row = self._identity(connection_id)
        if row['model'] == _sdk().MODEL and self.available:
            try:
                _sdk().cached_binding(self.root, row)
                if self._identity(connection_id) != row:
                    raise ValueError('USB generation changed during preview inspection')
                row['capture_available'] = True
            except (OSError, ValueError):
                pass  # Candidate stays visible, but cannot capture.
        return row

    def snapshot(self):
        rows = []
        try:
            paths = self.root.iterdir()
            for count, path in enumerate(paths):
                if count >= 2048:
                    raise ValueError('USB inventory limit exceeded')
                try:
                    row = self.identity(path.name)
                except (OSError, ValueError):
                    continue
                rows.append(row)
                if len(rows) > 64:
                    raise ValueError('Control-surface inventory limit exceeded')
        except FileNotFoundError:
            return []
        return sorted(rows, key=lambda row: row['connection_id'])

    def verify(self, target, model):
        target = wire.target(target)
        wire.model_spec(model)
        row = self.identity(target['connection_id'])
        if row['generation'] != target['generation'] or row['model'] != model:
            raise ValueError('Device changed or profile model mismatches; inspect and select again')
        return row

    @contextmanager
    def capture(self, target, model, *, images=None):
        sdk = _sdk()
        if model != sdk.MODEL:
            raise RuntimeError('Only AKP03E preview capture is enabled; other models unavailable')
        if not self.available:
            raise RuntimeError(self.reason)
        row = self.verify(target, model)
        if not row['capture_available']:
            raise RuntimeError('Exact AKP03E vendor binding unavailable for preview')
        # Trusted metadata is rebound now, not accepted as a network device path.
        binding = sdk.current_binding(self.root, target)
        factory = sdk.CaptureFactory(self.root, wire.target(target), binding, self.runtime_root,
                                     wire.validate_images(images or {}))
        if __package__:
            from .control_surface_worker import WorkerCapture
        else:
            from control_surface_worker import WorkerCapture
        with WorkerCapture(model, factory=factory) as source:
            yield source
