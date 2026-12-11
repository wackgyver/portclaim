"""Inert Linux OpenDeck media actions; only explicit keypad downs can mutate.

The receiver owns configuration, credentials and stream truth. This plugin only
uses its same-UID media IPC. No replay, receiver launch, saved target, or optimistic
live/off indication. An LCD can freeze if this process, OpenDeck, or its device
provider dies: it is NOT a physical privacy indicator.
"""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass, field
import json
import threading
import time
import uuid

from client.linux import media_ipc

PLUGIN = 'org.portclaim.controls.sdPlugin'
ACTIONS = {'org.portclaim.controls.microphone': 'microphone',
           'org.portclaim.controls.camera': 'camera'}
MODES = ('toggle', 'start', 'stop')
STATES = ('unavailable', 'off', 'live', 'starting', 'stopping', 'error', 'in_use')
MAX_CONTEXTS = 64
MAX_MESSAGE = 16384
POLL_INTERVAL = .2
READ_TIMEOUT = .2
GESTURE_LIFETIME = .5


def snapshot(value):
    """Strict, small trust boundary; unknown states never become off/live."""
    if (not isinstance(value, dict) or type(value.get('schema')) is not int
            or value['schema'] != 1 or type(value.get('revision')) is not int
            or not 0 <= value['revision'] < 2**63):
        raise ValueError('Invalid media snapshot')
    instance = value.get('instance')
    if not isinstance(instance, str) or len(instance) not in (32, 36):
        raise ValueError('Invalid receiver instance')
    uuid.UUID(instance)
    devices = value.get('devices')
    if not isinstance(devices, dict) or set(devices) != set(ACTIONS.values()):
        raise ValueError('Invalid media devices')
    for item in devices.values():
        if not isinstance(item, dict) or item.get('state') not in STATES:
            raise ValueError('Invalid media state')
    if 'accepted' in value and type(value['accepted']) is not bool:
        raise ValueError('Invalid command acknowledgement')
    return value


def mode(settings):
    if not isinstance(settings, dict):
        return None
    value = settings.get('mode', 'toggle')
    return value if value in MODES else None


def keypad(payload):
    return (isinstance(payload, dict) and payload.get('controller') == 'Keypad'
            and payload.get('isInMultiAction') is False)


@dataclass
class Context:
    action: str
    mode: str | None
    device: str = ''
    held: bool = False
    state: str = 'unavailable'
    painted: str | None = None
    valid: threading.Event = field(default_factory=threading.Event)

    def __post_init__(self):
        self.valid.set()


