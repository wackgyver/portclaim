"""AKP03E revision-2 pure input decoder and FAKE-ONLY transport seam.

The native SDK bridge reuses parse_report as a strict raw-input gate; this module
itself never opens hardware or loads native code. Adapter remains fake-only.

Static reference: tomekceszke/ajazz-akp03e at
5db8e47ec492c7d46bdfb8399ba6d8910f88eb68 (_constants/_protocol/_events).
No vendor code is imported or executed. Physical acceptance is UNVERIFIED.

Public API:
* parse_report(raw): exact built-in bytes of length 512 -> CS/1 event or None
  for source-defined idle (byte 0 == 0); malformed/unknown active -> ValueError.
* validate_binding(binding): copy of an exact dictionary containing wire.target
  fields connection_id/generation, opaque non-NUL bytes path (1..4096 bytes), and the
  integer fields vendor_id=0x0300, product_id=0x3002, interface_number=0,
  usage_page=0xFFA0, input_size=512, output_size=1024, endpoint_in=0x82,
  endpoint_out=0x03. Sizes are report data sizes, not output report-ID framing.
* Adapter(binding, *, fake_transport=None, fake_factory=None): inject exactly
  one trusted Python fake object OR callable factory(binding_copy)->fake.
  Factory runs once, in open(), and must not acquire resources before returning.
  Neither config flags nor environment variables enable a native factory.
* open()->True is one-shot; read(timeout=.01)->event/None; close(notify=False)
  returns None only for confirmed cleanup (including never-opened adapters).
  AdapterFailure is terminal; QualificationRequired rejects missing injection.
  failure and cleanup_uncertain are read-only diagnostic properties. No paths,
  generation tokens or transport exception details appear in error messages.

Explicit trusted fake contract (NOT the upstream HIDTransport contract):
* binding_snapshot(*, opened: bool)->dict: fresh, independently held identity
  for selected path before open / actual opened handle after open. Includes
  current connection generation. Must be side-effect-free and not enumerate or
  select a substitute. Snapshot is validated and compared in full before/after
  open AND each read. Echoing expected identity is not production attestation.
* open_path(path: bytes)->True: open exactly that path, once, without any writes.
* read(*, timeout: float)->bytes|None: bounded poll; None ONLY means timeout.
* close()->True: positive confirmation all partially acquired resources closed;
  None/False/exception is uncertainty, NOT successful cleanup.
No write, wake, brightness, clear, heartbeat, enumeration or reconnect methods.
Fakes must perform no native/device I/O; injection is a trusted-code testing seam,
not a sandbox that can certify arbitrary Python. Worker owns blocking bounds and
must call close in finally even after partial open. No threads are created here.
Cleanup is attempted at most once; uncertain cleanup remains sticky without
retry side effects. Closing prevents future open/read and any in-flight replay.
"""
from __future__ import annotations

import math
from pathlib import Path

if Path(__file__).with_name('control_surface_protocol.py').is_file():
    import control_surface_protocol as wire
else:
    from proto import control_surface as wire

MODEL = 'akp03e_v2'
INPUT_SIZE = 512
MAX_PATH = 4096
_BUTTONS = {0x01: 1, 0x02: 2, 0x03: 3, 0x04: 4, 0x05: 5, 0x06: 6,
            0x25: 7, 0x30: 8, 0x31: 9}
_PRESSES = {0x33: 1, 0x35: 2, 0x34: 3}
_TURNS = {0x90: (1, -1), 0x91: (1, 1), 0x50: (2, -1), 0x51: (2, 1),
          0x60: (3, -1), 0x61: (3, 1)}
_DESCRIPTOR = {'vendor_id': 0x0300, 'product_id': 0x3002, 'interface_number': 0,
               'usage_page': 0xFFA0, 'input_size': 512, 'output_size': 1024,
               'endpoint_in': 0x82, 'endpoint_out': 0x03}
_BINDING_FIELDS = frozenset(_DESCRIPTOR) | {'connection_id', 'generation', 'path'}


class AdapterFailure(RuntimeError):
    """Terminal fake capture failure; explicitly start a new session, never retry."""


class QualificationRequired(AdapterFailure):
    """Native AKP03E capture is unconditionally unavailable."""


def blocked_transport_factory(*args, **kwargs):
    """Always reject, even with config flags; no imports or transport I/O."""
    raise QualificationRequired('Live AKP03E capture is unqualified and disabled')


def parse_report(raw):
    """Decode source offsets 0 (idle), 9 (action), 10 (press/release state).

    Exact size and binary press state are stricter than upstream's permissive
    short-report/truthiness handling. Bytes cannot contain Python bool states;
    bytearray/list/memoryview and bytes subclasses are rejected, not coerced.
    Upstream defines NO input magic/header or reserved-byte constraints. CRT is
    an OUTPUT header, so do not validate it here. Other bytes are uninterpreted.
    For rotations upstream ignores byte 10 entirely; all 256 values are allowed.
    Idle reports are ignored regardless of uninterpreted action/state bytes.
    """
    if type(raw) is not bytes or len(raw) != INPUT_SIZE:
        raise ValueError('Expected exactly 512 input bytes')
    if raw[0] == 0:
        return None
    action, state = raw[9], raw[10]
    if action in _TURNS:
        knob, delta = _TURNS[action]
        event = {'kind': 'rotate', 'control': f'knob_{knob}', 'delta': delta}
    elif action in _BUTTONS or action in _PRESSES:
        if state not in (0, 1):
            raise ValueError('Invalid AKP03E press state')
        control = (f'button_{_BUTTONS[action]}' if action in _BUTTONS
                   else f'knob_{_PRESSES[action]}')
        event = {'kind': 'button', 'control': control, 'state': state}
    else:
        raise ValueError('Unknown active AKP03E report')
    return wire.validate_event(MODEL, event)


