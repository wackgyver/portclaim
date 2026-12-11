"""Bounded same-user media controls. No hub credentials or implicit activation.

One request/response per connection; a lost command response is never retried.
The Linux abstract address belongs to the receiver process lifetime.
"""
from __future__ import annotations

import json
import os
import socket
import threading
import time

from client.common.opendeck import check_peer
from proto.control_surface import unique_object

MAX_MESSAGE = 4096


def address():
    return '\0portclaim-media-' + str(os.getuid())


def _receive(sock, deadline):
    raw = bytearray()
    while b'\n' not in raw:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Media control deadline exceeded')
        sock.settimeout(remaining)
        data = sock.recv(min(1024, MAX_MESSAGE + 1 - len(raw)))
        if not data:
            raise ValueError('Incomplete media control message')
        raw.extend(data)
        if len(raw) > MAX_MESSAGE:
            raise ValueError('Media control message too large')
    if not raw.endswith(b'\n') or raw.count(b'\n') != 1:
        raise ValueError('One media control message required')
    value = json.loads(raw, object_pairs_hook=unique_object)
    if not isinstance(value, dict):
        raise ValueError('Invalid media control message')
    return value


def _send(sock, value, deadline):
    raw = json.dumps(value, separators=(',', ':'), allow_nan=False).encode() + b'\n'
    if len(raw) > MAX_MESSAGE:
        raise ValueError('Media control message too large')
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError('Media control deadline exceeded')
    sock.settimeout(remaining)
    sock.sendall(raw)


def request(message, timeout=1.0, *, endpoint=None):
    """Exactly one attempt, including mutations. Caller resyncs with status only."""
    deadline = time.monotonic() + min(2.0, max(.05, timeout))
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(max(.001, deadline - time.monotonic()))
        sock.connect(address() if endpoint is None else endpoint)
        check_peer(sock)
        _send(sock, message, deadline)
        return _receive(sock, deadline)


class Server:
    """Single bounded handler; no connection thread or unbounded command queue."""
    def __init__(self, handler, *, endpoint=None):
        self.handler = handler
        self.endpoint = address() if endpoint is None else endpoint
        self.stopped = threading.Event()
        self.sock = None
        self.thread = None

    def start(self):
        if self.thread is not None:
            raise RuntimeError('Media server already started')
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(self.endpoint)  # Never evict an existing receiver.
            sock.listen(4)
            sock.settimeout(.1)
        except BaseException:
            sock.close()
            raise
        self.sock = sock
        self.thread = threading.Thread(target=self._run, name='media-local-control', daemon=True)
        self.thread.start()

    def _run(self):
        while not self.stopped.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                try:
                    check_peer(conn)
                    deadline = time.monotonic() + .5
                    message = _receive(conn, deadline)
                    if self.stopped.is_set():
                        break
                    result = self.handler(message)
                    _send(conn, result, deadline)
                except (OSError, ValueError, TypeError, RecursionError):
                    pass  # Never print request bodies or replay a command.

    def close(self):
        self.stopped.set()
        if self.sock is not None:
            self.sock.close()
        if self.thread is not None:
            self.thread.join(1)
            if self.thread.is_alive():
                raise RuntimeError('Media listener shutdown unconfirmed')
