"""Hyprland/XWayland WoW fixed-key sink; no arbitrary keys or commands.

One neutral owned keyboard is prepared and its effective map checked before the
hub claim. Observe never constructs it. Focus/map checks are snapshots, not an
atomic compositor interlock or a game-loaded/chat-editor attestation.
"""
from pathlib import Path
import os
import time

from proto.control_surface import ACTIONS
from client.linux import wow_keyboard

KEYS = {**{f'wow.macro.{n}': 182 + n for n in range(1, 7)},
        'wow.general': 189, 'wow.party': 190, 'wow.whisper': 191}


def mapping_block_reason():
    return wow_keyboard.mapping_block_reason()


def require_function_keys():
    return wow_keyboard.require_function_keys()


def wow_focus(guard):
    """Use the pinned compositor, not possibly stale XWayland root properties."""
    active = guard.active_window()  # Guard failures are terminal, not ordinary focus loss.
    try:
        pid, klass = active.get('pid'), active.get('class', '').lower()
        address = active.get('address')
        if (type(pid) is not int or pid <= 0 or not address or active.get('xwayland') is not True
                or klass not in ('wow.exe', 'world of warcraft')):
            return None
        proc = Path(f'/proc/{pid}')
        if proc.stat().st_uid != os.getuid():
            return None
        with (proc / 'cmdline').open('rb') as f:
            argv = f.read(8192).decode('utf-8', 'replace').replace('\\', '/').lower().split('\0')
        if not any(a.rsplit('/', 1)[-1] == 'wow.exe' for a in argv):
            return None
        return address, pid
    except (OSError, ValueError, TypeError, AttributeError):
        return None


class Sink:
    def __init__(self, enabled_slots=(), *, focus=None):
        self.enabled = {f'wow.macro.{n}' for n in enabled_slots}
        self._focus_override = focus
        self.device = self.media = self.voice = self.guard = None
        self.closed = self.attempted = False
        self.pressed = set()

    def focus(self):
        if self._focus_override is not None:
            return self._focus_override()
        return wow_focus(self.guard) if self.guard is not None else None

    def prepare(self, stop_event=None):
        def cancelled():
            if stop_event is not None and stop_event.is_set():
                raise ValueError('Keyboard preparation cancelled; no keys sent')
        cancelled()
        if self.closed:
            raise ValueError('WoW sink closed')
        if self.device is not None:
            return
        if self.attempted:
            raise ValueError('Keyboard preparation failed; no automatic recreation')
        self.attempted = True
        require_function_keys()
        self.guard = wow_keyboard.Guard()
        self.guard.preflight()
        cancelled()
        from evdev import UInput
        self.device = UInput({1: sorted(KEYS.values())}, name='PortClaim WoW Deck')
        deadline = time.monotonic() + 2
        while not self.guard.registered():
            cancelled()
            if time.monotonic() >= deadline:
                raise ValueError('Owned keyboard registration timed out; no keys sent or recreation')
            time.sleep(.05)  # Read-only bounded admission wait, not a device retry.

    def tap(self, action):
        if self.closed:
            raise RuntimeError('WoW sink closed')
        if action in ACTIONS and action != 'none':
            if self.media is None:
                from client.linux.minikey import Sink as MediaSink
                self.media = MediaSink()
            self.media.tap(action)
            return
        if action not in KEYS and action != 'wow.dictate':
            raise ValueError('Unknown fixed WoW action')
        if action.startswith('wow.macro.') and action not in self.enabled:
            return
        target = self.focus()
        if target is None:
            return
        self.prepare()
        self.guard.verify()
        if self.focus() != target:
            return
        if action == 'wow.dictate':
            if self.voice is None:
                from client.linux.wow_voice import Controller
                self.voice = Controller(self.focus)
            self.voice.toggle()
            return
        code = KEYS[action]
        self.pressed.add(code)
        try:
            self.device.write(1, code, 1)
            self.device.syn()
        finally:
            self.device.write(1, code, 0)
            self.device.syn()
            self.pressed.discard(code)

    def voice_snapshot(self):
        return self.voice.snapshot() if self.voice else ('idle', '')

    def close(self):
        self.closed = True
        failed = False
        for child in (self.voice, self.media):
            if child is not None:
                try:
                    child.close()
                except Exception:
                    failed = True
        if self.device is not None:
            try:
                # A neutral preparation/observation check must emit ZERO keys.
                for code in tuple(self.pressed):
                    self.device.write(1, code, 0)
                    self.device.syn()
                    self.pressed.discard(code)
            except Exception:
                failed = True
            finally:
                self.device.close()
                self.device = None
        if failed:
            raise RuntimeError('WoW action cleanup unconfirmed')
