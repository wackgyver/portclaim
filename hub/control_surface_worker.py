"""Isolated CS/1 capture; native SDKs load only inside the owned child.

Hardware qualification remains EMPTY. A selected, installed AKP03E preview may
supply its explicit native factory; the default and other models remain blocked.
StreamDock input vocabulary follows revision fc124cb5bc8fe0cd6c72d3f2af80588adc7dcffb.
Trusted factories return SDK-shaped fakes or synchronous AKP03E adapters. They run under multiprocessing spawn, not fork. Spawn serializes
trusted startup arguments internally; event/control IPC is bounded JSON over a
private socketpair, never Connection.recv/pickle or stdout. Factories must be
module-level spawn-compatible callables, never remote import-path strings.
"""
from __future__ import annotations

import json
import math
import multiprocessing
from pathlib import Path
import queue
import select
import socket
import threading
import time

if Path(__file__).with_name('control_surface_protocol.py').is_file():
    import control_surface_protocol as wire
else:
    from proto import control_surface as wire

QUALIFIED_MODELS = frozenset()
QUEUE_LIMIT = 64
MAX_AGE = 1.0
STARTUP_TIMEOUT = 4.0
HEARTBEAT = .1
IO_TIMEOUT = .25
OUTPUT_TIMEOUT = 1.0
OUTPUT_ACK_LIMIT = 128
JOIN_TIMEOUT = .35
_STOP = b'{"stop":true}\n'
_ERRORS = frozenset(('callback overflow', 'invalid callback', 'capture failed', 'stale callback'))


class WorkerFailure(RuntimeError):
    """Terminal capture failure; caller must stop the stream, never retry."""


class QualificationRequired(WorkerFailure):
    pass


def blocked_sdk_factory(model):
    wire.model_spec(model)
    # Deliberately unconditional: adding a model to a list is NOT qualification.
    raise QualificationRequired('Live SDK capture is unqualified and disabled')


def _value(event, name):
    value = getattr(event, name, None)
    return getattr(value, 'value', value)


def normalize_event(model, event):
    """Adapt SDK InputEvent / enum-shaped fakes without importing SDK modules.

    UNKNOWN alone is ignored. Malformed/unsupported known events fail closed.
    N4Pro secondary keys produce BUTTON(state=0) once per activation, NOT a
    release edge. Rotations/swipes are pulses; touch coordinates are raw only.
    """
    spec = wire.model_spec(model)
    if spec['sdk'] != 'streamdock':
        raise ValueError('This model requires its own input adapter')
    kind = _value(event, 'event_type')
    if kind == 'unknown':
        return None
    if kind == 'button':
        key, state = _value(event, 'key'), getattr(event, 'state', None)
        if type(key) is not int or type(state) is not int or state not in (0, 1):
            raise ValueError('Invalid SDK button')
        control = f'button_{key}'
        if key in spec['pulse_buttons']:
            if state != 0:
                raise ValueError('Invalid SDK activation pulse')
            result = {'kind': 'pulse', 'control': control}
        else:
            result = {'kind': 'button', 'control': control, 'state': state}
    elif kind in ('knob_press', 'knob_rotate'):
        control = _value(event, 'knob_id')
        if kind == 'knob_press':
            result = {'kind': 'button', 'control': control, 'state': getattr(event, 'state', None)}
        else:
            state = getattr(event, 'state', None)
            if state is not None and (type(state) is not int or state != 0):
                raise ValueError('Invalid SDK rotation state')
            direction = _value(event, 'direction')
            if direction not in ('left', 'right'):
                raise ValueError('Invalid SDK rotation')
            result = {'kind': 'rotate', 'control': control, 'delta': -1 if direction == 'left' else 1}
    elif kind == 'swipe':
        state = getattr(event, 'state', None)
        if state is not None and (type(state) is not int or state != 0):
            raise ValueError('Invalid SDK swipe state')
        result = {'kind': 'swipe', 'control': 'touch', 'direction': _value(event, 'direction')}
    elif kind == 'touch_point':
        result = {'kind': 'touch', 'control': 'touch', 'x': getattr(event, 'x', None),
                  'y': getattr(event, 'y', None)}
    else:
        raise ValueError('Unsupported SDK event')
    return wire.validate_event(model, result)


class CallbackAdapter:
    """Synchronous SDK callbacks with a bounded queue and sticky failure latch.

    The SDK swallows callback exceptions, so raising alone cannot signal failure.
    Serializing timestamp + enqueue also preserves order across callback threads.
    """
    def __init__(self, model):
        wire.model_spec(model)
        self.model = model
        self.events = queue.Queue(QUEUE_LIMIT)
        self.failure = None
        self.lock = threading.Lock()

    def __call__(self, device, event):
        with self.lock:
            if self.failure:
                return
            try:
                normalized = normalize_event(self.model, event)
                if normalized is not None:
                    self.events.put_nowait((normalized, int(time.monotonic() * 1000)))
            except queue.Full:
                self.failure = 'callback overflow'
            except Exception:
                self.failure = 'invalid callback'


