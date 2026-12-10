"""Read-only readiness evidence for PortClaim's fixed F13–F21 keyboard.

This checks a pinned local file and trusted compositor metadata, NOT loaded-byte
attestation or an atomic focus/input lock. It never creates devices, sends input,
changes configuration, reloads Hyprland, or selects a replacement compositor.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import time

KEYBOARD_NAME = 'portclaim-wow-deck'
KEYMAP_NAME = 'PortClaim WoW F13-F21 v1'
KEYMAP_SHA256 = 'da9fd67bb697c4953fe148ac38fd0f8649447553e86bd94d6fb8fcba3c4cc0cb'
_MAX_FILE = 8192
_MAX_OUTPUT = 262144
_SIGNATURE = re.compile(r'[0-9a-fA-F]{40}_[0-9]{1,20}_[0-9]{1,20}\Z')
_ADDRESS = re.compile(r'(?:0x)?[0-9a-fA-F]{1,32}\Z')
_FILE_ERROR = 'WoW keyboard map/rule is missing, unsafe, or not the approved configuration.'
# Keep this exact block last in input.lua. Both options are DEVICE-ONLY.
# Hyprland otherwise resolves binds through its GLOBAL translation state,
# even when the keyboard has a correct private kb_file.
MANAGED_RULE = '''-- BEGIN PortClaim WoW keyboard v1
-- Only the owned virtual keyboard: never remap the physical keyboard globally.
hl.device({
  name = "portclaim-wow-deck",
  kb_file = os.getenv("HOME") .. "/.config/hypr/portclaim-wow.xkb",
  resolve_binds_by_sym = true,
  keybinds = false,
})
-- END PortClaim WoW keyboard v1'''


def _stamp(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _pin_path(filename, maximum, expected=None):
    """Open each ancestor without following links, then hash a bounded regular file."""
    directory = fd = None
    try:
        path = Path.home() / '.config/hypr' / filename
        if not path.is_absolute() or '..' in path.parts:
            raise ValueError(_FILE_ERROR)
        directory = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        for part in path.parts[1:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW |
                            os.O_CLOEXEC, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK |
                     os.O_CLOEXEC, dir_fd=directory)
        before = os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid() or
                before.st_size > maximum):
            raise ValueError(_FILE_ERROR)
        data = bytearray()
        while len(data) <= maximum:
            chunk = os.read(fd, maximum + 1 - len(data))
            if not chunk:
                break
            data.extend(chunk)
        after = os.fstat(fd)
        digest = hashlib.sha256(data).hexdigest()
        if (len(data) > maximum or _stamp(before) != _stamp(after) or
                (expected is not None and digest != expected)):
            raise ValueError(_FILE_ERROR)
        return (str(path), *_stamp(after), digest), bytes(data)
    except (OSError, ValueError, RuntimeError):
        raise ValueError(_FILE_ERROR) from None
    finally:
        if fd is not None:
            os.close(fd)
        if directory is not None:
            os.close(directory)


def _file_pin():
    map_pin, _ = _pin_path('portclaim-wow.xkb', _MAX_FILE, KEYMAP_SHA256)
    rule_pin, data = _pin_path('input.lua', 65536)
    rule = MANAGED_RULE.encode('utf-8')
    if (data.count(rule) != 1 or not data.rstrip().endswith(rule) or
            KEYBOARD_NAME.encode() in data.split(rule, 1)[0]):
        raise ValueError(_FILE_ERROR)
    return map_pin, rule_pin


def mapping_block_reason() -> str:
    """GUI-hotpath check: local bounded file reads only; no compositor query."""
    try:
        _file_pin()
        return ''
    except ValueError:
        return _FILE_ERROR


def require_function_keys():
    reason = mapping_block_reason()
    if reason:
        raise ValueError(reason)


def _process_identity(pid):
    """Public /proc identity only (no environ, command line, or private data)."""
    try:
        if type(pid) is not int or not 0 < pid <= 2147483647:
            raise ValueError
        proc = Path('/proc') / str(pid)
        owner = proc.stat()
        if owner.st_uid != os.getuid():
            raise ValueError
        exe = os.readlink(proc / 'exe')
        if not exe.startswith('/') or Path(exe).name != 'Hyprland':
            raise ValueError
        with (proc / 'stat').open('rb') as stream:
            data = stream.read(8193)
        if len(data) > 8192:
            raise ValueError
        text = data.decode('ascii')
        head, tail = text.rsplit(')', 1)
        fields = tail.split()
        if (int(head.split('(', 1)[0]) != pid or len(fields) < 20 or
                fields[0] in ('Z', 'X', 'x') or int(fields[19]) <= 0):
            raise ValueError
        again = proc.stat()
        if (again.st_uid != owner.st_uid or again.st_ino != owner.st_ino or
                again.st_dev != owner.st_dev):
            raise ValueError
        return (pid, int(fields[19]), exe, owner.st_dev, owner.st_ino)
    except (OSError, ValueError, IndexError, UnicodeError):
        raise ValueError('WoW keyboard compositor identity is unavailable or unsafe.') from None


def _command(args):
    """One-second command deadline and bounded stdout; stderr is never retained."""
    process = None
    try:
        deadline = time.monotonic() + 1.0
        process = subprocess.Popen(args, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   close_fds=True)
        data = bytearray()
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise ValueError
                chunk = os.read(process.stdout.fileno(), min(8192, _MAX_OUTPUT + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > _MAX_OUTPUT:
                    raise ValueError
        remaining = deadline - time.monotonic()
        if remaining <= 0 or process.wait(timeout=remaining) != 0:
            raise ValueError
        return json.loads(data.decode('utf-8'))
    except (OSError, ValueError, UnicodeError, RecursionError, subprocess.SubprocessError):
        raise ValueError('WoW keyboard compositor query failed or returned invalid data.') from None
    finally:
        if process is not None:
            if process.poll() is None:
                try:
                    process.kill()
                    process.wait(timeout=1)
                except (OSError, subprocess.SubprocessError):
                    pass
            if process.stdout is not None:
                process.stdout.close()


def _address(value):
    return (isinstance(value, str) and _ADDRESS.fullmatch(value) is not None and
            int(value, 16) != 0)


class Guard:
    """One lifecycle: preflight, create once externally, registered, verify.

    False from registered means only that enumeration is pending. Any error is
    terminal for this guard, including compositor restart or file replacement.
    The caller owns bounded polling, device cleanup and all event emission.
    """
    def __init__(self):
        self._signature = self._identity = self._file = self._keyboard = None
        self._ready = False
        self._failed = False

    def _query(self, command):
        return _command(['/usr/bin/hyprctl', '-i', self._signature, '-j', command])

    def _context(self):
        if self._failed or not self._ready:
            raise ValueError('WoW keyboard guard is not ready; a fresh preflight is required.')
        if _file_pin() != self._file:
            raise ValueError('WoW keyboard keymap changed after preflight.')
        self._same_process()

    def _same_process(self):
        if _process_identity(self._identity[0]) != self._identity:
            raise ValueError('WoW keyboard compositor identity changed.')

    def _configuration(self):
        errors = self._query('configerrors')
        if (not isinstance(errors, list) or len(errors) > 256 or
                any(not isinstance(error, str) or error.strip() for error in errors)):
            raise ValueError('WoW keyboard requires a clean compositor configuration.')
        binds = self._query('binds')
        if not isinstance(binds, list) or len(binds) > 4096:
            raise ValueError('WoW keyboard compositor bindings are invalid.')
        for bind in binds:
            if not isinstance(bind, dict):
                raise ValueError('WoW keyboard compositor bindings are invalid.')
            key, code = bind.get('key'), bind.get('keycode')
            if not isinstance(key, str) or type(code) is not int:
                raise ValueError('WoW keyboard compositor bindings are invalid.')
            normalized = key.strip().upper()
            if (normalized in {f'F{n}' for n in range(13, 22)} or
                    191 <= code <= 199 or
                    re.fullmatch(r'CODE:0*(?:19[1-9])', normalized)):
                raise ValueError('WoW keyboard F13–F21 conflicts with a compositor binding.')

    def _keyboards(self):
        devices = self._query('devices')
        if not isinstance(devices, dict) or not isinstance(devices.get('keyboards'), list):
            raise ValueError('WoW keyboard device metadata is invalid.')
        keyboards = devices['keyboards']
        if len(keyboards) > 256 or any(not isinstance(k, dict) or
                                      not isinstance(k.get('name'), str) for k in keyboards):
            raise ValueError('WoW keyboard device metadata is invalid.')
        return [k for k in keyboards if
                re.fullmatch(re.escape(KEYBOARD_NAME) + r'(?:-[0-9]+)?', k['name'])]

    def preflight(self):
        try:
            if self._failed or self._ready:
                raise ValueError('WoW keyboard preflight may only run once per guard.')
            self._file = _file_pin()
            requested = os.environ.get('HYPRLAND_INSTANCE_SIGNATURE')
            if requested is not None and not _SIGNATURE.fullmatch(requested):
                raise ValueError('WoW keyboard compositor selection is invalid.')
            instances = _command(['/usr/bin/hyprctl', 'instances', '-j'])
            if not isinstance(instances, list) or len(instances) > 128:
                raise ValueError('WoW keyboard compositor instances are invalid.')
            candidates = []
            seen = set()
            for instance in instances:
                if (not isinstance(instance, dict) or
                        not isinstance(instance.get('instance'), str) or
                        not _SIGNATURE.fullmatch(instance['instance']) or
                        type(instance.get('pid')) is not int):
                    raise ValueError('WoW keyboard compositor instances are invalid.')
                signature = instance['instance']
                if signature in seen:
                    raise ValueError('WoW keyboard compositor instances are ambiguous.')
                seen.add(signature)
                if requested is not None and signature != requested:
                    continue
                try:
                    identity = _process_identity(instance['pid'])
                except ValueError:
                    continue
                candidates.append((signature, identity))
            if len(candidates) != 1:
                raise ValueError('WoW keyboard requires one live, owned compositor instance.')
            self._signature, self._identity = candidates[0]
            self._configuration()
            if self._keyboards():
                raise ValueError('WoW keyboard already exists; exclusive ownership is required.')
            self._same_process()
            if _file_pin() != self._file:
                raise ValueError('WoW keyboard keymap changed during preflight.')
            self._ready = True
        except ValueError:
            self._failed = True
            raise

    def _registration(self, pending):
        self._context()
        self._configuration()
        keyboards = self._keyboards()
        if not keyboards and pending and self._keyboard is None:
            self._context()
            return False
        if len(keyboards) != 1:
            raise ValueError('WoW keyboard is missing or duplicated.')
        keyboard = keyboards[0]
        address = keyboard.get('address')
        if (keyboard['name'] != KEYBOARD_NAME or
                keyboard.get('active_keymap') != KEYMAP_NAME or
                type(keyboard.get('active_layout_index')) is not int or
                keyboard['active_layout_index'] != 0 or not _address(address)):
            raise ValueError('WoW keyboard effective mapping metadata is not approved.')
        if self._keyboard is not None and address != self._keyboard:
            raise ValueError('WoW keyboard device identity changed.')
        self._context()
        self._keyboard = address
        return True

    def registered(self) -> bool:
        try:
            return self._registration(pending=True)
        except ValueError:
            self._failed = True
            raise

    def verify(self):
        try:
            if self._keyboard is None:
                raise ValueError('WoW keyboard has not completed registration.')
            self._registration(pending=False)
        except ValueError:
            self._failed = True
            raise

    def active_window(self):
        """Return only focus-check fields, never titles or other client metadata."""
        try:
            self._context()
            window = self._query('activewindow')
            self._context()
            if window == {}:
                return {}
            if (not isinstance(window, dict) or not _address(window.get('address')) or
                    type(window.get('pid')) is not int or window['pid'] <= 0 or
                    not isinstance(window.get('class'), str) or len(window['class']) > 512 or
                    type(window.get('xwayland')) is not bool):
                raise ValueError('WoW keyboard active-window metadata is invalid.')
            return {key: window[key] for key in ('address', 'pid', 'class', 'xwayland')}
        except ValueError:
            self._failed = True
            raise
