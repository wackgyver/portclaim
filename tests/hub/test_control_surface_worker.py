"""SDK-shaped fakes only: never import the retained SDK or open any device."""
import builtins
from functools import partial
import os
import sys
import threading
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from hub import control_surface_worker as worker
from proto import control_surface as wire


def event(kind, **kwargs):
    # SDK enums expose .value; SimpleNamespace avoids importing the SDK.
    return NS(event_type=NS(value=kind), **kwargs)


class FakeDevice:
    def __init__(self, model, mode='events'):
        self.model, self.mode = model, mode
        self.key_callback = self.touch_callback = None

    def set_key_callback(self, callback):
        self.key_callback = callback

    def set_touchscreen_callback(self, callback, async_run=False):
        assert async_run is False
        self.touch_callback = callback

    def open(self):
        print('Fake SDK logging is not the protocol', flush=True)
        if self.mode == 'slow_open':
            time.sleep(.6)
        if self.mode == 'hang_open':
            time.sleep(30)
        if self.mode == 'open_error':
            raise RuntimeError('fake open failure')
        if self.mode == 'crash':
            os._exit(7)
        if self.mode == 'overflow':
            for _ in range(worker.QUEUE_LIMIT + 1):
                self.key_callback(self, event('button', key=NS(value=6), state=1))
        elif self.mode == 'invalid':
            self.key_callback(self, event('button', key=NS(value=999), state=1))
        elif self.mode == 'events':
            self.key_callback(self, event('unknown'))
            if self.model == 'n4pro':
                self.key_callback(self, event('button', key=NS(value=1), state=0))
                self.touch_callback(self, event('touch_point', x=321, y=65535))
            else:
                self.key_callback(self, event('button', key=NS(value=9), state=1))
                self.key_callback(self, event('button', key=NS(value=9), state=0))
            self.key_callback(self, event('knob_rotate', knob_id=NS(value='knob_1'),
                                          direction=NS(value='left')))
            time.sleep(.01)  # Ensure callbacks predate the post-open ready heartbeat.
        return True

    def close(self, notify=True):
        assert notify is False
        if self.mode == 'hang_close':
            time.sleep(30)
        if self.mode == 'close_error':
            raise RuntimeError('private fake device cleanup detail')


def fake_factory(model, mode='events'):
    return FakeDevice(model, mode)