def _send_error(channel, reason):
    try:
        channel.sendall((json.dumps({'error': reason}) + '\n').encode('ascii'))
    except OSError:
        pass  # EOF/timeout is also terminal at the supervisor.


def _receive_json(channel, limit, deadline):
    """One frame, bounded bytes AND wall time; coalesced extra commands forbidden."""
    raw = bytearray()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise WorkerFailure('Output deadline exceeded')
        channel.settimeout(remaining)
        part = channel.recv(min(4096, limit + 1 - len(raw)))
        if not part:
            raise WorkerFailure('Output IPC closed')
        raw.extend(part)
        if len(raw) > limit:
            raise WorkerFailure('Oversized output frame')
        if b'\n' in raw:
            if not raw.endswith(b'\n') or raw.count(b'\n') != 1:
                raise WorkerFailure('Invalid output framing')
            return json.loads(raw, object_pairs_hook=wire.unique_object)


def _worker_main(channel, output_channel, model, factory):
    """Child entry. Only the selected factory may load/initialize its native SDK."""
    device = None
    channel.settimeout(IO_TIMEOUT)
    output_channel.settimeout(IO_TIMEOUT)
    pull = wire.model_spec(model)['sdk'] == 'ajazz_akp03e'
    adapter = None if pull else CallbackAdapter(model)
    try:
        device = factory(model)
        sequence = 1
        if not pull:
            device.set_key_callback(adapter)
            if wire.model_spec(model)['touch']:
                device.set_touchscreen_callback(adapter, async_run=False)
        if device.open() is not True:
            raise WorkerFailure('Capture open failed')
        # Ready means SDK startup returned, never that physical input was verified.
        ready_ms = int(time.monotonic() * 1000)
        if adapter is not None:
            # SDK-shaped callbacks may arrive inside open(). Do not stamp the
            # initial heartbeat AFTER those queued captures or freshen their age.
            with adapter.lock, adapter.events.mutex:
                if adapter.events.queue:
                    ready_ms = min(ready_ms, adapter.events.queue[0][1])
        channel.sendall(wire.encode(model, sequence, ready_ms))
        last_send = time.monotonic()
        control = bytearray()
        while True:
            if select.select([channel], [], [], .01)[0]:
                part = channel.recv(len(_STOP) + 1)
                if not part:
                    return
                control.extend(part)
                if len(control) > len(_STOP) or not _STOP.startswith(control):
                    raise WorkerFailure('Invalid stop framing')
                if control == _STOP:
                    return
            if select.select([output_channel], [], [], 0)[0]:
                try:
                    command = wire.validate_output(_receive_json(
                        output_channel, wire.MAX_OUTPUT, time.monotonic() + IO_TIMEOUT))
                    if model != 'akp03e_v2':
                        raise WorkerFailure('Output unsupported for this model')
                    result = device.output(command)
                    if (not isinstance(result, dict) or set(result) != {'applied'}
                            or result['applied'] is not True):
                        raise WorkerFailure('Native completion unconfirmed')
                    output_channel.settimeout(IO_TIMEOUT)
                    output_channel.sendall(b'{"applied":true}\n')
                except Exception:
                    output_channel.settimeout(IO_TIMEOUT)
                    _send_error(output_channel, 'output failed')
                    raise
            if pull:
                # Own the synchronous read in this child, not an SDK callback pool.
                # Stamp before the bounded read: slow reads cannot freshen events.
                captured_ms = int(time.monotonic() * 1000)
                event = device.read(timeout=.01)
                if event is not None:
                    event = wire.validate_event(model, event)
            else:
                with adapter.lock:
                    if adapter.failure:
                        _send_error(channel, adapter.failure)
                        return
                    try:
                        event, captured_ms = adapter.events.get_nowait()
                    except queue.Empty:
                        event, captured_ms = None, int(time.monotonic() * 1000)
            now = time.monotonic()
            if now - captured_ms / 1000 > MAX_AGE:
                _send_error(channel, 'stale callback')
                return
            if event is not None or now - last_send >= HEARTBEAT:
                sequence += 1
                channel.sendall(wire.encode(model, sequence, captured_ms, event))
                last_send = now
    except Exception:
        _send_error(channel, 'capture failed')
    finally:
        # Close IPC first so even a hung SDK-shaped close is visible to parent.
        channel.close()
        output_channel.close()
        if device is not None:
            try:
                device.close(notify=False)
            except BaseException:
                # Preserve abnormal exit without leaking SDK/device diagnostics.
                raise SystemExit(1) from None


