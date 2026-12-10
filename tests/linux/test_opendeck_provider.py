"""Fake HTTP/USB and fake OpenDeck: no native device or desktop input."""
import asyncio
import json
import queue
import threading
import time
import unittest
from unittest.mock import patch

from client.common import opendeck as deck
from client.linux.opendeck_provider import PendingOutput, Provider, Session
from proto import control_surface as wire
from tests.common.test_control_surface_client import snapshot

TARGET = {'connection_id': '6-1', 'generation': 'a' * 64}
REQUEST = {'hub': 'http://hub.test:27180', 'token': 'never-log-private', 'target': TARGET}


class FakeResponse:
    def __init__(self, client):
        self.client = client
        self.sequence = 0
        self.events = queue.Queue()
        self.closed = False

    def read1(self, maximum):
        event = None
        if self.sequence:
            try:
                event = self.events.get(timeout=.025)
            except queue.Empty:
                pass
        self.sequence += 1
        return wire.encode(deck.MODEL, self.sequence, int(time.monotonic() * 1000), event)

    def close(self):
        self.closed = True


class FakeClient:
    def __init__(self, *_):
        self.calls = []
        self.response = FakeResponse(self)
        self.released = False
        self.final_busy = self.final_failed = False
        self.release_result = True
        self.claim_entered = threading.Event()
        self.claim_wait = None
        self.output_fail = False

    def fork(self):
        return self

    def snapshot(self):
        value = snapshot(model=deck.MODEL, schema=3, qualified=False, capture_available=True)
        value['output'] = wire.OUTPUT_CAPABILITIES
        if self.released:
            value['busy'], value['available'] = self.final_busy, not self.final_failed
        return value

    def claim(self, *_):
        self.calls.append('claim')
        self.claim_entered.set()
        if self.claim_wait is not None:
            self.claim_wait.wait(2)
        return '1' * 64

    def stream(self, *_):
        self.calls.append('stream')
        return self.response

    def output(self, lease, command):
        self.calls.append(command)
        if self.output_fail:
            raise ValueError('failure')
        return {'applied': True}

    def cancel(self):
        self.calls.append('cancel')

    def release(self, *_):
        self.calls.append('release')
        self.released = True
        return {'released': self.release_result}


