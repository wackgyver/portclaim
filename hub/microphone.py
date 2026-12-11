"""Atomic mic route control and capture observations; construction/GET never open devices.

The registry lock also guards the final nonblocking UDP send. A route cut therefore
cannot return while an old frame is still waiting to cross that send boundary.
Legacy claims may replace owners, as before; managed actions never do.
"""
from __future__ import annotations

import ipaddress
import threading
import time

LIVE_WINDOW = 0.5


class Error(ValueError):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


class Microphone:
    def __init__(self, lock, routes, *, clock=time.monotonic):
        self.lock = lock
        self.routes = routes
        self.clock = clock
        self.revision = 0
        self.changed = threading.Event()
        self.managed = False
        self.available = True
        self.active = None
        self.failed = False
        self.uncertain = False
        self.state = "off"
        self.last_frame = None
        self.error = None

    def _snapshot(self):
        route = self.routes.get("mic")
        age = max(0.0, self.clock() - self.last_frame) if self.last_frame is not None else None
        state, error = self.state, self.error
        if state == "live" and (age is None or age > LIVE_WINDOW):
            state, error = "error", "stale_frames"
        return {"schema": 1, "revision": self.revision,
                "route": dict(route) if route else None,
                "capture": {"state": state, "last_frame_age": age, "error": error}}

    def snapshot(self):
        with self.lock:
            return self._snapshot()

    @staticmethod
    def _request(body):
        if not isinstance(body, dict) or set(body) != {"op", "revision", "client_id", "dest"}:
            raise Error("exact op, revision, client_id and dest fields required", 400)
        if body["op"] not in ("start", "stop") or type(body["revision"]) is not int or body["revision"] < 0:
            raise Error("invalid microphone operation or revision", 400)
        client, dest = body["client_id"], body["dest"]
        if (not isinstance(client, str) or not client or len(client) > 128
                or client != client.strip() or any(ord(c) < 32 or ord(c) == 127 for c in client)
                or not isinstance(dest, str) or len(dest) > 260 or ":" not in dest):
            raise Error("invalid microphone owner or destination", 400)
        host, port = dest.rsplit(":", 1)
        # AU10 uses AF_INET; no URL, IPv6, whitespace or implicit service names.
        if (not host or any(not (c.isascii() and (c.isalnum() or c in ".-_")) for c in host)
                or not port.isascii() or not port.isdecimal() or not 1 <= int(port) <= 65535):
            raise Error("dest must be host:port", 400)
        if body['op'] == 'start':
            try:
                ipaddress.IPv4Address(host)
            except ipaddress.AddressValueError:
                raise Error('managed microphone Start requires a numeric IPv4 destination', 400) from None
        return client, host, int(port)

    def action(self, body):
        client, host, port = self._request(body)
        with self.lock:
            route = self.routes.get("mic")
            if body["revision"] != self.revision:
                raise Error("microphone revision conflict")
            if route and (route["client_id"], route["dest_host"], route["dest_port"]) != (client, host, port):
                raise Error("microphone owner/destination conflict")
            if body["op"] == "start":
                if not self.available:
                    raise Error("microphone worker disabled", 503)
                if self.uncertain:
                    raise Error("microphone cleanup unconfirmed; restart refused", 503)
                if route:
                    self.managed = True
                    return self._snapshot()  # Idempotent; never retries a failed managed start.
                if self.active is not None:
                    raise Error("microphone is still stopping")
                route = {"adapter": "mic", "client_id": client, "dest_host": host,
                         "dest_port": port, "claimed_at": time.time()}
                self._claim(route, managed=True)
            elif route:
                self._release()
            else:
                # Stop is a revision barrier even when already unclaimed. A
                # dispatched but delayed Start must not apply after this ACK.
                self.revision += 1
                self.changed.set()
                if not self.uncertain and self.active is None:
                    self.state, self.error = "off", None
            return self._snapshot()

    def _claim(self, route, *, managed=False):
        """Caller holds the shared registry lock (including legacy routes)."""
        self.routes["mic"] = dict(route)
        self.revision += 1
        self.managed, self.failed = managed, False
        if not self.uncertain:
            self.state = "stopping" if self.active is not None else "starting"
            self.error, self.last_frame = None, None
        self.changed.set()

    def _release(self):
        """Caller holds the shared registry lock; never used after a CAS precheck."""
        self.routes.pop("mic", None)
        self.revision += 1
        if not self.uncertain:
            self.state = "stopping" if self.active is not None else "off"
            self.error = None
        self.changed.set()

    def begin(self):
        """Reserve one attempt before selection/open, preventing overlapping capture."""
        with self.lock:
            if (self.active is not None or self.uncertain or not self.routes.get("mic")
                    or (self.managed and self.failed)):
                return None
            self.active = self.revision
            self.state, self.error, self.last_frame = "starting", None, None
            return self.active, dict(self.routes["mic"])

    def alive(self, attempt):
        with self.lock:
            return self.active == attempt and self.revision == attempt and "mic" in self.routes

    def forward(self, attempt, sock, packet, destination):
        with self.lock:
            if self.active != attempt or self.revision != attempt or "mic" not in self.routes:
                return False
            # Socket must be nonblocking and destination already resolved outside lock.
            if sock.sendto(packet, destination) != len(packet):
                raise OSError("short microphone datagram")
            self.last_frame = self.clock()
            self.state, self.error = "live", None
            return True

    def stopping(self, attempt):
        with self.lock:
            if self.active == attempt and not self.uncertain:
                self.state = "stopping"

    def finish(self, attempt, *, reaped: bool, error=None):
        with self.lock:
            if self.active != attempt:
                return
            if not reaped:
                # Keep the reservation forever: neither a new claim nor a stop can
                # imply exit. Recovery requires operator inspection/restart.
                self.uncertain = True
                self.state, self.error = "error", "cleanup_unconfirmed"
                return
            self.active = None
            if "mic" not in self.routes:
                self.state, self.error = "off", None
            elif self.revision != attempt:
                self.state, self.error = "starting", None
            else:
                self.failed = True
                self.state, self.error = "error", error or "capture_ended"

    def wait(self, timeout):
        self.changed.wait(timeout)
        self.changed.clear()