class _Frames:
    """Bounded private IPC parser; shared host monotonic time, no clock offset."""
    def __init__(self, model, clock=time.monotonic):
        self.clock = clock
        self.guard = wire.Guard(model, clock=clock)
        self.buffer = bytearray()

    def accept(self, raw):
        if type(raw) is not bytes or len(raw) > wire.MAX_LINE or not raw.endswith(b'\n'):
            raise WorkerFailure('Invalid worker framing')
        try:
            value = json.loads(raw, object_pairs_hook=wire.unique_object)
            if isinstance(value, dict) and set(value) == {'error'} and value['error'] in _ERRORS:
                raise WorkerFailure('Worker: ' + value['error'])
            event = self.guard.accept(raw)
            captured = value['sent_ms'] / 1000
            if not -.05 <= self.clock() - captured <= MAX_AGE:
                raise ValueError('Stale worker frame')
        except (ValueError, TypeError, KeyError, RecursionError, UnicodeError):
            raise WorkerFailure('Invalid or stale worker frame') from None
        return [] if event is None else [(event, captured)]

    def pop(self):
        end = self.buffer.find(b'\n')
        if end < 0:
            if len(self.buffer) >= wire.MAX_LINE:
                raise WorkerFailure('Oversized worker frame')
            return None
        raw = bytes(self.buffer[:end + 1])
        del self.buffer[:end + 1]
        return self.accept(raw)


