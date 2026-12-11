"""Receiver-side media actions: observed state, one expiring gesture, no retry.

The listener receives no URL, token, route, camera mode or shell command. Those
remain receiver-owned. Importing/constructing this module opens nothing.
"""
from __future__ import annotations
from collections import OrderedDict
import threading
import time
import uuid

from client.common.media_control import MediaClient
from client.linux.audio_gate import INJECTION

DEVICES = {'microphone', 'camera'}
MODES = {'toggle', 'start', 'stop'}


class Controls:
    def __init__(self, *, camera_factory, token, on_camera=lambda camera: None,
                 gate=INJECTION, client_factory=MediaClient, clock=time.monotonic):
        self.camera_factory, self.on_camera = camera_factory, on_camera
        self.token, self.gate, self.client_factory, self.clock = token, gate, client_factory, clock
        self.lock = threading.RLock()
        self.instance = uuid.uuid4().hex
        self.revision = 0
        self.config = None
        self.generation = 0
        self.camera_epoch = 0
        self.mic_epoch = 0
        self.legacy = None
        self.camera = None
        self.mic = None
        self.mic_at = 0.0
        self.camera_route = None
        self.camera_at = 0.0
        self.last_client = -100.0
        self.pending = None
        self.inflight = False
        self.errors = set()
        self.states = {name: 'unavailable' for name in DEVICES}
        self.seen = OrderedDict()
        self.wake = threading.Event()
        self.closed = threading.Event()
        self.thread = None

    def configure(self, hub, dest, client_id, width=1280, height=720):
        """Called on Tk's thread, never read Tk variables on a worker."""
        value = (hub, dest, client_id, width, height)
        with self.lock:
            if value != self.config:
                self.config = value
                self.generation += 1
                self.mic = None
                self.mic_at = self.camera_at = 0.0
                self.revision += 1
                self.wake.set()

    def start(self):
        if self.thread is not None:
            raise RuntimeError('Media controller already started')
        self.thread = threading.Thread(target=self._run, name='media-state', daemon=True)
        self.thread.start()

    def _owned(self, route, config):
        return bool(route and route.get('client_id') == config[2] and
                    route.get('dest_host') == config[1] and route.get('dest_port') == 27183)

    def _camera_state(self, now):
        if self.camera is not None:
            snap = self.camera.snapshot()
            if snap['busy']:
                if snap['state'] == 'stopping':
                    return 'stopping'
                if snap['state'] == 'streaming':
                    return 'live' if snap['last_frame'] and now - snap['last_frame'] < .75 else 'unavailable'
                return 'starting'
            if snap['state'] == 'error':
                return 'error'
        if not self.camera_at or now - self.camera_at > 1.5:
            return 'unavailable'
        return 'in_use' if self.camera_route else 'off'

    def _states(self):
        now = self.clock()
        local = self.gate.snapshot()
        mic = 'unavailable'
        if self.mic is not None and now - self.mic_at < 1.5 and self.config:
            route, capture = self.mic['route'], self.mic['capture']
            if route and not self._owned(route, self.config):
                mic = 'in_use'
            elif capture['state'] == 'error' or local['error']:
                mic = 'error'
            elif route is None and capture['state'] == 'off':
                # "Off" includes local abort acknowledgement, not just absent route.
                mic = ('unavailable' if not local['owned'] else
                       'off' if local['quiescent'] else 'stopping')
            elif capture['state'] == 'stopping':
                mic = 'stopping'
            elif not local['owned']:
                mic = 'unavailable'
            elif local['blocked']:
                mic = 'error'  # Hub may still be forwarding; never call that stream off.
            elif (capture['state'] == 'live' and capture['last_frame_age'] is not None
                  and capture['last_frame_age'] + now - self.mic_at < .75 and local['live']):
                mic = 'live'
            else:
                mic = 'starting' if capture['state'] == 'starting' else 'unavailable'
        result = {'microphone': mic, 'camera': self._camera_state(now)}
        for name in self.errors:
            result[name] = 'error'
        if self.pending:
            name, mode = self.pending['device'], self.pending['mode']
            result[name] = 'starting' if mode == 'start' else 'stopping'
        if self.legacy and not (self.pending and self.pending['device'] == 'microphone' and self.pending['mode'] == 'stop'):
            result['microphone'] = 'starting' if self.legacy == 'start' else 'stopping'
        if result != self.states:
            self.states = result
            self.revision += 1
        return result

    def snapshot(self):
        with self.lock:
            return {'schema': 1, 'instance': self.instance, 'revision': self.revision_after_states(),
                    'devices': {name: {'state': state} for name, state in self.states.items()}}

    def revision_after_states(self):
        self._states()
        return self.revision

    def handle(self, message):
        with self.lock:
            self.last_client = self.clock()
            self.wake.set()
            if message == {'op': 'status'}:
                return self.snapshot()
            required = {'op', 'device', 'mode', 'request_id', 'expected_revision', 'instance'}
            if (set(message) != required or message.get('op') != 'set' or
                    message.get('device') not in DEVICES or message.get('mode') not in MODES or
                    type(message.get('expected_revision')) is not int or
                    not isinstance(message.get('request_id'), str) or len(message['request_id']) != 32 or
                    any(c not in '0123456789abcdef' for c in message['request_id'])):
                raise ValueError('Invalid media action')
            current = self.snapshot()
            key = message['request_id']
            if key in self.seen:
                return {**current, 'accepted': False}  # Never execute a duplicate mutation.
            self.seen[key] = None
            if len(self.seen) > 256:
                self.seen.popitem(last=False)
            if (self.closed.is_set() or self.config is None or
                    message['instance'] != self.instance or message['expected_revision'] != self.revision):
                return {**current, 'accepted': False}
            device, mode = message['device'], message['mode']
            state = self.states[device]
            if mode == 'toggle':
                if state not in {'live', 'off', 'starting'}:
                    return {**current, 'accepted': False}
                mode = 'start' if state == 'off' else 'stop'
            if device == 'camera' and mode == 'stop':
                if state == 'in_use':
                    return {**current, 'accepted': False}
                self.camera_epoch += 1
                if self.pending and self.pending['device'] == 'camera':
                    self.pending = None  # Cancel an unsent Start, never queue it behind Stop.
                if self.camera is not None:
                    self.camera.stop()  # Owned local event: no HTTP, queue or expiry.
                self.errors.discard('camera')
                self.revision += 1
                return {**self.snapshot(), 'accepted': True}
            if device == 'microphone' and mode == 'stop':
                if state == 'in_use':
                    return {**current, 'accepted': False}
                if self.pending and self.pending['device'] == device and self.pending['mode'] == 'stop':
                    return {**current, 'accepted': True}
                self.mic_epoch += 1
                gate_generation = self.gate.cut()  # Preempt even a pending/in-flight Start.
                self.pending = {'device': device, 'mode': 'stop', 'config': self.config,
                                'generation': self.generation, 'mic_epoch': self.mic_epoch,
                                'gate_generation': gate_generation, 'deadline': self.clock()}
                self.errors.discard(device)
                self.revision += 1
                self.wake.set()
                return {**self.snapshot(), 'accepted': True}
            if self.pending or self.inflight:
                return {**current, 'accepted': False}
            if mode == 'start' and state == 'live':
                return {**current, 'accepted': True}
            if mode == 'start' and state != 'off':
                # Existing GUI Start remains explicit and the camera lease is
                # owner-checked by the hub, even before the first status poll.
                retry_safe = (device == 'camera' and state == 'error' and self.camera is not None
                              and self.camera.snapshot().get('retry_safe') is True
                              and not self.camera.snapshot()['busy'])
                if not (retry_safe or device == 'camera' and state == 'unavailable' and self.camera is None):
                    return {**current, 'accepted': False}
            if state == 'in_use':
                return {**current, 'accepted': False}
            if mode == 'stop' and state == 'off':
                return {**current, 'accepted': True}
            self.pending = {'device': device, 'mode': mode, 'config': self.config,
                            'generation': self.generation, 'camera_epoch': self.camera_epoch,
                            'deadline': self.clock() + .75}
            self.errors.discard(device)
            if device == 'microphone':
                self.mic_epoch += 1
                self.pending['mic_epoch'] = self.mic_epoch
                # Start is gated too: unsolicited early PCM or a lost ACK cannot
                # enable playback. Stop cuts immediately before any network work.
                self.pending['gate_generation'] = self.gate.cut()
            self.revision += 1
            self.wake.set()
            return {**self.snapshot(), 'accepted': True}

    def action(self, device, mode):
        """GUI uses the same authoritative controller as OpenDeck."""
        state = self.handle({'op': 'status'})
        return self.handle({'op': 'set', 'device': device, 'mode': mode,
                            'request_id': uuid.uuid4().hex, 'instance': state['instance'],
                            'expected_revision': state['revision']})

    def _apply(self, command):
        device, mode, config = command['device'], command['mode'], command['config']
        if (self.closed.is_set() or mode == 'start' and self.clock() > command['deadline'] or
                command['generation'] != self.generation or config != self.config):
            raise RuntimeError('Gesture expired or configuration changed')
        hub, dest, client_id, width, height = config
        if device == 'camera':
            with self.lock:
                if (self.closed.is_set() or command['camera_epoch'] != self.camera_epoch or
                        command['generation'] != self.generation):
                    raise RuntimeError('Camera activation cancelled')
                if self.camera is None:
                    self.camera = self.camera_factory()
                    self.on_camera(self.camera)
                from proto.mjpeg import Mode
                self.camera.start(hub, self.token(), client_id, Mode(width, height, 30))
            return
        # Cut local output before a remote stop. Virtual sink/source stays present.
        if mode == 'stop' and not self.gate.snapshot()['blocked']:
            self.gate.cut()
        local = self.gate.snapshot()
        if mode == 'start' and (not local['owned'] or local['error'] or not local['quiescent']):
            raise RuntimeError('Local microphone injector unavailable')
        client = self.client_factory(hub, self.token())
        # Stop may follow a cancelled/lost Start, including a legacy GUI request.
        # Observe its current route, then perform one owner/CAS-checked stop.
        fresh = client.microphone() if mode == 'stop' else None
        with self.lock:
            if command['mic_epoch'] != self.mic_epoch:
                raise RuntimeError('Microphone action superseded')
            snap = fresh if mode == 'stop' else self.mic
            if snap is None or mode == 'start' and self.clock() - self.mic_at > 1.5:
                raise RuntimeError('Microphone state unavailable')
            if snap['route'] and not self._owned(snap['route'], config):
                raise RuntimeError('Microphone belongs to another receiver')
        # No preliminary write, registration, retry, or unconditional release.
        updated = client.set_microphone(mode, snap['revision'], client_id, f'{dest}:27183')
        with self.lock:
            if (self.closed.is_set() or command['generation'] != self.generation or config != self.config or
                    command['mic_epoch'] != self.mic_epoch):
                raise RuntimeError('Media completion belongs to an obsolete configuration')
            self.mic, self.mic_at = updated, self.clock()
            if mode == 'start':
                if not self._owned(updated['route'], config) or updated['capture']['state'] not in {'starting', 'live'}:
                    raise RuntimeError('Microphone start not confirmed')
                self.gate.resume(command['gate_generation'])

    def legacy_microphone(self, mode, operation, hub, dest):
        """Coordinate an explicit legacy GUI claim/release, including older hubs.

        Never called from observation. Preserve the legacy control operation and
        its existing ownership semantics; only synchronize this receiver's gate.
        """
        if mode not in {'start', 'stop'}:
            raise ValueError('Invalid microphone operation')
        with self.lock:
            config = self.config
            if (self.closed.is_set() or self.pending or self.inflight or not config or
                    (hub, dest) != config[:2]):
                raise RuntimeError('Media controls busy or configuration changed')
            generation = self.generation
            self.mic_epoch += 1
            mic_epoch = self.mic_epoch
            self.inflight, self.legacy = True, mode
            gate_generation = self.gate.cut()
            self.errors.discard('microphone')
        try:
            if mode == 'start' and not self.gate.wait_quiescent():
                raise RuntimeError('Microphone player shutdown unconfirmed')
            with self.lock:
                if self.closed.is_set() or generation != self.generation or mic_epoch != self.mic_epoch:
                    raise RuntimeError('Microphone action cancelled')
            result = operation()  # One existing explicit write path; never replay.
            with self.lock:
                if self.closed.is_set() or generation != self.generation or mic_epoch != self.mic_epoch:
                    raise RuntimeError('Microphone completion is stale')
                if mode == 'start':
                    self.gate.resume(gate_generation)
            return result
        except (Exception, SystemExit):
            with self.lock:
                self.errors.add('microphone')
            raise
        finally:
            with self.lock:
                self.inflight, self.legacy = False, None
                self.mic, self.mic_at = None, 0.0
                self.mic_epoch += 1
                if self.pending and self.pending['device'] == 'microphone' and self.pending['mode'] == 'stop':
                    self.pending['mic_epoch'] = self.mic_epoch
                self.revision += 1
                self.wake.set()

    def poll(self):
        with self.lock:
            config, generation, mic_epoch = self.config, self.generation, self.mic_epoch
        if not config or not config[0]:
            return
        mic = route = None
        mic_ok = camera_ok = False
        mic_at = camera_at = 0.0
        try:
            client = self.client_factory(config[0], self.token())
            mic = client.microphone()
            mic_at = self.clock()
            mic_ok = True
        except (Exception, SystemExit):
            pass
        try:
            client = self.client_factory(config[0], self.token())
            route = client.camera_route()
            camera_at = self.clock()
            camera_ok = True
        except (Exception, SystemExit):
            pass
        with self.lock:
            if config != self.config or generation != self.generation:
                return
            if mic_epoch == self.mic_epoch and not self.legacy:
                self.mic, self.mic_at = mic, mic_at if mic_ok else 0.0
            self.camera_route, self.camera_at = route, camera_at if camera_ok else 0.0
            self._states()  # Observation alone never cuts, starts or resumes audio.

    def step(self):
        with self.lock:
            if self.inflight:
                return  # A legacy GUI operation owns the lane; priority Stop waits, local gate already cut.
            command = self.pending
            if command:
                self.inflight = True
        if command:
            try:
                self._apply(command)
                with self.lock:
                    self.errors.discard(command['device'])
            except (Exception, SystemExit):
                with self.lock:
                    self.errors.add(command['device'])
            finally:
                with self.lock:
                    if self.pending is command:
                        self.pending = None
                    self.inflight = False
                    self.revision += 1
        self.poll()

    def _run(self):
        while not self.closed.is_set():
            self.wake.wait(.2)
            self.wake.clear()
            with self.lock:
                active = self.pending or self.clock() - self.last_client < 2
            if active:
                self.step()
                # Polling cadence, not one poll for every connected button/context.
                self.closed.wait(.2)

    def close(self):
        self.closed.set()
        self.wake.set()
        with self.lock:
            self.generation += 1
            self.camera_epoch += 1
            self.pending = None
        if self.thread is not None:
            self.thread.join(5)
            if self.thread.is_alive():
                raise RuntimeError('Media controller shutdown unconfirmed')
