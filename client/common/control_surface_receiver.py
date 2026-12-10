"""One-shot observer/media receiver. No SDK, Tk, automatic claim or reconnect."""
from __future__ import annotations

from collections import deque
import queue
import threading
import time

from client.common.control_surface import SurfaceClient, SurfaceError, verify_target
from proto import control_surface as wire

_ACTIVE = set()
_ACTIVE_LOCK = threading.Lock()
MAX_EVENTS = 100
EVENT_RATE = 120
ACTION_RATE = 40


def mapped_action_block_reason():
    """Process-wide evidence survives editor close/replacement; no reset API."""
    with _ACTIVE_LOCK:
        return _mapped_block_reason_locked()


def _mapped_block_reason_locked():
    mapped = [r for r in _ACTIVE if not r.observe_only]
    if any(r.cleanup_failed for r in mapped):
        return 'Mapped actions locked: prior local sink cleanup is unconfirmed. Reopening/restarting a session does not reset this safety gate.'
    if mapped:
        return 'Mapped actions locked: another surface session is starting, active or draining.'
    return ''


def create_sink():
    from client.platforms import media_backend
    return media_backend().Sink()


def shutdown_all(timeout=3):
    """Local injection barrier, including receivers whose editors were closed.

    Never wait for network/release here. Return false if local cleanup is uncertain.
    """
    with _ACTIVE_LOCK:
        receivers = tuple(_ACTIVE)
        # Reserve every entry before Stop can let its receiving thread finish.
        # A late shutdown cleanup failure must never appear after registration
        # has already reopened the mapped-action gate.
        for receiver in receivers:
            receiver._cleanup_pending += 1
    for receiver in receivers:
        receiver.stop()
    deadline, ok = time.monotonic() + timeout, True
    for receiver in receivers:
        # A defective platform close must not hang Quit past its budget. The
        # daemon can only close a sink under the already-disabled injection gate.
        cleanup = threading.Thread(target=receiver._close_local,
                                   args=(max(0, deadline - time.monotonic()),),
                                   name='surface-local-cleanup', daemon=True)
        try:
            cleanup.start()
            cleanup.join(max(0, deadline - time.monotonic()))
        except RuntimeError:
            receiver.cleanup_failed = True
        if cleanup.is_alive():
            receiver.cleanup_failed = True
        if receiver.cleanup_failed:
            receiver._state('error — local media cleanup unconfirmed')
            ok = False
        with _ACTIVE_LOCK:
            receiver._cleanup_pending -= 1
            if receiver._finished and not receiver.cleanup_failed and not receiver._cleanup_pending:
                _ACTIVE.discard(receiver)
    return ok


def frames(response, stop, clock=time.monotonic):
    pending, since = bytearray(), clock()
    while not stop.is_set():
        chunk = response.read1(wire.MAX_LINE)
        if not chunk:
            raise SurfaceError('Surface stream ended; restart explicitly after inspection.')
        if len(chunk) > wire.MAX_LINE:
            raise SurfaceError('Oversized surface stream chunk.')
        pending.extend(chunk)
        while b'\n' in pending:
            line, _, rest = pending.partition(b'\n')
            if len(line) + 1 > wire.MAX_LINE or clock() - since > 2:
                raise SurfaceError('Surface frame size/time limit exceeded.')
            pending, since = bytearray(rest), clock()
            yield bytes(line) + b'\n'
        if len(pending) >= wire.MAX_LINE or clock() - since > 2:
            raise SurfaceError('Incomplete/oversized surface frame.')


def _rate(recent, now, limit):
    while recent and now - recent[0] > 1:
        recent.popleft()
    if len(recent) >= limit:
        raise SurfaceError('Surface rate limit exceeded; stopped without catch-up.')
    recent.append(now)


