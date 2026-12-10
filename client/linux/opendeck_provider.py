"""Linux OpenDeck provider: explicit local activation, CS/1 in, volatile LCD output out.

Launch ONLY through the installed OpenDeck plugin. Starting the plugin is inert:
PortClaim's Connect button must supply a fresh exact target over a same-UID socket.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import OrderedDict, deque
import json
import threading
import time

from client.common.control_surface import SurfaceClient, verify_target
from client.common.control_surface_receiver import frames, _rate
from client.common import opendeck as bridge
from proto import control_surface as wire


class PendingOutput:
    """At most six latest LCD images, brightness, and a clear barrier; never input events."""
    def __init__(self):
        self.values = OrderedDict()
        self.changed = asyncio.Event()

    def put(self, command):
        command = wire.validate_output(command)
        if command['op'] == 'clear':
            for key in tuple(self.values):
                if key != 'brightness':
                    del self.values[key]
        key = (next(iter(command['images'])) if command['op'] == 'images' else command['op'])
        self.values.pop(key, None)
        self.values[key] = command
        self.changed.set()

    async def get(self):
        while not self.values:
            self.changed.clear()
            await self.changed.wait()
        return self.values.popitem(last=False)[1]


class Session:
    def __init__(self, request, send, client_factory=SurfaceClient):
        if not isinstance(request, dict) or set(request) != {'hub', 'token', 'target'}:
            raise ValueError('Invalid activation request')
        self.target = wire.target(request['target'])
        self.client = client_factory(request['hub'], request['token'])
        self.output_client = self.client.fork()
        self.identifier = bridge.device_id(request['hub'], self.target)
        self.send = send
        self.pending = PendingOutput()
        self.ready, self.ack = asyncio.Event(), asyncio.Event()
        self.stopped = threading.Event()
        self.stop_requested = asyncio.Event()
        self.quiescing = False
        self.output_inflight = None
        self.held = set()
        self.lease = None
        self.claim_sent = self.registered = False
        self.state, self.count = 'connecting', 0
        self.activation_ms = None

    def stop(self):
        # Stop new actions immediately, but let a sent bounded display operation
        # finish before closing the stream. Otherwise ordinary Disconnect can
        # cancel the lease mid-write and permanently latch hub uncertainty.
        self.quiescing = True
        self.stop_requested.set()

    def cancel_transports(self):
        self.stopped.set()
        try:
            self.client.cancel()
        finally:
            self.output_client.cancel()

    async def register(self):
        self.registered = True  # Deregister even if delivery becomes uncertain.
        await self.send(bridge.registration(self.identifier))
        await asyncio.wait_for(self.ack.wait(), 3)
        if not self.stopped.is_set() and not self.quiescing:
            await self.send({'event': 'rerenderImages', 'payload': self.identifier})
            self.activation_ms = int(time.monotonic() * 1000)
            self.state = 'active'

    async def capture(self):
        snapshot = await asyncio.to_thread(self.client.snapshot)
        verify_target(snapshot, self.target, bridge.MODEL)
        if snapshot.get('output', {}).get(bridge.MODEL) != ['images', 'brightness', 'clear']:
            raise ValueError('Hub lacks the two-way OpenDeck output capability')
        if self.stopped.is_set():
            return
        self.claim_sent = True
        self.lease = await asyncio.to_thread(self.client.claim, self.target, bridge.MODEL)
        if self.stopped.is_set():
            return
        response = await asyncio.to_thread(self.client.stream, self.lease)
        registration = None
        try:
            if self.stopped.is_set():
                return
            self.ready.set()
            registration = asyncio.create_task(self.register())
            # Drain/calibrate immediately, concurrently with OpenDeck registration.
            # Pre-activation input is suppressed, never buffered for later actions.
            guard = wire.Guard(bridge.MODEL)
            iterator = frames(response, self.stopped)
            end = object()
            suppressed = set()
            event_times, frame_times = deque(), deque()
            while not self.stopped.is_set():
                raw = await asyncio.to_thread(next, iterator, end)
                if raw is end or self.stopped.is_set():
                    return
                _rate(frame_times, time.monotonic(), 240)
                event = guard.accept(raw)
                if registration.done():
                    registration.result()
                if event is None or self.quiescing:
                    continue  # Drain liveness, but never forward actions after Disconnect.
                _rate(event_times, time.monotonic(), 120)
                if self.state != 'active' or guard.last_sent + guard.offset < self.activation_ms:
                    if event['kind'] == 'button':
                        if event['state']:
                            suppressed.add(event['control'])
                        else:
                            suppressed.discard(event['control'])
                    continue
                self.count += 1
                if event['kind'] == 'button':
                    control, pressed = event['control'], bool(event['state'])
                    if control in suppressed:
                        if not pressed:
                            suppressed.discard(control)
                        continue
                    if pressed == (control in self.held):
                        continue
                    if pressed:
                        self.held.add(control)
                    else:
                        self.held.discard(control)
                await self.send(bridge.input_message(self.identifier, event))
        finally:
            if registration is not None:
                registration.cancel()
                await asyncio.gather(registration, return_exceptions=True)
            response.close()

    async def output(self):
        await self.ready.wait()
        while not self.stopped.is_set() and not self.quiescing:
            command = await self.pending.get()
            if self.stopped.is_set() or self.quiescing:
                return
            self.output_inflight = asyncio.create_task(asyncio.to_thread(
                self.output_client.output, self.lease, command))
            try:
                result = await asyncio.shield(self.output_inflight)
            finally:
                if self.output_inflight.done():
                    self.output_inflight = None
            if result != {'applied': True}:
                raise ValueError('Device output unconfirmed')

    async def status(self, writer):
        while True:
            writer.write(json.dumps({'state': self.state, 'count': self.count}).encode() + b'\n')
            await asyncio.wait_for(writer.drain(), 1)
            await asyncio.sleep(.25)

    async def cleanup_confirmed(self):
        """Bounded read-only drain observation; never a re-claim or output retry."""
        probe = self.client.fork()
        deadline = time.monotonic() + 2
        try:
            for _ in range(21):  # Cover the full two-second window even with fast snapshots.
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                final = await asyncio.wait_for(asyncio.to_thread(probe.snapshot), remaining)
                if final.get('available') is not True:
                    return False
                if final.get('busy') is False:
                    return True
                await asyncio.sleep(min(.1, max(0, deadline - time.monotonic())))
            return False
        finally:
            probe.cancel()

    async def run(self, reader, writer):
        capture = asyncio.create_task(self.capture())
        output = asyncio.create_task(self.output())
        watch = asyncio.create_task(reader.read(1))  # EOF/extra data both end this activation.
        status = asyncio.create_task(self.status(writer))
        requested = asyncio.create_task(self.stop_requested.wait())
        tasks = (capture, output, watch, status, requested)
        failure = uncertain = cancelled = False
        inflight = None
        try:
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                intentional_stop = watch in done or requested in done
                failure = not intentional_stop or self.state == 'error'
                for task in done:
                    task.result()
            except asyncio.CancelledError:
                cancelled = uncertain = True
            except Exception:
                failure = True
            self.stop()  # No new input actions or queued output after this point.
            inflight = self.output_inflight
            try:
                if inflight is not None and not cancelled:
                    # SurfaceClient has a six-second total request deadline.
                    # Input keeps draining heartbeats until this bounded drain ends.
                    await asyncio.wait_for(asyncio.shield(inflight), 7)
            except asyncio.CancelledError:
                cancelled = uncertain = True  # Never call an interrupted drain clean.
            except Exception:
                failure = True
            finally:
                self.cancel_transports()  # Mandatory even if the drain itself is cancelled.
                watch.cancel()
                requested.cancel()
            # Let a bounded claim finish, so a returned lease cannot be lost.
            try:
                await asyncio.wait_for(asyncio.shield(capture), 7)
            except asyncio.CancelledError:
                cancelled = uncertain = True
            except Exception:
                failure = failure or not watch.done()
            output.cancel()
            await asyncio.gather(output, watch, requested, return_exceptions=True)
            if self.registered:
                try:
                    # Release forwarded holds, then remove the virtual device; no new presses.
                    for control in sorted(self.held):
                        await self.send(bridge.input_message(self.identifier,
                            {'kind': 'button', 'control': control, 'state': 0}))
                    await self.send({'event': 'deregisterDevice', 'payload': self.identifier})
                except asyncio.CancelledError:
                    cancelled = uncertain = True
                except Exception:
                    failure = True
            if self.lease is not None:
                try:
                    await asyncio.to_thread(self.client.release, self.lease)
                    # release() acknowledges cancellation, NOT completed native cleanup.
                    clean = await self.cleanup_confirmed()
                    uncertain = uncertain or not clean
                except asyncio.CancelledError:
                    cancelled = uncertain = True
                except Exception:
                    uncertain = True
            elif self.claim_sent:
                uncertain = True
            status.cancel()
            await asyncio.gather(status, return_exceptions=True)
            self.state = 'uncertain' if uncertain else 'error' if failure else 'stopped'
            try:
                writer.write(json.dumps({'state': self.state, 'count': self.count}).encode() + b'\n')
                await asyncio.wait_for(writer.drain(), 1)
            except Exception:
                pass
        except asyncio.CancelledError:
            self.state = 'uncertain'
            raise
        finally:
            # Repeated/late cancellation cannot orphan a heartbeat-producing
            # capture task after Provider.control drops its owning session.
            try:
                self.cancel_transports()
            finally:
                owned = tasks + ((inflight,) if inflight is not None else ())
                for task in owned:
                    task.cancel()
                await asyncio.gather(*owned, return_exceptions=True)
        if cancelled:
            raise asyncio.CancelledError


class Provider:
    def __init__(self, websocket, client_factory=SurfaceClient):
        self.ws, self.client_factory = websocket, client_factory
        self.active = None
        self.tasks = set()

    async def send(self, value):
        await asyncio.wait_for(self.ws.send(json.dumps(value)), 2)

    async def control(self, reader, writer):
        task = asyncio.current_task()
        if len(self.tasks) >= 8:
            writer.close()
            return
        self.tasks.add(task)
        session = None
        try:
            bridge.check_peer(writer.get_extra_info('socket'))
            raw = await asyncio.wait_for(reader.readline(), 3)
            if not raw or len(raw) > bridge.MAX_LOCAL:
                return
            if self.active is not None:
                writer.write(b'{"state":"busy","count":0}\n')
                await asyncio.wait_for(writer.drain(), 1)
                return
            request = json.loads(raw, object_pairs_hook=wire.unique_object)
            session = Session(request, self.send, self.client_factory)
            request = raw = None  # Credentials stay only in the owned HTTP clients.
            self.active = session
            await session.run(reader, writer)
        except Exception:
            # Never print request, token, image bytes, OpenDeck action settings or hub bodies.
            try:
                writer.write(b'{"state":"error","count":0}\n')
                await asyncio.wait_for(writer.drain(), 1)
            except Exception:
                pass
        finally:
            if session is not None and self.active is session:
                session.stop()
                session.cancel_transports()  # Forced fallback, not just quiescence.
                self.active = None
            writer.close()
            self.tasks.discard(task)

    async def receive(self):
        async for raw in self.ws:
            value = json.loads(raw, object_pairs_hook=wire.unique_object)
            if not isinstance(value, dict):
                raise ValueError('Invalid OpenDeck message')
            session = self.active
            if session is None or session.stopped.is_set() or session.quiescing:
                continue
            if value.get('event') == 'deviceDidConnect' and value.get('device') == session.identifier:
                session.ack.set()
            try:
                command = await asyncio.to_thread(bridge.output_command, session.identifier, value)
                if command is not None:
                    session.pending.put(command)
            except Exception:
                session.state = 'error'
                session.stop()

    async def run(self):
        server = await asyncio.start_unix_server(self.control, path=bridge.local_address(), limit=bridge.MAX_LOCAL)
        try:
            async with server:
                await self.receive()
        finally:
            server.close()
            if self.active is not None:
                self.active.stop()
            if self.tasks:
                # Existing HTTP/release deadlines bound cleanup; no replacement activation.
                await asyncio.wait_for(asyncio.gather(*tuple(self.tasks), return_exceptions=True), 22)


async def plugin(args):
    from websockets.asyncio.client import connect
    # Exactly one loopback connection; no proxy, auto-reconnect or persisted target.
    async with connect(f'ws://127.0.0.1:{args.port}', proxy=None, open_timeout=3,
                       close_timeout=1, max_size=bridge.MAX_IMAGE + 4096, max_queue=16,
                       compression=None, ping_interval=10, ping_timeout=3) as ws:
        await asyncio.wait_for(ws.send(json.dumps({'event': 'registerPlugin', 'uuid': bridge.PLUGIN})), 2)
        await Provider(ws).run()


def main():
    parser = argparse.ArgumentParser(description='PortClaim OpenDeck provider (launch from OpenDeck)')
    parser.add_argument('-port', type=int, required=True)
    parser.add_argument('-pluginUUID', required=True)
    parser.add_argument('-registerEvent', required=True)
    parser.add_argument('-info', required=True)
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535 or args.pluginUUID != bridge.PLUGIN or args.registerEvent != 'registerPlugin':
        parser.error('Invalid OpenDeck launch contract')
    try:
        asyncio.run(plugin(args))
    except (Exception, KeyboardInterrupt):
        print('PortClaim provider stopped. Inspect OpenDeck/hub; no automatic reconnect or capture.')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
