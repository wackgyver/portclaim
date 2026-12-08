"""Explicit one-shot media receiver. No startup claim or automatic reconnect."""
from __future__ import annotations

from collections import deque
import threading
import time

from client.common.minikey import MiniKeyClient
from proto import minikey_media as wire

_ACTIVE = set()
_ACTIVE_LOCK = threading.Lock()


def shutdown_all(timeout=3):
    """Post-mainloop barrier, including receivers from previously closed windows.

    Close local sinks under the injection gate without waiting for any network
    request/release. A late network completion sees Stop and cannot inject.
    """
    with _ACTIVE_LOCK:
        receivers=tuple(_ACTIVE)
    for receiver in receivers:receiver.stop()
    deadline=time.monotonic()+timeout
    ok=True
    for receiver in receivers:
        ok=receiver._close_local(max(0,deadline-time.monotonic())) and ok
    return ok


def create_sink():
    from client.platforms import media_backend
    return media_backend().Sink()


def frames(response, stop, clock=time.monotonic):
    pending=bytearray();since=clock()
    while not stop.is_set():
        chunk=response.read1(wire.MAX_LINE)
        if not chunk:
            raise OSError('Media stream ended')
        pending.extend(chunk)
        while b'\n' in pending:
            line,_,rest=pending.partition(b'\n')
            if len(line)+1>wire.MAX_LINE or clock()-since>2:
                raise ValueError('Media frame size/time limit')
            pending=bytearray(rest);since=clock()
            yield bytes(line)+b'\n'
        if len(pending)>=wire.MAX_LINE or clock()-since>2:
            raise ValueError('Incomplete/oversized media frame')


class Receiver:
    def __init__(self, client, target, *, sink_factory=create_sink):
        # Own a separate urllib opener; session/owner is preserved, not a Tk object.
        self.client=MiniKeyClient(client.origin,client._token,session=client.session)
        self.target=wire.target(target)
        self.sink_factory=sink_factory
        self.stop_event=threading.Event()
        self.thread=None
        self.lock=threading.Lock()
        self.inject_lock=threading.Lock()
        self.sink=None;self.cleanup_failed=False
        self.state='idle';self.count=0

    def status(self):
        with self.lock:return self.state,self.count

    def _state(self, state):
        with self.lock:self.state=state

    def start(self):
        if self.thread is not None:
            raise RuntimeError('Create a fresh receiver to reconnect')
        self._state('starting')
        self.thread=threading.Thread(target=self._run,name='minikey-media',daemon=True)
        with _ACTIVE_LOCK:_ACTIVE.add(self)
        try:self.thread.start()
        except RuntimeError:
            with _ACTIVE_LOCK:_ACTIVE.discard(self)
            self._state('error — could not start receiver')
            raise

    def stop(self):
        self.stop_event.set()  # No network or blocking join on the Tk thread.

    def _close_local(self, timeout=3):
        if not self.inject_lock.acquire(timeout=timeout):
            self.cleanup_failed=True
            self._state('error — media injection did not drain before shutdown')
            return False
        try:
            if self.sink is not None:
                try:self.sink.close()
                except Exception:
                    self.cleanup_failed=True
                    self._state('error — local media device cleanup failed')
                finally:self.sink=None
            return not self.cleanup_failed
        finally:self.inject_lock.release()

    def _run(self):
        lease=None
        try:
            with self.inject_lock:
                if self.stop_event.is_set():return
                self.sink=self.sink_factory()
            self.client.cancel()  # Starting media explicitly invalidates our old proposal.
            if self.stop_event.is_set():return
            lease=self.client.claim(self.target)
            if self.stop_event.is_set():return
            with self.client.stream(lease) as response:
                guard=wire.Guard();recent=deque();deadline=time.monotonic()+55*60
                for raw in frames(response,self.stop_event):
                    if self.stop_event.is_set():break
                    if time.monotonic()>=deadline:
                        raise ValueError('Media session expired; restart explicitly')
                    action=guard.accept(raw)
                    self._state('receiving')
                    if action is not None:
                        now=time.monotonic()
                        while recent and now-recent[0]>1:recent.popleft()
                        if len(recent)>=40:raise ValueError('Media rate limit')
                        recent.append(now)
                        with self.inject_lock:
                            if self.stop_event.is_set():break
                            self.sink.tap(action)  # No network-held keys.
                            with self.lock:self.count+=1
        except Exception:
            if not self.stop_event.is_set():
                self._state('error — stopped; inspect hub/permissions and reconnect explicitly')
        finally:
            self._close_local()
            if lease is not None:
                try:self.client.release(lease)
                except Exception:pass  # Closed stream/lease deadline releases hub grabs.
            if not self.cleanup_failed and (self.stop_event.is_set() or self.state=='starting'):
                self._state('stopped')
            # Retain failed started receivers so Quit cannot silently claim clean
            # shutdown after their mapper window has already been closed.
            with _ACTIVE_LOCK:
                if not self.cleanup_failed:_ACTIVE.discard(self)