class WorkerCapture:
    """Single-reader supervisor. Construction starts one child; never restarts.

    read() returns at most one timestamped event, or [] while awaiting/receiving
    a heartbeat. A dead, stale, malformed or overflowing worker raises a sticky
    WorkerFailure and is closed. close() bounds own-child wait. Only a confirmed
    zero exit without forced signals/errors is idempotent success; uncertain
    cleanup stays a failure on every later close, without repeated signals.
    """
    def __init__(self, model, factory=blocked_sdk_factory):
        wire.model_spec(model)
        if factory is blocked_sdk_factory:
            blocked_sdk_factory(model)  # Reject before process creation/imports.
        if not callable(factory):
            raise ValueError('Factory must be a trusted Python callable')
        self.model = model
        self._frames = _Frames(model)
        self._failure = None
        self._closed = False
        self._cleanup_failed = False
        self._last_frame = time.monotonic()
        self._received = False
        self._output_heartbeat_until = 0.0
        self._frame_ready = threading.Event()
        self._output_lock = threading.RLock()
        self._channel, child_channel = socket.socketpair()
        self._output_channel, child_output = socket.socketpair()
        for channel in (self._channel, child_channel, self._output_channel, child_output):
            channel.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8192)
        self._channel.settimeout(IO_TIMEOUT)
        self._process = multiprocessing.get_context('spawn').Process(
            target=_worker_main, args=(child_channel, child_output, model, factory), daemon=True)
        try:
            self._process.start()
        except BaseException:
            self._channel.close()
            self._output_channel.close()
            raise
        finally:
            child_channel.close()
            child_output.close()

    def _heartbeat_deadline(self):
        ordinary = self._last_frame + (MAX_AGE if self._received else STARTUP_TIMEOUT)
        # The same child does native output and emits heartbeats. One bounded
        # command may cross the prior heartbeat deadline. Allow its fixed ACK
        # deadline plus one loop/IPC margin, NOT fresher input timestamps or an
        # unlimited pause. A hung output still fails at OUTPUT_TIMEOUT.
        return max(ordinary, getattr(self, '_output_heartbeat_until', 0.0))

    def read(self, timeout=.25):
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 <= timeout <= 1:
            raise ValueError('Read timeout must be between zero and one second')
        if self._failure:
            raise WorkerFailure(self._failure)
        if self._closed:
            raise WorkerFailure('Worker capture is closed')
        try:
            deadline = time.monotonic() + timeout
            while True:
                if not self._process.is_alive():
                    raise WorkerFailure('Worker exited; restart explicitly')
                remaining_age = self._heartbeat_deadline() - time.monotonic()
                if remaining_age <= 0:
                    raise WorkerFailure('Worker heartbeat expired')
                result = self._frames.pop()
                if result is not None:
                    self._last_frame = time.monotonic()
                    self._received = True
                    self._frame_ready.set()
                    return result
                wait = max(0, min(deadline - time.monotonic(), remaining_age))
                if not select.select([self._channel], [], [], wait)[0]:
                    if time.monotonic() >= self._heartbeat_deadline():
                        raise WorkerFailure('Worker heartbeat expired')
                    return []
                part = self._channel.recv(wire.MAX_LINE)
                if not part:
                    raise WorkerFailure('Worker IPC closed')
                self._frames.buffer.extend(part)
        except (WorkerFailure, OSError, ValueError) as exc:
            self._failure = str(exc) if isinstance(exc, WorkerFailure) else 'Worker IPC failed'
            self.close()
            raise WorkerFailure(self._failure) from None

    def _wait_for_output_liveness(self):
        # ACK may precede consumption of the child's next heartbeat. A burst must
        # wait for that reader, not fail a still-valid grace or extend it forever.
        # Only read() consumes the input channel; no competing reader is created.
        while time.monotonic() - self._last_frame >= MAX_AGE:
            remaining = self._output_heartbeat_until - time.monotonic()
            if remaining <= 0 or self._failure or self._closed:
                raise WorkerFailure('Worker heartbeat expired before output')
            self._frame_ready.clear()
            if time.monotonic() - self._last_frame < MAX_AGE:
                break  # Cover a frame received immediately before clear().
            self._frame_ready.wait(min(remaining, .05))

    def output(self, command):
        command = wire.validate_output(command)
        if not self._output_lock.acquire(blocking=False):
            raise WorkerFailure('Output already in progress; no command sent')
        try:
            if (self.model != 'akp03e_v2' or not self._received or self._closed or self._failure):
                raise WorkerFailure('Output requires a ready active AKP03E capture')
            try:
                raw = (json.dumps(command, separators=(',', ':')) + '\n').encode('ascii')
                if len(raw) > wire.MAX_OUTPUT:
                    raise WorkerFailure('Oversized output frame')
                self._wait_for_output_liveness()
                deadline = time.monotonic() + OUTPUT_TIMEOUT
                self._output_heartbeat_until = deadline + HEARTBEAT + IO_TIMEOUT
                self._output_channel.settimeout(OUTPUT_TIMEOUT)
                self._output_channel.sendall(raw)
                result = _receive_json(self._output_channel, OUTPUT_ACK_LIMIT, deadline)
                if (not isinstance(result, dict) or set(result) != {'applied'}
                        or result['applied'] is not True or self._failure or self._closed):
                    raise WorkerFailure('Output completion unconfirmed')
                return {'applied': True}
            except Exception as exc:
                reason = ('deadline' if isinstance(exc, TimeoutError) or str(exc) == 'Output deadline exceeded'
                          else 'capture' if self._failure else 'completion')
                self._failure = 'Worker output unconfirmed; no retry'
                try:
                    self.close()
                except WorkerFailure as cleanup:
                    cleanup.output_reason = reason
                    raise
                error = WorkerFailure(self._failure)
                error.output_reason = reason  # Fixed categories only, never SDK text or image data.
                raise error from None
        finally:
            self._output_lock.release()

    def close(self):
        # read() failure and HTTP cleanup may race output. USB remains child-owned;
        # bound the drain before teardown and retain any uncertainty.
        lock = getattr(self, '_output_lock', None)
        if lock is None:  # Supports inert supervisor test doubles.
            return self._close()
        if not lock.acquire(timeout=OUTPUT_TIMEOUT + .25):
            self._failure = 'Worker output drain unconfirmed'
            raise WorkerFailure(self._failure)
        try:
            return self._close()
        finally:
            lock.release()

    def _close(self):
        if self._closed:
            if self._cleanup_failed:
                raise WorkerFailure('Worker shutdown remains unconfirmed')
            return
        # Set before closing/teardown: even interruption must remain visible on exit.
        failure_before_cleanup = self._failure
        self._cleanup_failed = True
        self._failure = 'Worker shutdown remains unconfirmed'
        self._closed = True
        uncertain = forced = False
        try:
            self._channel.settimeout(.05)
            try:
                self._channel.sendall(_STOP)
            except OSError:
                pass  # Peer may already have exited cleanly; check exit status below.
        except Exception:
            uncertain = True
        finally:
            try:
                self._channel.close()
                if getattr(self, '_output_channel', None) is not None:
                    self._output_channel.close()
            except Exception:
                uncertain = True
        try:
            self._process.join(JOIN_TIMEOUT)
        except Exception:
            uncertain = True
        # Each operation is attempted at most once. Exceptions do not prevent
        # bounded best-effort management of this child, but can never mean success.
        for stop in (self._process.terminate, self._process.kill):
            try:
                alive = self._process.is_alive()
            except Exception:
                uncertain, alive = True, True
            if not alive:
                break
            forced = True
            try:
                stop()
                self._process.join(JOIN_TIMEOUT)
            except Exception:
                uncertain = True
        try:
            clean = not self._process.is_alive() and self._process.exitcode == 0
        except Exception:
            clean = False
        if uncertain or forced or not clean:
            raise WorkerFailure(self._failure) from None
        self._cleanup_failed = False
        self._failure = failure_before_cleanup

    def __enter__(self):
        # Hold HTTP stream headers until native startup completes. Otherwise the
        # receiver's short per-read deadline would race the initialization cycle.
        try:
            while not self._received:
                self.read()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, kind, value, tb):
        self.close()
