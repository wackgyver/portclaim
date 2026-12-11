import asyncio
import copy
import json
from pathlib import Path
import shutil
import subprocess
import threading
import unittest
from unittest.mock import patch

from client.linux import opendeck_actions as actions

ROOT = Path(__file__).resolve().parents[2]
MIC = 'org.portclaim.controls.microphone'
CAM = 'org.portclaim.controls.camera'


def state(microphone='off', camera='off', revision=7):
    return {'schema': 1, 'instance': '12345678123456781234567812345678',
            'revision': revision, 'devices': {'microphone': {'state': microphone},
                                            'camera': {'state': camera}}}


def event(kind, context='device.profile.Keypad.0.0', action=MIC, mode='toggle', **payload):
    return {'event': kind, 'action': action, 'context': context,
            'payload': {'controller': 'Keypad', 'isInMultiAction': False,
                        'settings': {'mode': mode}, **payload}}


def title_notification(context='device.profile.Keypad.0.0', action=MIC):
    # OpenDeck v2.14.3 (010bee1), outbound/states.rs: this follows willAppear
    # and deliberately has neither controller nor isInMultiAction.
    return {'event': 'titleParametersDidChange', 'action': action,
            'context': context, 'device': 'device', 'payload': {
                'settings': {}, 'coordinates': {'row': 0, 'column': 0}, 'state': 0,
                'title': '', 'titleParameters': {'fontFamily': '', 'fontSize': 16,
                    'fontStyle': 'Regular', 'fontUnderline': False, 'showTitle': False,
                    'titleAlignment': 'middle', 'titleColor': '#FFFFFF'}}}


class WebSocket:
    def __init__(self):
        self.sent = []

    async def send(self, value):
        self.sent.append(json.loads(value))


class Receiver:
    def __init__(self):
        self.calls = []
        self.value = state()
        self.fail_status = False
        self.fail_set = False

    def __call__(self, message, timeout=1.0):
        self.calls.append(dict(message))
        if message['op'] == 'status':
            if self.fail_status:
                raise OSError('receiver missing')
            return copy.deepcopy(self.value)
        if self.fail_set:
            raise TimeoutError('unknown delivery')
        return {**copy.deepcopy(self.value), 'accepted': True}


class ControlsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.ws, self.receiver = WebSocket(), Receiver()
        self.plugin = actions.ControlsPlugin(self.ws, self.receiver)

    async def asyncTearDown(self):
        await self.plugin.close()

    async def finish_command(self):
        if self.plugin.command_task:
            await asyncio.wait_for(self.plugin.command_task, 2)

    def commands(self):
        return [value for value in self.receiver.calls if value['op'] == 'set']

    async def test_startup_appearance_settings_releases_do_not_activate(self):
        await self.plugin.poll_once()
        self.assertEqual(self.receiver.calls, [])
        self.plugin.handle(event('willAppear', mode='start'))
        await self.plugin.paint_once()
        self.assertEqual(self.ws.sent[-1]['payload'], {'state': 0})
        await self.plugin.poll_once()
        self.plugin.handle(event('didReceiveSettings', mode='stop'))
        self.plugin.handle(event('keyUp', mode='stop'))
        self.plugin.handle(event('propertyInspectorDidAppear'))
        await self.plugin.poll_once()
        self.assertTrue(self.receiver.calls)
        self.assertFalse(self.commands())

    async def test_opendeck_appearance_title_sequence_keeps_both_state_links(self):
        self.receiver.value = state('live', 'off')
        for index, action in enumerate((MIC, CAM)):
            context = f'device.profile.Keypad.{index}.0'
            self.plugin.handle(event('willAppear', context, action, settings={}))
            self.plugin.handle(title_notification(context, action))
        self.assertEqual(len(self.plugin.contexts), 2)
        await self.plugin.poll_once()
        await self.plugin.paint_once()
        paints = [value for value in self.ws.sent if value['event'] == 'setState']
        self.assertEqual([value['payload']['state'] for value in paints],
                         [actions.STATES.index('live'), actions.STATES.index('off')])
        self.assertFalse(self.commands())

    async def test_title_notification_during_paint_keeps_context_and_finishes_state(self):
        self.plugin.handle(event('willAppear'))
        self.receiver.value = state('live')
        await self.plugin.poll_once()
        send = self.ws.send
        async def notifying_send(raw):
            await send(raw)
            value = json.loads(raw)
            if value['event'] == 'setTitle':
                self.plugin.handle(title_notification(value['context']))
        self.ws.send = notifying_send
        await self.plugin.paint_once()
        self.assertEqual(self.ws.sent[-1]['event'], 'setState')
        self.assertEqual(self.ws.sent[-1]['payload'], {'state': actions.STATES.index('live')})
        self.receiver.value = state('off')
        await self.plugin.poll_once()
        await self.plugin.paint_once()
        self.assertEqual(self.ws.sent[-1]['payload'], {'state': actions.STATES.index('off')})
        self.assertEqual(len(self.plugin.contexts), 1)
        self.assertFalse(self.commands())

    async def test_non_control_notifications_cannot_change_context_mode_or_hold(self):
        appearance = event('willAppear', mode='stop')
        self.plugin.handle(appearance)
        context = self.plugin.contexts[appearance['context']]
        context.held = True
        for kind in ('titleParametersDidChange', 'propertyInspectorDidAppear',
                     'propertyInspectorDidDisappear', 'sendToPlugin', 'unknown'):
            notification = title_notification()
            notification['event'] = kind
            notification['payload']['settings'] = {'mode': 'start'}
            self.plugin.handle(notification)
            self.assertIs(self.plugin.contexts.get(appearance['context']), context)
            self.assertTrue(context.valid.is_set())
            self.assertTrue(context.held)
            self.assertEqual(context.mode, 'stop')
        self.assertFalse(self.receiver.calls)
        self.assertIsNone(self.plugin.command_task)

    async def test_two_mappings_modes_and_fresh_cas(self):
        for index, action in enumerate((MIC, CAM)):
            for mode in actions.MODES:
                context = f'device.profile.Keypad.{index}.0'
                self.plugin.handle(event('willAppear', context, action, mode))
                self.plugin.handle(event('keyDown', context, action, mode))
                await self.finish_command()
                command = self.commands()[-1]
                self.assertEqual(command['device'], actions.ACTIONS[action])
                self.assertEqual(command['mode'], mode)
                self.assertEqual(command['expected_revision'], 7)
                self.assertEqual(command['instance'], self.receiver.value['instance'])
                self.assertRegex(command['request_id'], r'^[0-9a-f]{32}$')
                self.assertEqual(self.receiver.calls[-2], {'op': 'status'})
                self.plugin.handle(event('keyUp', context, action, mode))
        self.assertEqual(len({c['request_id'] for c in self.commands()}), 6)

    async def test_latch_repeated_down_and_synthetic_up(self):
        self.plugin.handle(event('willAppear'))
        self.plugin.handle(event('keyDown'))
        self.plugin.handle(event('keyDown'))
        await self.finish_command()
        self.plugin.handle(event('keyDown'))
        self.assertEqual(len(self.commands()), 1)
        self.plugin.handle(event('keyUp'))
        self.plugin.handle(event('keyUp'))
        self.assertEqual(len(self.commands()), 1)
        self.plugin.handle(event('keyDown'))
        await self.finish_command()
        self.assertEqual(len(self.commands()), 2)

    async def test_feedback_is_observed_not_accepted_or_requested(self):
        self.plugin.handle(event('willAppear', mode='start'))
        self.receiver.value = state('starting', 'in_use')
        self.plugin.handle(event('keyDown', mode='start'))
        await self.finish_command()
        await self.plugin.paint_once()
        self.assertEqual(self.ws.sent[-1]['payload'], {'state': actions.STATES.index('starting')})
        for actual in actions.STATES:
            self.receiver.value = state(actual)
            await self.plugin.poll_once()
            await self.plugin.paint_once()
            self.assertEqual(self.ws.sent[-1]['payload'], {'state': actions.STATES.index(actual)})
            self.assertEqual(self.ws.sent[-3]['payload']['image'], 'icons/microphone-' + actual)
        count = len(self.ws.sent)
        await self.plugin.poll_once()
        await self.plugin.paint_once()
        self.assertEqual(len(self.ws.sent), count)

    async def test_live_read_failure_is_unavailable_then_read_only_recovery(self):
        self.plugin.handle(event('willAppear'))
        self.receiver.value = state('live')
        await self.plugin.poll_once()
        await self.plugin.paint_once()
        self.receiver.fail_status = True
        await self.plugin.poll_once()
        await self.plugin.paint_once()
        self.assertEqual(self.ws.sent[-1]['payload'], {'state': 0})
        self.receiver.fail_status = False
        await self.plugin.poll_once()
        self.assertEqual(next(iter(self.plugin.contexts.values())).state, 'live')
        self.assertFalse(self.commands())

    async def test_timeout_is_one_attempt_and_read_only_resync(self):
        self.plugin.handle(event('willAppear'))
        self.receiver.value = state('live')
        self.receiver.fail_set = True
        self.plugin.handle(event('keyDown'))
        await self.finish_command()
        self.assertEqual(len(self.commands()), 1)
        self.assertEqual(next(iter(self.plugin.contexts.values())).state, 'unavailable')
        self.plugin.handle(event('keyDown'))
        await self.plugin.poll_once()
        await self.plugin.poll_once()
        self.assertEqual(len(self.commands()), 1)
        self.assertEqual(self.receiver.calls[-1], {'op': 'status'})

    async def test_fresh_status_failure_never_sends_command(self):
        self.plugin.handle(event('willAppear'))
        self.receiver.fail_status = True
        self.plugin.handle(event('keyDown'))
        await self.finish_command()
        self.assertFalse(self.commands())

    async def test_settings_disappearance_and_shutdown_invalidate_unsent_work(self):
        for change in ('didReceiveSettings', 'willDisappear', 'replace', 'disconnect', 'unknown', 'close'):
            with self.subTest(change=change):
                entered, release = threading.Event(), threading.Event()
                receiver = Receiver()
                def blocked(message, timeout=1.0):
                    if message['op'] == 'status':
                        entered.set()
                        if not release.wait(1):
                            raise TimeoutError()
                    return receiver(message, timeout)
                plugin = actions.ControlsPlugin(WebSocket(), blocked)
                plugin.handle(event('willAppear'))
                plugin.handle(event('keyDown'))
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 1))
                    if change == 'replace':
                        plugin.handle(event('willAppear', action=CAM))
                    elif change == 'disconnect':
                        plugin.handle({'event': 'deviceDidDisconnect', 'device': 'device'})
                    elif change == 'unknown':
                        plugin.handle(event('willAppear', action='unknown'))
                    elif change == 'close':
                        await plugin.close()
                    else:
                        plugin.handle(event(change, mode='start'))
                    release.set()
                    await asyncio.gather(plugin.command_task, return_exceptions=True)
                    self.assertFalse([c for c in receiver.calls if c['op'] == 'set'])
                finally:
                    release.set()
                    await plugin.close()

    async def test_dispatch_rechecks_executor_delay_and_expiry(self):
        self.plugin.handle(event('willAppear'))
        name, ctx = next(iter(self.plugin.contexts.items()))
        deadline = self.plugin.clock() + 10
        self.plugin.handle(event('didReceiveSettings', mode='start'))
        self.assertIsNone(await asyncio.to_thread(self.plugin.dispatch, name, ctx, deadline, {'op': 'set'}))
        ctx = self.plugin.contexts[name]
        self.assertIsNone(await asyncio.to_thread(self.plugin.dispatch, name, ctx, -1, {'op': 'set'}))
        self.assertFalse(self.receiver.calls)

    async def test_busy_drops_other_gestures_instead_of_queueing(self):
        entered, release = threading.Event(), threading.Event()
        original = self.plugin.request
        def blocked(message, timeout=1.0):
            if message['op'] == 'status':
                entered.set()
                if not release.wait(1):
                    raise TimeoutError()
            return original(message, timeout)
        self.plugin.request = blocked
        self.plugin.handle(event('willAppear'))
        self.plugin.handle(event('willAppear', 'camera', CAM))
        self.plugin.handle(event('keyDown'))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 1))
            self.plugin.handle(event('keyDown', 'camera', CAM))
            self.plugin.handle(event('keyUp', 'camera', CAM))
            release.set()
            await self.finish_command()
            await asyncio.sleep(.01)
            self.assertEqual([c['device'] for c in self.commands()], ['microphone'])
        finally:
            release.set()

    async def test_keydown_during_poll_is_accepted_once(self):
        entered, release = threading.Event(), threading.Event()
        original = self.plugin.request
        first = True
        def blocked(message, timeout=1.0):
            nonlocal first
            if first:
                first = False
                entered.set()
                if not release.wait(1):
                    raise TimeoutError()
            return original(message, timeout)
        self.plugin.request = blocked
        self.plugin.handle(event('willAppear'))
        poll = asyncio.create_task(self.plugin.poll_once())
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 1))
            self.plugin.handle(event('keyDown'))
            self.plugin.handle(event('keyDown'))
            await asyncio.sleep(0)
            self.assertFalse(self.commands())
            self.assertEqual(self.receiver.calls, [])  # No overlapping IPC work.
            release.set()
            await poll
            await self.finish_command()
            self.assertEqual(len(self.commands()), 1)
            self.assertEqual([call['op'] for call in self.receiver.calls], ['status', 'status', 'set'])
            self.plugin.handle(event('keyDown'))
            self.assertEqual(len(self.commands()), 1)
        finally:
            release.set()
            await asyncio.gather(poll, return_exceptions=True)

    async def test_gesture_waiting_for_poll_rechecks_lifecycle_and_expiry(self):
        for change in ('willDisappear', 'didReceiveSettings', 'expiry', 'close'):
            with self.subTest(change=change):
                entered, release = threading.Event(), threading.Event()
                receiver = Receiver()
                now = [0.0]
                def blocked(message, timeout=1.0):
                    entered.set()
                    if not release.wait(1):
                        raise TimeoutError()
                    return receiver(message, timeout)
                plugin = actions.ControlsPlugin(WebSocket(), blocked, clock=lambda: now[0])
                plugin.handle(event('willAppear'))
                poll = asyncio.create_task(plugin.poll_once())
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 1))
                    plugin.handle(event('keyDown'))
                    await asyncio.sleep(0)
                    self.assertTrue(plugin.command_busy)
                    if change == 'expiry':
                        now[0] = actions.GESTURE_LIFETIME + .01
                    elif change == 'close':
                        await plugin.close()
                    else:
                        plugin.handle(event(change, mode='start'))
                    release.set()
                    await poll
                    await asyncio.gather(plugin.command_task, return_exceptions=True)
                    # Only the already-entered ordinary poll, not even a stale
                    # gesture's fresh read, is permitted after invalidation.
                    self.assertEqual(receiver.calls, [{'op': 'status'}])
                finally:
                    release.set()
                    await asyncio.gather(poll, return_exceptions=True)
                    await plugin.close()

    async def test_poll_lock_wait_expires_without_releasing_others_lock(self):
        entered, release = threading.Event(), threading.Event()
        def blocked(message, timeout=1.0):
            entered.set()
            if not release.wait(1):
                raise TimeoutError()
            return self.receiver(message, timeout)
        self.plugin.request = blocked
        self.plugin.handle(event('willAppear'))
        poll = asyncio.create_task(self.plugin.poll_once())
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 1))
            with patch.object(actions, 'GESTURE_LIFETIME', .03):
                self.plugin.handle(event('keyDown'))
            await asyncio.wait_for(self.plugin.command_task, .3)
            self.assertFalse(self.plugin.command_busy)
            self.assertTrue(self.plugin.ipc_lock.locked())
            release.set()
            await poll
            self.assertEqual(self.receiver.calls, [{'op': 'status'}])
            self.assertFalse(self.commands())
        finally:
            release.set()
            await asyncio.gather(poll, return_exceptions=True)

    async def test_poll_wait_does_not_refresh_original_gesture_deadline(self):
        entered, release = threading.Event(), threading.Event()
        now = [0.0]
        calls = 0
        def blocked(message, timeout=1.0):
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                if not release.wait(1):
                    raise TimeoutError()
            else:
                now[0] = .51  # Fresh read consumed the remaining original budget.
            return self.receiver(message, timeout)
        self.plugin.clock = lambda: now[0]
        self.plugin.request = blocked
        self.plugin.handle(event('willAppear'))
        poll = asyncio.create_task(self.plugin.poll_once())
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 1))
            self.plugin.handle(event('keyDown'))
            await asyncio.sleep(0)
            now[0] = .4
            release.set()
            await poll
            await self.finish_command()
            self.assertEqual([c['op'] for c in self.receiver.calls], ['status', 'status'])
            self.assertFalse(self.commands())
        finally:
            release.set()
            await asyncio.gather(poll, return_exceptions=True)

    async def test_waiting_gesture_consumes_other_presses_and_preserves_new_feedback(self):
        entered, release = threading.Event(), threading.Event()
        first = True
        def blocked(message, timeout=1.0):
            nonlocal first
            self.receiver.calls.append(dict(message))
            if first:
                first = False
                entered.set()
                if not release.wait(1):
                    raise TimeoutError()
                return state('off', revision=7)
            if message['op'] == 'status':
                return state('off', revision=8)
            return {**state('live', revision=9), 'accepted': True}
        self.plugin.request = blocked
        self.plugin.handle(event('willAppear'))
        self.plugin.handle(event('willAppear', 'camera', CAM))
        poll = asyncio.create_task(self.plugin.poll_once())
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 1))
            self.plugin.handle(event('keyDown'))
            self.plugin.handle(event('keyUp'))
            self.plugin.handle(event('keyDown'))  # A second physical press: drop.
            self.plugin.handle(event('keyDown', 'camera', CAM))
            await self.plugin.poll_once()  # Must not queue behind the command.
            await asyncio.sleep(0)
            self.assertEqual(self.receiver.calls, [{'op': 'status'}])
            release.set()
            await poll
            await self.finish_command()
            self.assertEqual([c['op'] for c in self.receiver.calls], ['status', 'status', 'set'])
            self.assertEqual(self.commands()[0]['device'], 'microphone')
            self.assertEqual(self.commands()[0]['expected_revision'], 8)
            self.assertEqual(self.plugin.contexts['device.profile.Keypad.0.0'].state, 'live')
            await self.plugin.paint_once()
            mic_paints = [p for p in self.ws.sent if p['context'] == 'device.profile.Keypad.0.0']
            self.assertEqual(mic_paints[-1]['payload'], {'state': actions.STATES.index('live')})
            await asyncio.sleep(.01)
            self.assertEqual(len(self.commands()), 1)
        finally:
            release.set()
            await asyncio.gather(poll, return_exceptions=True)

    async def test_cancelled_poll_cannot_overlap_synchronous_command_work(self):
        entered, release = threading.Event(), threading.Event()
        first = True
        def blocked(message, timeout=1.0):
            nonlocal first
            self.receiver.calls.append(dict(message))
            if first:
                first = False
                entered.set()
                if not release.wait(1):
                    raise TimeoutError()
            return state()
        self.plugin.request = blocked
        self.plugin.handle(event('willAppear'))
        poll = asyncio.create_task(self.plugin.poll_once())
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 1))
            poll.cancel()
            await asyncio.gather(poll, return_exceptions=True)
            self.plugin.handle(event('keyDown'))
            await asyncio.sleep(.02)
            self.assertEqual(self.receiver.calls, [{'op': 'status'}])
            release.set()
            await self.finish_command()
            self.assertEqual([c['op'] for c in self.receiver.calls], ['status', 'status', 'set'])
        finally:
            release.set()
            await asyncio.gather(poll, return_exceptions=True)

    async def test_invalid_modes_unknown_actions_encoders_and_multi_actions(self):
        for invalid in ('mute', '', None, 1, {}, []):
            self.plugin.handle(event('willAppear', mode=invalid))
            self.plugin.handle(event('keyDown', mode=invalid))
            self.assertEqual(next(iter(self.plugin.contexts.values())).state, 'error')
            self.assertIsNone(self.plugin.command_task)
        for payload in ({'controller': 'Encoder'}, {'isInMultiAction': True}, {'isInMultiAction': 0}):
            self.plugin.handle(event('willAppear', **payload))
            self.plugin.handle(event('keyDown', **payload))
            self.assertEqual(self.plugin.contexts, {})
        self.plugin.handle(event('willAppear', action='unknown'))
        self.plugin.handle(event('keyDown', action='unknown'))
        self.assertFalse(self.receiver.calls)

    async def test_settings_preserve_hold_and_default_toggle(self):
        initial = event('willAppear', settings={})
        self.plugin.handle(initial)
        self.assertEqual(next(iter(self.plugin.contexts.values())).mode, 'toggle')
        self.plugin.handle(event('keyDown'))
        await self.finish_command()
        self.plugin.handle(event('didReceiveSettings', mode='start'))
        self.plugin.handle(event('keyDown', mode='start'))
        self.assertEqual(len(self.commands()), 1)
        self.plugin.handle(event('keyUp', mode='start'))
        self.plugin.handle(event('keyDown', mode='start'))
        await self.finish_command()
        self.assertEqual(len(self.commands()), 2)

    async def test_rejected_command_is_not_retried_or_assumed_success(self):
        def rejected(message, timeout=1.0):
            self.receiver.calls.append(message)
            return {**state('in_use'), 'accepted': False}
        self.plugin.request = rejected
        self.plugin.handle(event('willAppear'))
        self.plugin.handle(event('keyDown'))
        await self.finish_command()
        self.assertEqual(len(self.commands()), 1)
        self.assertEqual(next(iter(self.plugin.contexts.values())).state, 'in_use')

    async def test_context_bound(self):
        for index in range(actions.MAX_CONTEXTS + 100):
            self.plugin.handle(event('willAppear', str(index)))
        self.assertEqual(len(self.plugin.contexts), actions.MAX_CONTEXTS)
        self.assertFalse(self.receiver.calls)

    async def test_poll_visible_only_and_cadence(self):
        self.assertLessEqual(actions.POLL_INTERVAL, .25)
        self.plugin.handle(event('willAppear'))
        task = asyncio.create_task(self.plugin.poll())
        try:
            await asyncio.sleep(.46)
            self.assertGreaterEqual(len(self.receiver.calls), 3)
            self.plugin.handle(event('willDisappear'))
            count = len(self.receiver.calls)
            await asyncio.sleep(.25)
            self.assertEqual(len(self.receiver.calls), count)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_reconnect_is_read_only_and_starts_unavailable(self):
        self.plugin.handle(event('willAppear'))
        self.receiver.value = state('live')
        await self.plugin.poll_once()
        self.plugin.handle({'event': 'deviceDidDisconnect', 'device': 'device'})
        self.assertFalse(self.plugin.contexts)
        self.plugin.handle(event('keyUp'))
        self.plugin.handle({'event': 'deviceDidConnect', 'device': 'device'})
        self.plugin.handle(event('willAppear'))
        self.assertEqual(next(iter(self.plugin.contexts.values())).state, 'unavailable')
        await self.plugin.poll_once()
        self.assertFalse(self.commands())

    async def test_open_deck_disconnect_cancels_unsent_work(self):
        entered, release = threading.Event(), threading.Event()
        receiver = Receiver()
        def blocked(message, timeout=1.0):
            entered.set()
            if not release.wait(1):
                raise TimeoutError()
            return receiver(message, timeout)
        class DisconnectSocket(WebSocket):
            async def __aiter__(socket):
                yield json.dumps(event('willAppear'))
                yield json.dumps(event('keyDown'))
                await asyncio.to_thread(entered.wait, 1)
                # EOF while the fresh read is pending.
        plugin = actions.ControlsPlugin(DisconnectSocket(), blocked)
        try:
            await asyncio.wait_for(plugin.run(), 1)
            self.assertTrue(plugin.closed)
            self.assertFalse(plugin.contexts)
        finally:
            release.set()
            await plugin.close()
        await asyncio.sleep(.01)
        self.assertFalse([c for c in receiver.calls if c['op'] == 'set'])

    async def test_expired_gesture_does_not_activate_after_slow_fresh_read(self):
        now = [0.0]
        def expired(message, timeout=1.0):
            now[0] = 1.0
            return self.receiver(message, timeout)
        self.plugin.clock = lambda: now[0]
        self.plugin.request = expired
        self.plugin.handle(event('willAppear'))
        self.plugin.handle(event('keyDown'))
        await self.finish_command()
        self.assertFalse(self.commands())

    async def test_no_paint_to_disappeared_context(self):
        self.plugin.handle(event('willAppear'))
        self.plugin.handle(event('willDisappear'))
        await self.plugin.paint_once()
        self.assertEqual(self.ws.sent, [])