class NormalizationTests(unittest.TestCase):
    def test_buttons_and_image_slots_are_distinct(self):
        for model, last in (('n1', 17), ('n3', 9), ('n4pro', 15)):
            for state in (0, 1):
                result = worker.normalize_event(model, event('button', key=NS(value=last), state=state))
                self.assertEqual(result, {'kind': 'button', 'control': f'button_{last}', 'state': state})
        for model, invalid in (('n1', 18), ('n3', 10), ('n4pro', 5)):
            with self.assertRaises(ValueError):
                worker.normalize_event(model, event('button', key=NS(value=invalid), state=1))

    def test_knob_press_and_rotation_all_models(self):
        for model, count in (('n1', 1), ('n3', 3), ('n4pro', 4)):
            for n in range(1, count + 1):
                knob = NS(value=f'knob_{n}')
                for state in (0, 1):
                    self.assertEqual(worker.normalize_event(model, event('knob_press', knob_id=knob, state=state)),
                                     {'kind': 'button', 'control': knob.value, 'state': state})
                for direction, delta in (('left', -1), ('right', 1)):
                    self.assertEqual(worker.normalize_event(model, event('knob_rotate', knob_id=knob,
                                                                        direction=NS(value=direction))),
                                     {'kind': 'rotate', 'control': knob.value, 'delta': delta})

    def test_n4_activation_pulses_swipe_and_raw_touch(self):
        for key in range(1, 5):
            self.assertEqual(worker.normalize_event('n4pro', event('button', key=key, state=0)),
                             {'kind': 'pulse', 'control': f'button_{key}'})
            with self.assertRaises(ValueError):
                worker.normalize_event('n4pro', event('button', key=key, state=1))
        for direction in ('left', 'right'):
            self.assertEqual(worker.normalize_event('n4pro', event('swipe', direction=NS(value=direction))),
                             {'kind': 'swipe', 'control': 'touch', 'direction': direction})
        self.assertEqual(worker.normalize_event('n4pro', event('touch_point', x=0, y=65535)),
                         {'kind': 'touch', 'control': 'touch', 'x': 0, 'y': 65535})

    def test_unknown_only_ignored_and_known_malformed_rejected(self):
        self.assertIsNone(worker.normalize_event('n3', event('unknown')))
        bad = [NS(), event('BUTTON', key=1, state=1), event('dip_switch'),
               event('button', key=True, state=1), event('button', key=1, state=True),
               event('button', key=1, state=2), event('button', state=1),
               event('knob_press', knob_id='knob_1', state=False),
               event('knob_rotate', knob_id='knob_1', direction='up'),
               event('knob_rotate', knob_id='knob_4', direction='left'),
               event('swipe', direction='left'), event('touch_point', x=1, y=2)]
        for item in bad:
            with self.subTest(item=item), self.assertRaises(ValueError):
                worker.normalize_event('n3', item)
        for x, y in ((True, 2), (1, -1), (65536, 2), (None, 2)):
            with self.assertRaises(ValueError):
                worker.normalize_event('n4pro', event('touch_point', x=x, y=y))

    def test_rotation_and_swipe_cannot_be_held_or_boolean_state(self):
        for state in (1, True, False, -1, '0'):
            for item in (event('knob_rotate', knob_id='knob_1', direction='left', state=state),
                         event('swipe', direction='left', state=state)):
                with self.subTest(state=state), self.assertRaises(ValueError):
                    worker.normalize_event('n4pro', item)

    def test_adapter_sticky_failure_and_bounded_queue(self):
        adapter = worker.CallbackAdapter('n3')
        for _ in range(worker.QUEUE_LIMIT + 10):
            adapter(None, event('button', key=1, state=1))
        self.assertEqual(adapter.failure, 'callback overflow')
        self.assertEqual(adapter.events.qsize(), worker.QUEUE_LIMIT)
        adapter = worker.CallbackAdapter('n3')
        adapter(None, event('button', key=1, state=True))
        adapter(None, event('button', key=1, state=1))
        self.assertEqual(adapter.failure, 'invalid callback')
        self.assertTrue(adapter.events.empty())

    def test_callback_threads_preserve_capture_order(self):
        adapter = worker.CallbackAdapter('n3')
        threads = [threading.Thread(target=adapter, args=(None, event('button', key=1, state=1)))
                   for _ in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        times = [adapter.events.get_nowait()[1] for _ in threads]
        self.assertEqual(times, sorted(times))
        self.assertIsNone(adapter.failure)


class FramingTests(unittest.TestCase):
    def parser(self):
        parser = worker._Frames('n3', clock=lambda: 10)
        self.assertEqual(parser.accept(wire.encode('n3', 1, 10000)), [])
        return parser

    def test_roundtrip_capture_time_and_partial_framing(self):
        parser = self.parser()
        payload = {'kind': 'button', 'control': 'button_1', 'state': 1}
        raw = wire.encode('n3', 2, 10000, payload)
        parser.buffer.extend(raw[:10])
        self.assertIsNone(parser.pop())
        parser.buffer.extend(raw[10:])
        self.assertEqual(parser.pop(), [(payload, 10.0)])
        self.assertIsNone(parser.pop())

    def test_model_sequence_schema_json_and_time_faults(self):
        raw = wire.encode('n3', 2, 10000)
        cases = [raw.replace(b'"n3"', b'"n1"'), raw.replace(b'"seq":2', b'"seq":3'),
                 raw.replace(b'"schema":1', b'"schema":true'), raw.replace(b'"seq":2', b'"seq":2,"seq":2'),
                 wire.encode('n3', 2, 8900), wire.encode('n3', 2, 10100),
                 b'not json\n', b'{}\n', b'x' * (wire.MAX_LINE + 1) + b'\n', raw[:-1]]
        for value in cases:
            with self.subTest(value=value[:100]), self.assertRaises(worker.WorkerFailure):
                self.parser().accept(value)
        with self.assertRaises(worker.WorkerFailure):
            worker._Frames('n3', clock=lambda: 10).accept(wire.encode('n3', 1, 8000))

    def test_oversized_unterminated_frame_and_error(self):
        parser = self.parser()
        parser.buffer.extend(b'x' * wire.MAX_LINE)
        with self.assertRaises(worker.WorkerFailure):
            parser.pop()
        with self.assertRaisesRegex(worker.WorkerFailure, 'callback overflow'):
            self.parser().accept(b'{"error":"callback overflow"}\n')


class WorkerProcessTests(unittest.TestCase):
    def test_production_rejected_before_process_or_sdk_import_even_with_env(self):
        original_import = builtins.__import__
        def guarded_import(name, *args, **kwargs):
            if name.startswith(('StreamDock', 'hid', 'usb')):
                self.fail('SDK/native import attempted')
            return original_import(name, *args, **kwargs)
        with patch('builtins.__import__', side_effect=guarded_import), \
                patch.dict(os.environ, {'PORTCLAIM_SURFACE_SDK_ENABLED': '1'}), \
                patch.object(worker.multiprocessing, 'get_context') as context:
            self.assertFalse(worker.QUALIFIED_MODELS)
            for model in wire.MODELS:
                with self.assertRaises(worker.QualificationRequired):
                    worker.WorkerCapture(model)
                with self.assertRaises(worker.QualificationRequired):
                    worker.blocked_sdk_factory(model)
            context.assert_not_called()
        self.assertFalse(any(name.startswith('StreamDock') for name in sys.modules))

    def test_remote_import_path_is_not_a_factory(self):
        with self.assertRaises(ValueError):
            worker.WorkerCapture('n3', factory='StreamDock.DeviceManager')

    def test_context_waits_for_startup_before_reporting_ready(self):
        start = time.monotonic()
        with worker.WorkerCapture('n3', factory=partial(fake_factory, mode='slow_open')) as capture:
            self.assertTrue(capture._received)
            self.assertGreaterEqual(time.monotonic() - start, .6)
            self.assertLess(time.monotonic() - start, worker.STARTUP_TIMEOUT)

    def test_spawn_event_flow_heartbeat_and_graceful_stop(self):
        for model in ('n3', 'n4pro'):
            with self.subTest(model=model), worker.WorkerCapture(model, factory=fake_factory) as capture:
                self.assertEqual(capture._process._start_method, 'spawn')
                self.assertNotEqual(capture._process.pid, os.getpid())
                events = []
                deadline = time.monotonic() + 3
                while len(events) < 3 and time.monotonic() < deadline:
                    events.extend(capture.read())
                self.assertEqual(len(events), 3)
                self.assertEqual(events[-1][0], {'kind': 'rotate', 'control': 'knob_1', 'delta': -1})
                for _, captured in events:
                    self.assertLess(abs(time.monotonic() - captured), worker.MAX_AGE)
                if model == 'n4pro':
                    self.assertEqual(events[0][0]['kind'], 'pulse')
                    self.assertEqual(events[1][0]['kind'], 'touch')
                self.assertEqual(capture.read(), [])
            self.assertFalse(capture._process.is_alive())
            self.assertEqual(capture._process.exitcode, 0)
            capture.close()
            with self.assertRaises(worker.WorkerFailure):
                capture.read()

    def assert_eventual_failure(self, mode):
        capture = worker.WorkerCapture('n3', factory=partial(fake_factory, mode=mode))
        pid = capture._process.pid
        try:
            deadline = time.monotonic() + worker.STARTUP_TIMEOUT + 2
            with self.assertRaises(worker.WorkerFailure):
                while time.monotonic() < deadline:
                    capture.read()
            with self.assertRaises(worker.WorkerFailure):
                capture.read()
            self.assertEqual(capture._process.pid, pid)  # No restart.
            self.assertFalse(capture._process.is_alive())
        finally:
            if mode in ('crash', 'hang_open'):
                with self.assertRaisesRegex(worker.WorkerFailure, 'unconfirmed'):
                    capture.close()
            else:
                capture.close()

    def test_crash_callback_error_overflow_and_open_error_fail_closed(self):
        for mode in ('crash', 'invalid', 'overflow', 'open_error'):
            with self.subTest(mode=mode):
                self.assert_eventual_failure(mode)

    def test_hung_open_expires_and_hung_close_is_bounded(self):
        self.assert_eventual_failure('hang_open')
        capture = worker.WorkerCapture('n3', factory=partial(fake_factory, mode='hang_close'))
        deadline = time.monotonic() + 3
        while not capture._received and time.monotonic() < deadline:
            capture.read()
        start = time.monotonic()
        with self.assertRaisesRegex(worker.WorkerFailure, 'unconfirmed'):
            capture.close()
        self.assertLess(time.monotonic() - start, 2)
        self.assertFalse(capture._process.is_alive())
        self.assertNotEqual(capture._process.exitcode, 0)
        with self.assertRaisesRegex(worker.WorkerFailure, 'unconfirmed'):
            capture.__exit__(None, None, None)

    def test_child_close_error_is_sticky_even_after_process_death(self):
        capture = worker.WorkerCapture('n3', factory=partial(fake_factory, mode='close_error'))
        deadline = time.monotonic() + 3
        while not capture._received and time.monotonic() < deadline:
            capture.read()
        with self.assertRaisesRegex(worker.WorkerFailure, 'unconfirmed'):
            capture.close()
        self.assertFalse(capture._process.is_alive())
        self.assertEqual(capture._process.exitcode, 1)
        with self.assertRaisesRegex(worker.WorkerFailure, 'unconfirmed'):
            capture.close()
        with self.assertRaisesRegex(worker.WorkerFailure, 'unconfirmed'):
            capture.read()

    def test_slow_consumer_cannot_replay_buffered_events(self):
        with worker.WorkerCapture('n3', factory=fake_factory) as capture:
            deadline = time.monotonic() + 3
            while not capture._received and time.monotonic() < deadline:
                capture.read()
            time.sleep(worker.MAX_AGE + .05)
            with self.assertRaises(worker.WorkerFailure):
                capture.read()
            self.assertFalse(capture._process.is_alive())

    def test_malformed_stop_command_is_terminal_not_a_control_api(self):
        with worker.WorkerCapture('n3', factory=partial(fake_factory, mode='idle')) as capture:
            capture._channel.sendall(b'{"stop":false}\n')
            deadline = time.monotonic() + 3
            with self.assertRaises(worker.WorkerFailure):
                while time.monotonic() < deadline:
                    capture.read()
            self.assertFalse(capture._process.is_alive())

    def test_unconfirmed_child_shutdown_stays_visible_without_repeated_signals(self):
        capture = worker.WorkerCapture.__new__(worker.WorkerCapture)
        capture._closed = capture._cleanup_failed = False
        capture._failure = None
        capture._channel = Mock()
        capture._process = Mock()
        capture._process.is_alive.return_value = True
        with self.assertRaises(worker.WorkerFailure):
            capture.close()
        capture._process.terminate.assert_called_once()
        capture._process.kill.assert_called_once()
        with self.assertRaisesRegex(worker.WorkerFailure, 'unconfirmed'):
            capture.close()
        capture._process.terminate.assert_called_once()
        capture._process.kill.assert_called_once()

    def test_read_triggered_cleanup_exceptions_survive_context_exit(self):
        for operation in ('socket_close', 'join', 'terminate', 'kill'):
            with self.subTest(operation=operation):
                capture = worker.WorkerCapture.__new__(worker.WorkerCapture)
                capture._closed = capture._cleanup_failed = False
                capture._failure = None
                capture._received = True
                capture._last_frame = 0
                capture._channel = Mock()
                capture._process = Mock()
                capture._process.exitcode = 0
                capture._process.is_alive.return_value = operation in ('terminate', 'kill')
                failing = (capture._channel.close if operation == 'socket_close'
                           else getattr(capture._process, operation))
                failing.side_effect = RuntimeError('private exception detail')
                with self.assertRaisesRegex(worker.WorkerFailure, '^Worker shutdown remains unconfirmed$'):
                    capture.read()
                calls = list(capture._process.mock_calls)
                socket_calls = list(capture._channel.mock_calls)
                with self.assertRaisesRegex(worker.WorkerFailure, '^Worker shutdown remains unconfirmed$'):
                    capture.__exit__(None, None, None)
                with self.assertRaisesRegex(worker.WorkerFailure, 'unconfirmed'):
                    capture.close()
                self.assertEqual(capture._process.mock_calls, calls)
                self.assertEqual(capture._channel.mock_calls, socket_calls)
                self.assertTrue(capture._cleanup_failed)

    def test_forced_zero_exit_and_interrupted_join_are_not_clean(self):
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted):
                capture = worker.WorkerCapture.__new__(worker.WorkerCapture)
                capture._closed = capture._cleanup_failed = False
                capture._failure = None
                capture._channel = Mock()
                capture._process = Mock()
                capture._process.exitcode = 0
                if interrupted:
                    capture._process.join.side_effect = KeyboardInterrupt
                    expected = KeyboardInterrupt
                else:
                    capture._process.is_alive.side_effect = [True, False, False]
                    expected = worker.WorkerFailure
                with self.assertRaises(expected):
                    capture.close()
                calls = list(capture._process.mock_calls)
                with self.assertRaisesRegex(worker.WorkerFailure, 'unconfirmed'):
                    capture.__exit__(None, None, None)
                self.assertEqual(capture._process.mock_calls, calls)
                if not interrupted:
                    capture._process.terminate.assert_called_once()
                    capture._process.kill.assert_not_called()

    def test_read_timeout_validation(self):
        with worker.WorkerCapture('n3', factory=partial(fake_factory, mode='idle')) as capture:
            for timeout in (True, -1, 2, float('nan'), float('inf'), None):
                with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                    capture.read(timeout)


if __name__ == '__main__':
    unittest.main()
