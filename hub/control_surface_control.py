"""Explicit owner-bound CS/1 leases; no startup capture, restart or programming.

One active surface lease per hub in this first batch. Failed acquisition/cleanup
locks out new leases until the operator inspects the worker state. Capture providers
must bound acquisition/teardown; the process worker enforces its own deadlines.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import logging
import secrets
import sys
import threading
import time

if __package__:
    from .control_surface import Backend, wire
else:
    from control_surface import Backend, wire


class Error(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def owner(session, peer):
    wire.secret(session)
    return hashlib.sha256((peer + '\0' + session).encode()).hexdigest()


class Service:
    def __init__(self, backend=None, *, clock=time.monotonic):
        self.backend = Backend() if backend is None else backend
        self.clock = clock
        self.lock = threading.RLock()
        self.output_lock = threading.Lock()  # Never hold state lock during child I/O.
        self.lease = None
        self.failure = None

    def _expire(self):
        if self.lease and self.lease['expires'] <= self.clock():
            if self.lease['attached']:
                self.lease['cancelled'] = True
            else:
                self.lease = None

    def _available(self):
        if self.failure:
            raise Error(self.failure, 409)
        if self.backend.available is not True:
            raise Error(self.backend.reason, 503)

    def snapshot(self):
        with self.lock:
            self._expire()
            status = {'schema': 3, 'sdk_revisions': dict(wire.SDK_REVISIONS),
                      'available': self.backend.available is True and self.failure is None,
                      'reason': self.failure or self.backend.reason,
                      'busy': self.lease is not None,
                      'output': {key: list(ops) for key, ops in wire.OUTPUT_CAPABILITIES.items()}}
        rows = [dict(row, capture_available=row.get('capture_available', False))
                for row in self.backend.snapshot()]
        return {**status, 'devices': rows}

    def _verify(self, target, model):
        row = self.backend.verify(target, model)
        preview = model == 'akp03e_v2' and row.get('capture_available') is True
        if row.get('qualified') is not True and not preview:
            raise Error('Capture is not enabled for this exact device/model', 503)
        return row

    def claim(self, owner, body):
        wire.secret(owner)
        if not isinstance(body, dict) or set(body) not in ({'target', 'model'}, {'target', 'model', 'images'}):
            raise Error('Claim requires an exact target and profile model')
        target = wire.target(body['target'])
        model = body['model']
        wire.model_spec(model)
        images = wire.validate_images(body.get('images', {}))
        if images and model != 'akp03e_v2':
            raise Error('Display images require AKP03E')
        with self.lock:
            self._available()
            self._expire()
            if self.lease is not None:
                raise Error('Control surface busy; explicitly stop the existing session', 409)
            self._verify(target, model)
            self.lease = {'token': secrets.token_hex(32), 'owner': owner, 'target': target,
                          'model': model, 'images': images, 'attached': False, 'cancelled': False,
                          'expires': self.clock() + 10}
            return {'lease': self.lease['token'], 'expires_in': 10, 'model': model}

    def release(self, owner, body):
        wire.secret(owner)
        if not isinstance(body, dict) or set(body) != {'lease'}:
            raise Error('Release requires a lease')
        token = wire.secret(body['lease'])
        with self.lock:
            self._expire()
            lease = self.lease
            if lease and lease['token'] == token and lease['owner'] == owner:
                lease['cancelled'] = True
                if not lease['attached']:
                    self.lease = None
                return {'released': True}
            return {'released': False}

    def output(self, owner, body):
        wire.secret(owner)
        if not isinstance(body, dict) or set(body) != {'lease', 'command'}:
            raise Error('Output requires a lease and typed command')
        token = wire.secret(body['lease'])
        command = wire.validate_output(body['command'])
        # No queued commands: a concurrent caller must explicitly decide what next.
        if not self.output_lock.acquire(blocking=False):
            raise Error('Surface output busy; no command sent', 409)
        try:
            with self.lock:
                self._expire()
                lease = self.lease
                if (not self.alive(owner, token) or lease['model'] != 'akp03e_v2'
                        or lease.get('source') is None or self.failure):
                    raise Error('Surface output requires the owner of a ready active AKP03E stream', 409)
                source = lease['source']
            verified = attempted = False
            try:
                self._verify(lease['target'], lease['model'])
                verified = True
                with self.lock:
                    if not self.alive(owner, token):
                        raise Error('Surface output cancelled before dispatch', 409)
                attempted = True
                result = source.output(command)
                if (not isinstance(result, dict) or set(result) != {'applied'}
                        or result['applied'] is not True):
                    raise RuntimeError('Missing child completion')
                with self.lock:
                    if not self.alive(owner, token):
                        raise RuntimeError('Surface cancelled during output')
                return {'applied': True}
            except Exception as exc:
                if verified and not attempted:
                    # Positively known zero dispatch: normal cancellation is not
                    # an uncertain native write. Dispatched/verification failures
                    # remain sticky and are never retried.
                    raise Error('Surface output cancelled before dispatch', 409) from None
                reason = getattr(exc, 'output_reason', None)
                if reason not in ('deadline', 'capture', 'completion'):
                    reason = 'dispatch' if attempted else 'target verification'
                logging.getLogger(__name__).warning('Control surface output unconfirmed (%s)', reason)
                with self.lock:
                    lease['cancelled'] = True
                    self.failure = 'Surface output unconfirmed; inspect worker state before another session'
                raise Error(self.failure, 409) from None
        finally:
            self.output_lock.release()

    def alive(self, owner, token):
        wire.secret(owner)
        wire.secret(token)
        with self.lock:
            lease = self.lease
            return bool(lease and lease['owner'] == owner and lease['token'] == token
                        and lease['attached'] and not lease['cancelled']
                        and self.clock() < lease['expires'])

    def touch(self, owner, token):
        with self.lock:
            if self.alive(owner, token):
                self.lease['expires'] = self.clock() + 3
                return True
            return False

    @contextmanager
    def stream(self, owner, token):
        wire.secret(owner)
        wire.secret(token)
        with self.lock:
            self._available()
            self._expire()
            lease = self.lease
            if (not lease or lease['owner'] != owner or lease['token'] != token
                    or lease['attached'] or lease['cancelled']):
                raise Error('Surface lease expired, unavailable or already attached', 409)
            lease['attached'] = True  # Retain reservation while acquisition runs.
        entered = False
        capture = None
        try:
            # A claim is only a reservation, not durable qualification/identity.
            # Failed preflight clears it without ever opening the provider. The
            # provider must still verify the exact target at its I/O boundary.
            self._verify(lease['target'], lease['model'])
            if not self.alive(owner, token):
                raise Error('Surface lease expired/cancelled before acquisition', 409)
            try:
                capture = (self.backend.capture(lease['target'], lease['model'], images=lease['images'])
                           if lease.get('images') else self.backend.capture(lease['target'], lease['model']))
                source = capture.__enter__()
                entered = True
            except BaseException:
                with self.lock:
                    self.failure = 'Surface acquisition failed; inspect worker state before another session'
                raise
            if not self.alive(owner, token):
                raise Error('Surface lease expired/cancelled during acquisition', 409)
            self._verify(lease['target'], lease['model'])
            with self.lock:
                if not self.alive(owner, token):
                    raise Error('Surface cancelled before ready', 409)
                lease['source'] = source
            yield lease['model'], source
        finally:
            with self.lock:
                lease['cancelled'] = True
                lease.pop('source', None)
            try:
                if entered:
                    try:
                        # Output has a one-second IPC deadline. Do not close a
                        # provider concurrently with a command still using it.
                        if not self.output_lock.acquire(timeout=3):
                            raise RuntimeError('Surface output did not drain before cleanup')
                        try:
                            capture.__exit__(*sys.exc_info())
                        finally:
                            self.output_lock.release()
                    except BaseException:
                        with self.lock:
                            self.failure = 'Surface cleanup failed; inspect worker state before another session'
                        raise
            finally:
                with self.lock:
                    if self.lease is lease:
                        self.lease = None