class ValidationTests(unittest.TestCase):
    def test_invalid_snapshot_enums_and_types(self):
        for value in (None, {}, state('muted'), state(camera='recording'),
                      {**state(), 'revision': True}, {**state(), 'schema': True},
                      {**state(), 'revision': -1}, {**state(), 'instance': 'not-a-uuid'},
                      {**state(), 'accepted': 1}, {**state(), 'devices': []}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                actions.snapshot(value)

    def test_manifest_and_font_independent_icons(self):
        import xml.etree.ElementTree as ET
        assets = ROOT / 'integrations/opendeck-actions'
        manifest = json.loads((assets / 'manifest.json').read_text())
        self.assertEqual(manifest['OS'], [{'Platform': 'linux'}])
        self.assertEqual(manifest['CodePathLin'], 'run')
        self.assertNotIn('DeviceNamespace', manifest)
        self.assertEqual({a['UUID'] for a in manifest['Actions']}, set(actions.ACTIONS))
        for action in manifest['Actions']:
            self.assertEqual(action['Controllers'], ['Keypad'])
            self.assertTrue(action['DisableAutomaticStates'])
            self.assertFalse(action['SupportedInMultiActions'])
            self.assertTrue(action['States'][0]['Image'].endswith('-unavailable'))
            self.assertEqual(len(action['States']), len(actions.STATES))
            colours = {}
            for item, state_name in zip(action['States'], actions.STATES):
                self.assertFalse(item['ShowTitle'])
                path = assets / (item['Image'] + '.svg')
                image = ET.fromstring(path.read_text())
                self.assertEqual(image.attrib['viewBox'], '0 0 64 64')
                self.assertFalse(image.findall('{http://www.w3.org/2000/svg}text'))
                self.assertTrue(image.findall('{http://www.w3.org/2000/svg}path'))
                colours[state_name] = image.find('{http://www.w3.org/2000/svg}rect').attrib['fill']
            self.assertEqual(colours['starting'], colours['stopping'])
            self.assertNotIn(colours['live'], [v for k, v in colours.items() if k != 'live'])
            self.assertNotEqual(colours['off'], colours['unavailable'])

    @unittest.skipUnless(shutil.which('node'), 'Node unavailable for fake inspector DOM')
    def test_property_inspector_only_sends_settings_on_explicit_change(self):
        html = (ROOT / 'integrations/opendeck-actions/property-inspector.html').read_text()
        script = html.split('<script>', 1)[1].split('</script>', 1)[0]
        harness = r'''
const vm = require('vm');
const assert = require('assert');
const elements = {mode: {disabled: true}, status: {}};
const sent = [];
let ws;
class Socket {
  static OPEN = 1;
  constructor(url) { this.readyState = 1; ws = this; }
  send(raw) { sent.push(JSON.parse(raw)); }
}
const sandbox = {document: {getElementById: id => elements[id]}, WebSocket: Socket};
vm.createContext(sandbox);
vm.runInContext(INPUT, sandbox);
const info = {action: 'org.portclaim.controls.microphone', context: 'lcd',
  payload: {controller: 'Keypad', isInMultiAction: false, settings: {}}};
sandbox.connectElgatoStreamDeckSocket('12345', 'pi', 'registerPropertyInspector', '{}', JSON.stringify(info));
assert.equal(elements.mode.value, 'toggle');
assert.equal(sent.length, 0);
ws.onopen();
assert.deepEqual(sent, [{event: 'registerPropertyInspector', uuid: 'pi'}]);
ws.onmessage({data: JSON.stringify({event: 'didReceiveSettings', context: 'lcd', payload: {settings: {mode: 'stop'}}})});
assert.equal(elements.mode.value, 'stop');
assert.equal(sent.length, 1);
elements.mode.value = 'start';
elements.mode.onchange();
assert.deepEqual(sent[1], {event: 'setSettings', context: 'lcd', payload: {mode: 'start'}});
elements.mode.value = 'invalid';
elements.mode.onchange();
assert.equal(sent.length, 2);
ws.readyState = 3;
ws.onclose();
elements.mode.value = 'toggle';
elements.mode.onchange();
assert.equal(sent.length, 2);
assert.equal(elements.mode.disabled, true);
'''
        result = subprocess.run(['node', '-e', harness.replace('INPUT', json.dumps(script))],
                                text=True, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_cli_rejects_wrong_plugin_before_connect(self):
        with patch('sys.argv', ['plugin', '-port', '12345', '-pluginUUID', 'org.portclaim.device.sdPlugin',
                                '-registerEvent', 'registerPlugin', '-info', '{}']), \
                patch('sys.stderr'), patch.object(actions, 'plugin') as connect:
            with self.assertRaises(SystemExit):
                actions.main()
            connect.assert_not_called()
