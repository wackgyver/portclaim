"""AKP03E preview boundary. Import/inventory never load SDK/native code.

Only the isolated capture child loads the locally installed, pinned runtime.
No enumeration fallback, SDK reader threads, reconnects, or input qualification.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import logging
import math
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys
import time

if __package__:
    from .control_surface import wire, _text
    from .control_surface_akp03e import parse_report
else:
    from control_surface import wire, _text
    from control_surface_akp03e import parse_report

MODEL = 'akp03e_v2'
DEFAULT_RUNTIME_ROOT = Path(__file__).resolve().parent / 'akp03e-sdk'
NATIVE_LIBRARY = 'native/usr/lib/x86_64-linux-gnu/libhidapi-hidraw.so.0.0.0'
USB_SHA256 = '1cf516a67f98f2f4c6f7ba9fc3a1ab0b5cf3ee1bd874ef7344b8a973638c1122'
REPORT_SHA256 = 'dcc4c673ba07780331bf546c83476e73501cfb6576620b8dea0c6dd7c9db9fab'
PREVIEW_REASON = 'AKP03E preview: physical input unverified; not hardware qualified.'
BLOCKED_REASON = PREVIEW_REASON + ' Validated local SDK runtime unavailable.'
log = logging.getLogger(__name__)


def _bytes(path, limit):
    with path.open('rb') as stream:
        value = stream.read(limit + 1)
    if len(value) > limit:
        raise ValueError('Metadata exceeds bound')
    return value


def _runtime_manifest(root):
    root = Path(root).resolve()
    value = json.loads(_bytes(root / 'runtime.json', 262144), object_pairs_hook=wire.unique_object)
    if (not isinstance(value, dict)
            or set(value) != {'schema', 'sdk_revision', 'python', 'native_library', 'files'}
            or type(value['schema']) is not int or value['schema'] != 1
            or value['sdk_revision'] != wire.AKP03E_SDK_REVISION
            or value['python'] != [3, 13] or list(sys.version_info[:2]) != [3, 13]
            or value['native_library'] != NATIVE_LIBRARY):
        raise ValueError('Unsupported SDK runtime metadata')
    files = value['files']
    required = {NATIVE_LIBRARY, 'vendor/ajazz_akp03e/__init__.py',
                'vendor/ajazz_akp03e/_device.py', 'vendor/ajazz_akp03e/_transport.py',
                'vendor/ajazz_akp03e/_protocol.py', 'vendor/ajazz_akp03e/_events.py',
                'vendor/hid/__init__.py', 'vendor/PIL/__init__.py'}
    if not isinstance(files, dict) or not required <= files.keys() or len(files) > 4096:
        raise ValueError('Incomplete SDK runtime manifest')
    for name, digest in files.items():
        relative = PurePosixPath(name)
        if (not name or relative.is_absolute() or '..' in relative.parts
                or str(relative) != name or relative.parts[0] not in ('vendor', 'native')
                or not isinstance(digest, str) or re.fullmatch('[0-9a-f]{64}', digest) is None):
            raise ValueError('Invalid runtime file entry')
        path = root / name
        if not path.resolve().is_relative_to(root) or not path.is_file():
            raise ValueError('Runtime file missing or outside installation')
    return root, value


def runtime_available(root=DEFAULT_RUNTIME_ROOT):
    """Cheap local metadata/path check only; child verifies every hash before load."""
    try:
        _runtime_manifest(root)
        return True
    except (OSError, ValueError, TypeError, RecursionError):
        return False


def verify_runtime(root):
    root, manifest = _runtime_manifest(root)
    # No unmanifested importable code, pyc or shared libraries in vendor.
    vendor_paths = list((root / 'vendor').rglob('*'))
    if any(path.is_symlink() for path in vendor_paths):
        raise ValueError('Symlinks are not permitted in vendored SDK code')
    actual = {str(path.relative_to(root)) for path in vendor_paths if path.is_file()}
    expected = {name for name in manifest['files'] if name.startswith('vendor/')}
    if actual != expected or any(name.endswith(('.pyc', '.pyo')) for name in actual):
        raise ValueError('Unmanifested SDK runtime files')
    for name, digest in manifest['files'].items():
        with (root / name).open('rb') as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != digest:
                raise ValueError('SDK runtime integrity failure')
    return root


def _stamp(info):
    return info.st_dev, info.st_ino, info.st_ctime_ns


def cached_binding(root, row, dev_root=Path('/dev')):
    """Read cached sysfs and node metadata, never a device handle or HID library."""
    if (row['model'], row['vid'], row['pid'], row['usb_revision']) != (MODEL, '0300', '3002', '0002'):
        raise ValueError('Only the exact AKP03E revision is enabled for preview')
    usb = Path(root) / row['connection_id']
    before = _stamp(usb.stat())
    if hashlib.sha256(_bytes(usb / 'descriptors', 16384)).hexdigest() != USB_SHA256:
        raise ValueError('USB descriptor mismatch')
    interface = usb / (row['connection_id'] + ':1.0')
    if [_text(interface / key, 8) for key in ('bInterfaceNumber', 'bInterfaceClass',
                                           'bInterfaceSubClass', 'bInterfaceProtocol')] != ['00', '03', '00', '00']:
        raise ValueError('Vendor interface 0 required; keyboard interface excluded')
    endpoints = {}
    for ep in interface.glob('ep_*'):
        endpoints[_text(ep / 'bEndpointAddress', 8).lower()] = int(_text(ep / 'wMaxPacketSize', 8), 16)
    if endpoints != {'82': 512, '03': 1024}:
        raise ValueError('Vendor endpoint mismatch')
    devices = list(interface.glob('0003:0300:3002.*'))
    if len(devices) != 1:
        raise ValueError('Ambiguous vendor HID interface')
    hid = devices[0]
    if (hid / 'driver').resolve().name != 'hid-generic':
        raise ValueError('Vendor HID driver mismatch')
    # This exact descriptor pins usage page FFA0 and the vendor-only report map.
    if hashlib.sha256(_bytes(hid / 'report_descriptor', 4096)).hexdigest() != REPORT_SHA256:
        raise ValueError('Vendor report descriptor mismatch')
    nodes = list(hid.glob('hidraw/hidraw*'))
    if len(nodes) != 1 or re.fullmatch(r'hidraw[0-9]+', nodes[0].name) is None:
        raise ValueError('Ambiguous vendor hidraw node')
    node = Path(dev_root) / nodes[0].name
    info = node.lstat()
    major, minor = map(int, _text(nodes[0] / 'dev', 32).split(':'))
    if not stat.S_ISCHR(info.st_mode) or info.st_rdev != os.makedev(major, minor):
        raise ValueError('Vendor device node mismatch')
    bus, address = (int(_text(usb / key, 8)) for key in ('busnum', 'devnum'))
    if _stamp(usb.stat()) != before:
        raise ValueError('USB binding changed during inspection')
    return {'target': {key: row[key] for key in ('connection_id', 'generation')},
            'hid': str(hid.resolve()), 'node': str(node), 'stamp': _stamp(info),
            'rdev': info.st_rdev, 'usbfs': str(Path(dev_root) / f'bus/usb/{bus:03d}/{address:03d}')}


def current_binding(root, target):
    if __package__:
        from .control_surface import Backend
    else:
        from control_surface import Backend
    target = wire.target(target)
    backend = Backend(root)
    row = backend._identity(target['connection_id'])
    if row['generation'] != target['generation']:
        raise ValueError('Selected USB generation changed')
    binding = cached_binding(root, row)
    if backend._identity(target['connection_id']) != row:
        raise ValueError('Selected USB generation changed during binding')
    return binding


def assert_unowned(binding, proc_root=Path('/proc')):
    """Conservative ownership snapshot, not an atomic OS exclusive claim."""
    selected = {binding['node'], binding['usbfs']}
    for process in Path(proc_root).iterdir():
        if not process.name.isdecimal() or int(process.name) == os.getpid():
            continue
        try:
            for fd in (process / 'fd').iterdir():
                try:
                    name = os.readlink(fd).removesuffix(' (deleted)')
                except FileNotFoundError:
                    continue
                if name in selected:
                    raise RuntimeError('Selected interface already has another owner')
        except FileNotFoundError:
            pass
        # Permission errors are terminal: unknown ownership is not free ownership.


def _load_sdk(runtime_root):
    import multiprocessing
    if multiprocessing.parent_process() is None:
        raise RuntimeError('Native SDK loading is restricted to the capture child')
    root = verify_runtime(runtime_root)
    # Flat server imports the sibling legacy hid.py, including during spawn's
    # __mp_main__ import. Only that exact local module may be displaced here.
    legacy = sys.modules.get('hid')
    legacy_file = getattr(legacy, '__file__', None)
    local_legacy = (isinstance(legacy_file, str)
                    and Path(legacy_file).resolve() == Path(__file__).with_name('hid.py').resolve())
    if any((name == prefix or name.startswith(prefix + '.'))
           and not (name == 'hid' and local_legacy)
           for name in sys.modules for prefix in ('hid', 'ajazz_akp03e', 'PIL')):
        raise RuntimeError('SDK modules were loaded before runtime validation')
    old_path = sys.path[:]
    sys.dont_write_bytecode = True
    try:
        if local_legacy:
            del sys.modules['hid']
        sys.path.insert(0, str(root / 'vendor'))
        import ctypes
        native = ctypes.CDLL(str(root / NATIVE_LIBRARY))
        import hid  # native SONAME has now been preloaded
        if hid.version != (0, 14, 0) or hid.hidapi._handle != native._handle:
            raise RuntimeError('Unexpected HIDAPI runtime library/version')
        from ajazz_akp03e import AKP03E, _events, _protocol, _transport
        from types import SimpleNamespace
        return SimpleNamespace(device=AKP03E, events=_events, protocol=_protocol,
                               transport=_transport.AKP03ETransport, native=native)
    finally:
        sys.path[:] = old_path
        if local_legacy:
            # SDK _transport keeps its genuine imported module reference; the
            # legacy server retains its original registry/module identity.
            sys.modules['hid'] = legacy


def exact_transport(sdk, check):
    """Subclass pinned SDK transport; replace only selection/write safety/close."""
    class ExactTransport(sdk.transport):
        def __init__(self):
            super().__init__()
            self.opens = self.writes = self.plan_index = 0
            self.failed = self.cleanup_failed = False
            p = sdk.protocol
            self.plan = [p.build_init_packet(), p.build_brightness_packet(50),
                         p.build_clear_packet(), p.build_flush_packet()] * 2
            self.keepalive = p.build_keep_alive_packet()

        def plan_output(self, command):
            """Replace a completed plan with only a validated volatile command.

            Keepalive writes do not consume plan positions. No raw-plan API and
            no ever-growing history of image packets.
            """
            import base64
            command = wire.validate_output(command)
            if self.failed or self.opens != 2 or self.plan_index != len(self.plan):
                raise RuntimeError('Incomplete SDK command; no retry')
            p, plan = sdk.protocol, []
            if command['op'] == 'images':
                for key, encoded in sorted(command['images'].items()):
                    data = base64.b64decode(encoded, validate=True)
                    plan.append(p.build_image_announce_packet(int(key) - 1, len(data)))
                    plan.extend(p.build_image_chunk(data[n:n + 1024]) for n in range(0, len(data), 1024))
                    plan.append(p.build_flush_packet())
            elif command['op'] == 'brightness':
                plan.append(p.build_brightness_packet(command['value']))
            else:
                plan = [p.build_clear_packet(), p.build_flush_packet()]
            self.plan, self.plan_index = plan, 0

        def _find_path(self):
            return os.fsencode(check(ownership=True)['node'])

        def open(self):
            if self.failed or self.is_open or self.opens >= 2:
                raise RuntimeError('Unexpected open/reconnect')
            self.opens += 1
            try:
                check(ownership=True)
                super().open()
                check(ownership=True)
                descriptor = self._device.get_report_descriptor()
                if hashlib.sha256(descriptor).hexdigest() != REPORT_SHA256:
                    raise RuntimeError('Opened handle descriptor mismatch')
                log.info('AKP03E preview startup phase %d opened', self.opens)
            except BaseException:
                self.failed = True
                raise

        def write(self, data):
            if self.failed or not self.is_open:
                raise RuntimeError('Transport is not writable')
            try:
                planned = self.plan_index < len(self.plan)
                expected = self.plan[self.plan_index] if planned else self.keepalive
                if data != expected or len(data) != 1025:
                    raise RuntimeError('Write outside approved SDK startup/display/keepalive')
                check(ownership=True)
                self.writes += 1  # Consume before attempting; never replay uncertain writes.
                if planned:
                    self.plan_index += 1
                count = self._device.write(data)
                if count != len(data):
                    raise RuntimeError('Short/uncertain native write')
            except BaseException:
                self.failed = True
                raise

        def close(self):
            # Upstream suppresses HID close errors. Preserve cleanup uncertainty.
            if self.cleanup_failed:
                raise RuntimeError('Transport cleanup remains unconfirmed')
            device, self._device = self._device, None
            if device is not None:
                self.cleanup_failed = True
                device.close()
                self.cleanup_failed = False

    return ExactTransport()


def convert_event(event, types):
    if event is None:
        return None
    if type(event) in (types.ButtonPress, types.ButtonRelease):
        index, limit, prefix = event.key, 9, 'button'
        value = {'kind': 'button', 'state': int(type(event) is types.ButtonPress)}
    elif type(event) in (types.KnobPress, types.KnobRelease, types.KnobTurn):
        index, limit, prefix = event.knob, 3, 'knob'
        if type(event) is types.KnobTurn:
            value = {'kind': 'rotate', 'delta': event.direction}
        else:
            value = {'kind': 'button', 'state': int(type(event) is types.KnobPress)}
    else:
        raise ValueError('Unknown SDK event type')
    if type(index) is not int or not 0 <= index < limit:
        raise ValueError('Invalid zero-based SDK control index')
    return wire.validate_event(MODEL, {**value, 'control': f'{prefix}_{index + 1}'})


class NativeCapture:
    """One synchronous SDK lifecycle. Construction is inert; failures are sticky."""
    def __init__(self, root, target, binding, runtime_root, images=None):
        self.root, self.target, self.binding = Path(root), wire.target(target), binding
        self.runtime_root = Path(runtime_root)
        self.images = wire.validate_images(images or {})
        self.device = self.transport = self.sdk = None
        self.started = self.ready = self.failed = self.closed = self.cleanup_failed = False
        self.last_keepalive = self.last_owner_check = 0.0

    def _check(self, ownership=False):
        if current_binding(self.root, self.target) != self.binding:
            raise RuntimeError('Selected device binding changed; no replacement')
        if ownership or time.monotonic() - self.last_owner_check >= 1:
            assert_unowned(self.binding)
            self.last_owner_check = time.monotonic()
        return self.binding

    def open(self):
        if self.started or self.closed or self.failed:
            raise RuntimeError('Capture cannot reopen')
        self.started = True
        try:
            self._check(ownership=True)
            self.sdk = _load_sdk(self.runtime_root)
            self.image_data = self._decode_images(self.images)  # ALL before USB open/startup writes.
            self.transport = exact_transport(self.sdk, self._check)
            self.device = self.sdk.device(transport=self.transport, brightness=50, auto_reconnect=False)
            self.device.open()
            if self.transport.opens != 2 or self.transport.writes != 8:
                raise RuntimeError('Incomplete SDK startup')
            self.transport.plan_output({'op': 'images', 'images': self.images})
            self._apply_images(self.image_data)
            if self.image_data:
                print(f'AKP03E preview {len(self.image_data)} volatile LCD images applied', file=sys.stderr, flush=True)
            self._keep_alive()
            print('AKP03E preview SDK ready; physical input unverified', file=sys.stderr, flush=True)
            self.ready = True
            return True
        except BaseException:
            self.failed = True
            raise

    def _decode_images(self, images):
        if not images:
            return {}
        import base64
        import io
        from PIL import Image
        result = {}
        for key, encoded in sorted(images.items()):
            data = base64.b64decode(encoded, validate=True)
            with Image.open(io.BytesIO(data)) as image:
                if image.format != 'JPEG' or image.size != (64, 64):
                    raise ValueError('Only protocol3 64x64 JPEG thumbnails are accepted')
                image.load()
            result[key] = data
        return result

    def _apply_images(self, images):
        for key, data in images.items():
            self.device.set_key_image(int(key) - 1, data)
        self._completed_output()

    def _completed_output(self):
        if self.transport.failed or self.transport.plan_index != len(self.transport.plan):
            raise RuntimeError('Incomplete SDK output; no retry')

    def output(self, command):
        if not self.ready or self.failed or self.closed:
            raise RuntimeError('Capture not ready for output')
        try:
            command = wire.validate_output(command)
            # Decode every image BEFORE authorizing any writes for this command.
            images = self._decode_images(command.get('images', {}))
            self._check(ownership=True)
            self.transport.plan_output(command)
            if command['op'] == 'images':
                self._apply_images(images)
            elif command['op'] == 'brightness':
                self.device.set_brightness(command['value'])
            else:
                self.device.clear_all_images()  # Pinned SDK CLE + STP; volatile only.
            self._completed_output()
            self._check(ownership=True)
            return {'applied': True}
        except BaseException:
            self.failed = True
            raise

    def _keep_alive(self):
        self.device.keep_alive()
        self.last_keepalive = time.monotonic()
        print('AKP03E preview keep_alive completed', file=sys.stderr, flush=True)

    def read(self, timeout=.01):
        if not self.started or self.failed or self.closed or self.device is None:
            raise RuntimeError('Capture not readable')
        try:
            if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 <= timeout <= 1:
                raise ValueError('Invalid capture read timeout')
            self._check()
            if time.monotonic() - self.last_keepalive >= 15:
                self._keep_alive()
            raw = self.transport.read(timeout_ms=max(1, math.ceil(timeout * 1000)))
            self._check()
            if raw is None:
                return None
            # The SDK accepts truncated reports and treats any nonzero state as
            # a press. Gate raw bytes before that information is lost, while
            # retaining the pinned SDK parser as the native event source.
            expected = parse_report(raw)
            event = convert_event(self.sdk.protocol.parse_input(raw, device=self.device), self.sdk.events)
            if event != expected:
                raise ValueError('SDK event disagrees with validated input report')
            return event
        except BaseException:
            self.failed = True
            raise

    def close(self, notify=False):
        if self.closed:
            if self.cleanup_failed:
                raise RuntimeError('SDK cleanup remains unconfirmed')
            return
        self.closed = True
        self.cleanup_failed = True
        if self.device is not None:
            self.device.close()
        elif self.transport is not None:
            self.transport.close()
        self.cleanup_failed = False


@dataclass(frozen=True)
class CaptureFactory:
    """Trusted local pickleable factory, never a network import/module/path string."""
    root: Path
    target: dict
    binding: dict
    runtime_root: Path
    images: dict | None = None

    def __call__(self, model):
        if model != MODEL:
            raise ValueError('Only AKP03E preview capture is enabled')
        return NativeCapture(self.root, self.target, self.binding, self.runtime_root, self.images)