class ControlsPlugin:
    def __init__(self, websocket, request=media_ipc.request, clock=time.monotonic):
        self.ws, self.request, self.clock = websocket, request, clock
        self.contexts: dict[str, Context] = {}
        self.command_busy = False
        self.ipc_lock = asyncio.Lock()
        # Cancellation cannot stop to_thread work. This second lock keeps even
        # an abandoned synchronous call serialized until its timeout returns.
        self.worker_lock = threading.Lock()
        self.command_task = None
        self.changed = asyncio.Event()
        self.refresh = asyncio.Event()
        self.closed = False

    async def send(self, value):
        await asyncio.wait_for(self.ws.send(json.dumps(value)), .5)

    def invalidate(self, name):
        old = self.contexts.pop(name, None)
        if old:
            old.valid.clear()  # Also checked inside the eventual to_thread worker.
        return old

    def feedback(self, value=None):
        for ctx in self.contexts.values():
            ctx.state = ('error' if ctx.mode is None else 'unavailable' if value is None
                         else value['devices'][ACTIONS[ctx.action]]['state'])
        self.changed.set()

    def handle(self, value):
        """Never await IPC here: lifecycle invalidation must overtake slow reads."""
        if self.closed or not isinstance(value, dict):
            return
        event, name = value.get('event'), value.get('context')
        if event in ('deviceDidConnect', 'deviceDidDisconnect'):
            device = value.get('device')
            if isinstance(device, str):
                for key, ctx in tuple(self.contexts.items()):
                    if ctx.device == device:
                        self.invalidate(key)
            # Reconnect must receive fresh willAppear/settings, never resurrect
            # an old down or a cached green image.
            self.refresh.set()
            return
        if not isinstance(name, str) or not 1 <= len(name) <= 512:
            return
        if event == 'willDisappear':
            self.invalidate(name)
            return
        # OpenDeck follows willAppear with titleParametersDidChange, whose
        # payload is not a keypad payload. Rendering/inspector notifications
        # must not remove a valid mapping or alter its mode/held-key latch.
        if event not in ('willAppear', 'didReceiveSettings', 'keyDown', 'keyUp'):
            return
        action, payload = value.get('action'), value.get('payload')
        if not isinstance(action, str) or action not in ACTIONS:
            if event in ('willAppear', 'didReceiveSettings'):
                self.invalidate(name)
            return
        if not keypad(payload):
            # Reject even a hand-edited multi-action. Invalidate any stale mapping.
            self.invalidate(name)
            return
        if event in ('willAppear', 'didReceiveSettings'):
            old = self.invalidate(name)
            if event == 'didReceiveSettings' and old is None:
                return  # Settings do not create invisible contexts.
            if len(self.contexts) >= MAX_CONTEXTS:
                return
            device = value.get('device', name.split('.', 1)[0])
            if not isinstance(device, str) or not 1 <= len(device) <= 512:
                return
            ctx = Context(action, mode(payload.get('settings', {})), device=device,
                          held=old.held if old else False)
            if ctx.mode is None:
                ctx.state = 'error'
            self.contexts[name] = ctx
            self.changed.set()
            self.refresh.set()
            return
        ctx = self.contexts.get(name)
        if ctx is None or ctx.action != action:
            return
        if event == 'keyUp':
            ctx.held = False  # Synthetic disconnect releases are just releases.
        elif event == 'keyDown':
            if ctx.held:
                return
            ctx.held = True  # Busy/rejected gestures are consumed, never queued.
            if (ctx.mode is None or mode(payload.get('settings', {})) != ctx.mode
                    or self.command_busy):
                return
            self.command_busy = True  # One admitted gesture, including any poll wait.
            deadline = self.clock() + GESTURE_LIFETIME
            self.command_task = asyncio.create_task(self.command(name, ctx, deadline))

    def current(self, name, ctx, deadline):
        return (not self.closed and ctx.valid.is_set() and self.contexts.get(name) is ctx
                and self.clock() <= deadline)

    def read_status(self, name=None, ctx=None, deadline=None):
        with self.worker_lock:
            if self.closed or (deadline is not None and not self.current(name, ctx, deadline)):
                return None
            return self.request({'op': 'status'}, timeout=READ_TIMEOUT)

    def dispatch(self, name, ctx, deadline, message):
        # to_thread may wait for an executor thread. Recheck *there*, not only
        # before scheduling, and after acquiring the synchronous work lock.
        # Once request() is entered a sent command cannot be recalled.
        with self.worker_lock:
            if self.current(name, ctx, deadline):
                return self.request(message, timeout=1.0)
        return None

    async def command(self, name, ctx, deadline):
        acquired = False
        try:
            if not self.current(name, ctx, deadline):
                return
            # Only this one admitted gesture can wait for an existing poll.
            # Never refresh the keyDown deadline or queue a second command.
            remaining = deadline - self.clock()
            if remaining <= 0:
                return
            await asyncio.wait_for(self.ipc_lock.acquire(), remaining)
            acquired = True
            if not self.current(name, ctx, deadline):
                return
            value = await asyncio.to_thread(self.read_status, name, ctx, deadline)
            if value is None or not self.current(name, ctx, deadline):
                return
            fresh = snapshot(value)
            message = {'op': 'set', 'device': ACTIONS[ctx.action], 'mode': ctx.mode,
                       'request_id': uuid.uuid4().hex, 'expected_revision': fresh['revision'],
                       'instance': fresh['instance']}
            # While the mutation is unconfirmed, never retain a cached live/off.
            self.feedback()
            result = await asyncio.to_thread(self.dispatch, name, ctx, deadline, message)
            if result is not None and not self.closed:
                self.feedback(snapshot(result))  # accepted is not itself live/off.
        except Exception:
            self.feedback()  # Unknown delivery: read-only polling resyncs, no retry.
        finally:
            if acquired:
                self.ipc_lock.release()
            self.command_busy = False
            self.refresh.set()

    async def poll_once(self):
        if self.closed or self.command_busy or self.ipc_lock.locked() or not self.contexts:
            return
        async with self.ipc_lock:
            # Apply poll feedback before releasing the lock: an older poll can
            # never overwrite a newer command response. Polls never queue.
            observed = tuple(self.contexts.items())
            try:
                result = snapshot(await asyncio.to_thread(self.read_status))
                for name, ctx in observed:
                    if self.contexts.get(name) is ctx:
                        ctx.state = 'error' if ctx.mode is None else result['devices'][ACTIONS[ctx.action]]['state']
                self.changed.set()
            except Exception:
                self.feedback()

    async def poll(self):
        while not self.closed:
            self.refresh.clear()
            started = self.clock()
            await self.poll_once()
            delay = max(.01, POLL_INTERVAL - (self.clock() - started))
            try:
                await asyncio.wait_for(self.refresh.wait(), delay)
            except TimeoutError:
                pass

    async def paint_once(self):
        for name, ctx in tuple(self.contexts.items()):
            state = ctx.state
            if state == ctx.painted:
                continue
            index = STATES.index(state)
            # Restore the selected manifest image/title to defeat stale profile
            # customisations. OpenDeck convert_icon expects a stem, NOT '.svg'.
            messages = (
                {'event': 'setImage', 'context': name,
                 'payload': {'image': f'icons/{ACTIONS[ctx.action]}-{state}', 'state': index}},
                {'event': 'setTitle', 'context': name, 'payload': {'title': '', 'state': index}},
                {'event': 'setState', 'context': name, 'payload': {'state': index}},
            )
            for message in messages:
                if self.closed or self.contexts.get(name) is not ctx or ctx.state != state:
                    break
                await self.send(message)
            else:
                if self.contexts.get(name) is ctx and ctx.state == state:
                    ctx.painted = state

    async def paint(self):
        while not self.closed:
            await self.changed.wait()
            self.changed.clear()
            await self.paint_once()

    async def receive(self):
        async for raw in self.ws:
            if not isinstance(raw, str) or len(raw) > MAX_MESSAGE:
                raise ValueError('Invalid OpenDeck message')
            try:
                value = json.loads(raw)
            except (ValueError, RecursionError):
                continue
            self.handle(value)

    async def close(self):
        self.closed = True
        for name in tuple(self.contexts):
            self.invalidate(name)
        if self.command_task is not None:
            # Invalidate unsent work before cancellation; an already entered IPC
            # call has a one-second deadline and is never replayed on restart.
            self.command_task.cancel()
            await asyncio.gather(self.command_task, return_exceptions=True)

    async def run(self):
        tasks = [asyncio.create_task(fn()) for fn in (self.receive, self.poll, self.paint)]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            await self.close()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def plugin(args):
    from websockets.asyncio.client import connect
    # One loopback registration, no automatic reconnect or activation.
    async with connect(f'ws://127.0.0.1:{args.port}', proxy=None, open_timeout=3,
                       close_timeout=1, max_size=MAX_MESSAGE, max_queue=16,
                       compression=None, ping_interval=10, ping_timeout=3) as ws:
        await asyncio.wait_for(ws.send(json.dumps({'event': 'registerPlugin', 'uuid': PLUGIN})), .5)
        await ControlsPlugin(ws).run()


def main():
    parser = argparse.ArgumentParser(description='PortClaim Controls (launch from OpenDeck)')
    parser.add_argument('-port', type=int, required=True)
    parser.add_argument('-pluginUUID', required=True)
    parser.add_argument('-registerEvent', required=True)
    parser.add_argument('-info', required=True)  # OpenDeck metadata; never read as configuration.
    args = parser.parse_args()
    if (not 1024 <= args.port <= 65535 or args.pluginUUID != PLUGIN
            or args.registerEvent != 'registerPlugin'):
        parser.error('Invalid OpenDeck launch contract')
    try:
        asyncio.run(plugin(args))
    except (Exception, KeyboardInterrupt):
        print('PortClaim Controls stopped; LCD feedback may be stale. No automatic activation or retry.')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