def validate_binding(binding):
    """Reject keyboard interface, missing/extra fields and all coercions."""
    if type(binding) is not dict or set(binding) != _BINDING_FIELDS:
        raise ValueError('An exact AKP03E binding is required')
    target = wire.target({key: binding[key] for key in ('connection_id', 'generation')})
    if any(type(binding[key]) is not str for key in target):
        raise ValueError('Invalid AKP03E target')
    path = binding['path']
    # A future native CString boundary must not silently truncate an exact path.
    if type(path) is not bytes or not 1 <= len(path) <= MAX_PATH or b'\x00' in path:
        raise ValueError('Invalid opaque AKP03E path')
    for key, expected in _DESCRIPTOR.items():
        if type(binding[key]) is not int or binding[key] != expected:
            raise ValueError('AKP03E descriptor does not match')
    return {**target, 'path': path, **_DESCRIPTOR}


class Adapter:
    """Single-worker pull lifecycle. No automatic cleanup/reopen in read/open."""

    def __init__(self, binding, *, fake_transport=None, fake_factory=None):
        self._binding = validate_binding(binding)
        if fake_transport is None and fake_factory is None:
            blocked_transport_factory()
        if fake_transport is not None and fake_factory is not None:
            raise ValueError('Inject one fake transport or fake factory, not both')
        if fake_factory is not None and not callable(fake_factory):
            raise ValueError('Fake factory must be a trusted Python callable')
        self._transport = fake_transport
        self._factory = fake_factory
        self._state = 'new'
        self._failure = None
        self._open_attempted = False
        self._cleanup_uncertain = False

    @property
    def failure(self):
        return self._failure

    @property
    def cleanup_uncertain(self):
        return self._cleanup_uncertain

    def _fail(self, message):
        if self._failure is None:
            self._failure = message
        raise AdapterFailure(self._failure) from None

    def _require(self, state):
        if self._failure is not None:
            raise AdapterFailure(self._failure)
        if self._state != state:
            self._fail('AKP03E lifecycle is terminal or out of order')

    def _confirm(self, *, opened):
        observed = validate_binding(self._transport.binding_snapshot(opened=opened))
        if observed != self._binding:
            raise AdapterFailure('AKP03E binding changed')

    def open(self):
        self._require('new')
        self._state = 'opening'  # Latch before any injected Python executes.
        try:
            if self._factory is not None:
                self._transport = self._factory(dict(self._binding))
            self._require('opening')
            if not all(callable(getattr(self._transport, name, None)) for name in
                       ('binding_snapshot', 'open_path', 'read', 'close')):
                raise AdapterFailure('Invalid fake transport contract')
            self._confirm(opened=False)
            self._require('opening')
            self._open_attempted = True  # Even a throwing open may acquire resources.
            try:
                opened = self._transport.open_path(self._binding['path'])
            finally:
                if self._state != 'opening':
                    # Even a late false return/exception can follow acquisition.
                    self._cleanup_uncertain = True
            self._require('opening')
            if opened is not True:
                raise AdapterFailure('AKP03E open was not confirmed')
            self._confirm(opened=True)
            self._require('opening')
            self._state = 'open'
            return True
        except BaseException as exc:
            if self._open_attempted and self._state != 'closed':
                self._cleanup_uncertain = True
            if self._failure is None:
                self._failure = 'AKP03E open failed'
            if not isinstance(exc, Exception):
                raise
            raise AdapterFailure(self._failure) from None

    def read(self, timeout=.01):
        self._require('open')
        try:
            if (type(timeout) not in (int, float) or not math.isfinite(timeout)
                    or not 0 <= timeout <= 1):
                raise ValueError('Invalid read timeout')
            self._confirm(opened=True)
            self._require('open')
            raw = self._transport.read(timeout=float(timeout))
            self._require('open')
            self._confirm(opened=True)
            self._require('open')
            return None if raw is None else parse_report(raw)
        except BaseException as exc:
            if self._failure is None:
                self._failure = 'AKP03E read failed'
            if not isinstance(exc, Exception):
                raise
            raise AdapterFailure(self._failure) from None

    def close(self, notify=False):
        """Stop once; never sends notifications. Preserve cleanup uncertainty."""
        if self._state == 'closed':
            if self._cleanup_uncertain:
                raise AdapterFailure('AKP03E cleanup remains unconfirmed')
            return None
        self._state = 'closed'  # No resurrection, including reentrant transports.
        if not self._open_attempted:
            return None
        self._cleanup_uncertain = True  # Interruption is not cleanup confirmation.
        try:
            if self._transport.close() is not True:
                raise AdapterFailure('AKP03E cleanup remains unconfirmed')
        except BaseException as exc:
            if self._failure is None:
                self._failure = 'AKP03E cleanup remains unconfirmed'
            if not isinstance(exc, Exception):
                raise
            raise AdapterFailure('AKP03E cleanup remains unconfirmed') from None
        self._cleanup_uncertain = False
        return None