class Receiver:
    def __init__(self, client, target, profile, *, observe_only=True, sink_factory=create_sink):
        if type(observe_only) is not bool:
            raise ValueError('Select observer or action mode explicitly')
        # A fake client can implement the same interface without a real HTTP opener.
        self.client = client.fork() if isinstance(client, SurfaceClient) else client
        self._target = wire.target(target)
        self._profile = wire.validate_profile(profile)
        self.observe_only, self.sink_factory = observe_only, sink_factory
        self.stop_event = threading.Event()
        self.thread = None
        self.lock, self.inject_lock = threading.Lock(), threading.Lock()
        self.sink = None
        self.cleanup_failed = False
        self._cleanup_pending = 0
        self._finished = False
        self.state, self.count = 'idle', 0
        self._events = queue.Queue(maxsize=MAX_EVENTS)
        self._voice = ('idle', '')

    def status(self):
        with self.lock:
            return self.state, self.count

    def voice_snapshot(self):
        with self.lock:
            return self._voice

    def _state(self, state):
        with self.lock:
            self.state = state

    def drain(self, limit=MAX_EVENTS):
        """Plain-data UI queue. Never call Tk from the receiving thread."""
        result = []
        for _ in range(max(0, min(limit, MAX_EVENTS))):
            try:
                result.append(self._events.get_nowait())
            except queue.Empty:
                break
        return result

    def start(self):
        with self.lock:
            if self.thread is not None or self.stop_event.is_set():
                raise RuntimeError('Create a fresh receiver for an explicit new session')
            # Independent copies: edits after Start cannot change live intent.
            profile = wire.validate_profile(self._profile)
            target = wire.target(self._target)
            self.state = 'starting'
            self.thread = threading.Thread(target=self._run, args=(target, profile),
                                           name='surface-receiver', daemon=True)
        with _ACTIVE_LOCK:
            reason = _mapped_block_reason_locked() if not self.observe_only else ''
            if reason:
                self._state(reason)
                raise SurfaceError(reason)
            _ACTIVE.add(self)
        try:
            self.thread.start()
        except RuntimeError:
            with _ACTIVE_LOCK:
                _ACTIVE.discard(self)
            self._state('error — could not start receiver')
            raise

    def stop(self):
        self.stop_event.set()  # No join, network, or local sink blocking on the Tk thread.
        with self.lock:
            self._voice = ('cleanup-error' if self.cleanup_failed else 'closed' if self._finished else 'stopping', '')
        cancel = getattr(self.client, 'cancel', None)
        if callable(cancel):
            cancel()  # Shutdown owned sockets; never wait for a blocked read/resolver.

    def _close_local(self, timeout=3):
        if not self.inject_lock.acquire(timeout=timeout):
            self.cleanup_failed = True
            self._state('error — local injection did not drain before shutdown')
            with self.lock:
                self._voice = ('cleanup-error', '')
            return False
        try:
            if self.sink is not None:
                try:
                    self.sink.close()
                except Exception:
                    self.cleanup_failed = True
                    self._state('error — local media cleanup failed')
                finally:
                    self.sink = None
            with self.lock:
                self._voice = ('cleanup-error' if self.cleanup_failed else 'closed', '')
            return not self.cleanup_failed
        finally:
            self.inject_lock.release()

    def _run(self, target, profile):
        lease, claim_sent, failure = None, False, None
        try:
            guard, router = wire.Guard(profile['model']), wire.ActionRouter(profile)
            if self.stop_event.is_set():
                return
            images = {}
            if profile['schema'] == 2:
                from client.common.wow_session import prepare, sink_factory
                records, images = prepare(profile, self.observe_only)
                if self.stop_event.is_set():
                    return
                if self.sink_factory is create_sink:
                    self.sink_factory = sink_factory(records)
                    if not self.observe_only:
                        # Stop/quit cleanup must not race late neutral-device creation.
                        with self.inject_lock:
                            if self.stop_event.is_set():
                                return
                            self.sink = self.sink_factory()
                            self.sink.prepare(stop_event=self.stop_event)  # No key events; before hub claim.
            # UI inspection is never authority for a later claim.
            verify_target(self.client.snapshot(), target, profile['model'])
            if self.stop_event.is_set():
                return
            claim_sent = True
            lease = wire.secret(self.client.claim(target, profile['model'], images=images) if images
                                else self.client.claim(target, profile['model']))
            if self.stop_event.is_set():
                return
            with self.client.stream(lease) as response:
                event_times, action_times, frame_times = deque(), deque(), deque()
                deadline = time.monotonic() + 55 * 60
                for raw in frames(response, self.stop_event):
                    if self.stop_event.is_set():
                        break
                    now = time.monotonic()
                    if now >= deadline:
                        raise SurfaceError('Surface session expired; restart explicitly.')
                    _rate(frame_times, now, 240)
                    event = guard.accept(raw)
                    voice = getattr(self.sink, 'voice_snapshot', None)
                    if voice:
                        with self.lock:
                            if not self.stop_event.is_set():
                                self._voice = voice()
                    self._state('observing' if self.observe_only else 'mapped actions')
                    if event is None:
                        continue
                    _rate(event_times, now, EVENT_RATE)
                    try:
                        self._events.put_nowait(dict(event))
                    except queue.Full:
                        raise SurfaceError('Event viewer overflow; stopped without dropping events.') from None
                    action = router.accept(event)
                    with self.lock:
                        self.count += 1
                    if action is None or self.observe_only:
                        continue
                    _rate(action_times, now, ACTION_RATE)
                    with self.inject_lock:
                        if self.stop_event.is_set():
                            break
                        if self.sink is None:
                            self.sink = self.sink_factory()
                        if self.stop_event.is_set():
                            break
                        self.sink.tap(action)  # Local allowlist only; no remote action/profile fields.
        except SurfaceError as exc:
            if not self.stop_event.is_set():
                failure = str(exc)
        except ValueError as exc:
            if not self.stop_event.is_set():
                failure = ('WoW setup/action refused: ' + str(exc)[:220] if profile['schema'] == 2 else
                           'Invalid stream or local media failure; inspect before an explicit restart.')
        except Exception:
            if not self.stop_event.is_set():
                failure = 'Invalid stream or local input failure; inspect before an explicit restart.'
        finally:
            self.stop_event.set()  # Shut the injection gate before local or remote cleanup.
            self._close_local()
            release_unknown = False
            if lease is not None:
                try:
                    result = self.client.release(lease)
                    release_unknown = result != {'released': True}
                except Exception:
                    release_unknown = True
            elif claim_sent:
                failure = 'Claim outcome unknown; no automatic reclaim. Inspect hub state.'
            if self.cleanup_failed:
                self._state('error — local media cleanup unconfirmed')
            elif release_unknown:
                self._state('stopped locally — hub release unconfirmed; inspect before restart'
                            + ('; ' + failure if failure else ''))
            elif failure:
                self._state('error — ' + failure)
            else:
                self._state('stopped')
            with _ACTIVE_LOCK:
                self._finished = True
                if not self.cleanup_failed and not self._cleanup_pending:
                    _ACTIVE.discard(self)