class Writer:
    def __init__(self):
        self.rows = []

    def write(self, raw):
        self.rows.append(json.loads(raw))

    async def drain(self):
        await asyncio.sleep(0)


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    async def wait_until(self, predicate, timeout=2):
        async with asyncio.timeout(timeout):
            while not predicate():
                await asyncio.sleep(.01)

    def create_session(self, *, ack=True):
        client, messages = FakeClient(), []
        async def send(message):
            messages.append(message)
            if ack and message['event'] == 'registerDevice':
                session.ack.set()
        session = Session(REQUEST, send, lambda *_: client)
        return session, client, messages

    async def start_session(self, session):
        reader, writer = asyncio.StreamReader(), Writer()
        task = asyncio.create_task(session.run(reader, writer))
        await self.wait_until(lambda: session.state == 'active')
        return reader, writer, task

    async def test_inert_constructor_and_output_coalescing_clear_barrier(self):
        session, client, _ = self.create_session()
        self.assertEqual(client.calls, [])
        pending = PendingOutput()
        pending.put({'op': 'brightness', 'value': 30})
        image = deck.image_jpeg(None)
        for _ in range(100):
            for n in range(1, 7):
                pending.put({'op': 'images', 'images': {str(n): image}})
        self.assertEqual(len(pending.values), 7)
        pending.put({'op': 'clear'})
        pending.put({'op': 'images', 'images': {'1': image}})
        self.assertEqual((await pending.get())['op'], 'brightness')
        self.assertEqual((await pending.get())['op'], 'clear')
        self.assertEqual((await pending.get())['op'], 'images')

    async def test_full_duplex_edges_output_and_stop_release(self):
        session, client, messages = self.create_session()
        reader, writer, task = await self.start_session(session)
        session.pending.put({'op': 'brightness', 'value': 20})
        client.response.events.put({'kind': 'button', 'control': 'button_1', 'state': 1})
        client.response.events.put({'kind': 'button', 'control': 'button_1', 'state': 1})
        client.response.events.put({'kind': 'rotate', 'control': 'knob_3', 'delta': -1})
        await self.wait_until(lambda: any(m['event'] == 'encoderChange' for m in messages))
        reader.feed_eof()
        await asyncio.wait_for(task, 3)
        self.assertEqual(sum(m['event'] == 'keyDown' for m in messages), 1)
        self.assertEqual(sum(m['event'] == 'keyUp' for m in messages), 1)
        self.assertEqual(messages[-1], {'event': 'deregisterDevice', 'payload': session.identifier})
        self.assertIn({'op': 'brightness', 'value': 20}, client.calls)
        self.assertEqual(client.calls.count('claim'), 1)
        self.assertEqual(client.calls.count('release'), 1)
        self.assertTrue(client.response.closed)
        self.assertEqual(writer.rows[-1]['state'], 'stopped')

    async def test_delayed_registration_drains_but_never_replays_pre_activation_input(self):
        session, client, messages = self.create_session(ack=False)
        reader, writer = asyncio.StreamReader(), Writer()
        task = asyncio.create_task(session.run(reader, writer))
        await self.wait_until(lambda: session.registered)
        client.response.events.put({'kind': 'button', 'control': 'button_2', 'state': 1})
        client.response.events.put({'kind': 'rotate', 'control': 'knob_1', 'delta': 1})
        await asyncio.sleep(.8)  # Exceeds Guard's future-skew window if frames were buffered.
        self.assertGreater(client.response.sequence, 20)
        self.assertFalse(any(m['event'] in ('keyDown', 'encoderChange') for m in messages))
        session.ack.set()
        await self.wait_until(lambda: session.state == 'active')
        # A held pre-activation key remains suppressed through duplicate down and up.
        for state in (1, 0, 1, 0):
            client.response.events.put({'kind': 'button', 'control': 'button_2', 'state': state})
        await self.wait_until(lambda: any(m['event'] == 'keyUp' for m in messages))
        reader.feed_eof(); await asyncio.wait_for(task, 3)
        self.assertEqual(sum(m['event'] == 'keyDown' for m in messages), 1)
        self.assertEqual(sum(m['event'] == 'keyUp' for m in messages), 1)
        self.assertEqual(writer.rows[-1]['state'], 'stopped')

    async def test_release_ack_is_not_cleanup_proof_and_release_false_can_be_clean_race(self):
        for busy, failed, released, expected in ((True, False, True, 'uncertain'),
                                               (False, True, True, 'uncertain'),
                                               (False, False, False, 'stopped')):
            session, client, _ = self.create_session()
            client.final_busy, client.final_failed, client.release_result = busy, failed, released
            reader, writer, task = await self.start_session(session)
            reader.feed_eof(); await asyncio.wait_for(task, 3)
            self.assertEqual(writer.rows[-1]['state'], expected)

    async def test_disconnect_drains_sent_output_before_cancelling_stream(self):
        for external in (False, True):
            session, client, messages = self.create_session()
            entered, finish = threading.Event(), threading.Event()
            original = client.output
            def slow_output(lease, command):
                entered.set()
                if not finish.wait(2):
                    raise RuntimeError('fake test output did not finish')
                self.assertNotIn('cancel', client.calls)
                self.assertNotIn('release', client.calls)
                return original(lease, command)
            client.output = slow_output
            reader, writer, task = await self.start_session(session)
            session.pending.put({'op': 'brightness', 'value': 20})
            await self.wait_until(entered.is_set)
            session.pending.put({'op': 'brightness', 'value': 90})
            if external:
                session.stop()  # OpenDeck/provider shutdown, same graceful transport path.
            else:
                reader.feed_eof()  # PortClaim Disconnect.
            await self.wait_until(lambda: session.quiescing)
            before = client.response.sequence
            client.response.events.put({'kind': 'button', 'control': 'button_1', 'state': 1})
            await asyncio.sleep(.15)
            self.assertGreater(client.response.sequence, before)
            self.assertFalse(session.stopped.is_set())
            self.assertNotIn('cancel', client.calls)
            self.assertFalse(any(m['event'] == 'keyDown' for m in messages))
            finish.set()
            await asyncio.wait_for(task, 3)
            self.assertEqual([c for c in client.calls if isinstance(c, dict)], [{'op': 'brightness', 'value': 20}])
            self.assertEqual(client.calls.count('release'), 1)
            self.assertEqual(writer.rows[-1]['state'], 'stopped')

    async def test_task_cancellation_during_drain_always_cancels_transports(self):
        before = set(asyncio.all_tasks())
        session, client, _ = self.create_session()
        entered, finish = threading.Event(), threading.Event()
        def slow_output(*_):
            entered.set(); finish.wait(2)
            return {'applied': True}
        client.output = slow_output
        reader, writer, task = await self.start_session(session)
        try:
            session.pending.put({'op': 'brightness', 'value': 20})
            await self.wait_until(entered.is_set)
            reader.feed_eof()
            await self.wait_until(lambda: session.quiescing)
            task.cancel()  # Interrupt the await inside graceful drain, not initial wait().
            await self.wait_until(lambda: 'cancel' in client.calls, timeout=.5)
            finish.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
            self.assertTrue(session.stopped.is_set())
            self.assertTrue(client.response.closed)
            self.assertIn('release', client.calls)
            self.assertNotEqual(writer.rows[-1]['state'], 'stopped')
        finally:
            finish.set(); session.cancel_transports()
            children = set(asyncio.all_tasks()) - before
            for child in children:
                child.cancel()
            await asyncio.gather(*children, return_exceptions=True)

    async def test_cleanup_observation_covers_the_two_second_window(self):
        session, client, _ = self.create_session()
        original = client.snapshot
        start = time.monotonic()
        def snapshot_after_delayed_cleanup():
            value = original()
            value['busy'] = time.monotonic() - start < 1.2
            return value
        client.snapshot = snapshot_after_delayed_cleanup
        self.assertTrue(await session.cleanup_confirmed())
        self.assertGreaterEqual(time.monotonic() - start, 1.2)
        self.assertLess(time.monotonic() - start, 2.2)

    async def test_idle_heartbeats_keep_the_same_session_without_reclaim(self):
        session, client, messages = self.create_session()
        reader, writer, task = await self.start_session(session)
        await asyncio.sleep(1.7)  # Beyond a stream read timeout; idle heartbeats keep arriving.
        self.assertEqual(session.state, 'active')
        self.assertFalse(task.done())
        self.assertGreater(client.response.sequence, 40)
        self.assertEqual(client.calls.count('claim'), 1)
        self.assertFalse(any(m['event'] in ('keyDown', 'keyUp', 'encoderChange') for m in messages))
        reader.feed_eof(); await asyncio.wait_for(task, 3)
        self.assertEqual(writer.rows[-1]['state'], 'stopped')

    async def test_stop_during_claim_does_not_lose_returned_lease_or_open_stream(self):
        session, client, messages = self.create_session()
        client.claim_wait = threading.Event()
        reader, writer = asyncio.StreamReader(), Writer()
        task = asyncio.create_task(session.run(reader, writer))
        await self.wait_until(client.claim_entered.is_set)
        reader.feed_eof()
        await self.wait_until(session.stopped.is_set)
        client.claim_wait.set()
        await asyncio.wait_for(task, 3)
        self.assertNotIn('stream', client.calls)
        self.assertEqual(client.calls.count('release'), 1)
        self.assertEqual(messages, [])

    async def test_output_failure_stops_and_never_retries(self):
        session, client, _ = self.create_session()
        client.output_fail = True
        reader, writer, task = await self.start_session(session)
        session.pending.put({'op': 'brightness', 'value': 20})
        session.pending.put({'op': 'clear'})
        await asyncio.wait_for(task, 3)
        self.assertEqual(sum(isinstance(c, dict) for c in client.calls), 1)
        self.assertEqual(writer.rows[-1]['state'], 'error')
        self.assertEqual(client.calls.count('release'), 1)

    async def test_missing_output_capability_refused_before_claim(self):
        session, client, _ = self.create_session()
        original = client.snapshot
        client.snapshot = lambda: {k: v for k, v in original().items() if k != 'output'}
        reader, writer = asyncio.StreamReader(), Writer()
        await asyncio.wait_for(session.run(reader, writer), 3)
        self.assertNotIn('claim', client.calls)
        self.assertEqual(writer.rows[-1]['state'], 'error')


if __name__ == '__main__':
    unittest.main()
