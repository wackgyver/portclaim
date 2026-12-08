"""Media framing, platform sink and lifecycle tests without real injection."""
import io
import json
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from proto import minikey_media as wire
from client.common.minikey import MiniKeyClient
from client.common import minikey_receiver as receiver

TARGET={'connection_id':'6-1','generation':'a'*64}


class WireTests(unittest.TestCase):
    def test_only_six_named_media_actions(self):
        self.assertEqual(wire.MEDIA_KEYS,{164:'play_pause',165:'previous',163:'next',113:'mute',114:'volume_down',115:'volume_up'})
        for action in ('C',46,'shell:rm',{},True):
            with self.assertRaises(ValueError):wire.encode(1,1,action)
    def test_rising_edges_ignore_repeats_and_initial_held_controls(self):
        f=wire.TapFilter({('a',164)})
        self.assertIsNone(f.event('a',164,1));self.assertIsNone(f.event('a',164,2))
        self.assertIsNone(f.event('a',164,0));self.assertEqual(f.event('a',164,1),'play_pause')
        self.assertIsNone(f.event('a',164,1));self.assertIsNone(f.event('a',46,1))
        self.assertEqual(f.event('b',115,1),'volume_up')
    def test_ordered_stream_and_no_duplicate_replay(self):
        now=[0.0];g=wire.Guard(lambda:now[0])
        self.assertIsNone(g.accept(wire.encode(1,1000)))
        now[0]=.1;self.assertEqual(g.accept(wire.encode(2,1100,'mute')),'mute')
        for raw in (wire.encode(2,1100,'mute'),wire.encode(4,1200,'mute')):
            with self.assertRaises(ValueError):g.accept(raw)
    def test_first_frame_must_be_heartbeat_and_stale_catchup_rejected(self):
        with self.assertRaises(ValueError):wire.Guard().accept(wire.encode(1,1,'mute'))
        now=[0.0];g=wire.Guard(lambda:now[0]);g.accept(wire.encode(1,1000));now[0]=2
        with self.assertRaises(ValueError):g.accept(wire.encode(2,1100,'mute'))
    def test_strict_framing_types_and_no_duplicate_fields(self):
        for raw in (b'{}\n',b'{"seq":1,"seq":1,"sent_ms":0,"action":null}\n',
                    b'x'*257,b'{"seq":true,"sent_ms":0,"action":null}\n',
                    b'{"seq":1,"sent_ms":NaN,"action":null}\n',wire.encode(1,1)[:-1]):
            with self.subTest(raw=raw[:30]),self.assertRaises(ValueError):wire.Guard().accept(raw)
    def test_target_and_session_are_not_paths_or_freeform_values(self):
        for value in ('../x','/dev/input/event0','6-1:1.0','x'*200):
            with self.assertRaises(ValueError):wire.target({**TARGET,'connection_id':value})
        for value in ('a'*63,'A'*64,None,True):
            with self.assertRaises(ValueError):wire.secret(value)
    def test_partial_line_timeout_and_length(self):
        stop=threading.Event();clock=[0]
        stream=Mock()
        def read(_):clock[0]+=1.1;return b'x'
        stream.read1.side_effect=read
        with self.assertRaises(ValueError):list(receiver.frames(stream,stop,lambda:clock[0]))
        with self.assertRaises(ValueError):list(receiver.frames(io.BytesIO(b'x'*300+b'\n'),stop))


class ReceiverTests(unittest.TestCase):
    def make(self):
        c=MiniKeyClient('http://hub.test','test-token')
        sink=Mock();r=receiver.Receiver(c,TARGET,sink_factory=lambda:sink)
        r.client=Mock();r.client.claim.return_value='b'*64
        return r,sink
    def test_constructor_is_inert(self):
        factory=Mock();r=receiver.Receiver(MiniKeyClient('http://hub.test','test-token'),TARGET,sink_factory=factory)
        self.assertEqual(r.status(),('idle',0));factory.assert_not_called()
    def test_stream_injects_one_tap_never_reconnects_and_closes(self):
        r,sink=self.make();now=int(time.monotonic()*1000)
        r.client.stream.return_value=io.BytesIO(wire.encode(1,now)+wire.encode(2,now,'play_pause'))
        r._run()
        sink.tap.assert_called_once_with('play_pause');sink.close.assert_called_once()
        r.client.claim.assert_called_once();r.client.release.assert_called_once_with('b'*64)
        self.assertEqual(r.status()[1],1)
    def test_duplicate_stream_frame_is_not_injected_twice(self):
        r,sink=self.make();now=int(time.monotonic()*1000)
        raw=wire.encode(1,now)+wire.encode(2,now,'mute')*2
        r.client.stream.return_value=io.BytesIO(raw);r._run()
        sink.tap.assert_called_once_with('mute');self.assertIn('error',r.status()[0])
    def test_stop_never_masks_cleanup_failure(self):
        r,sink=self.make();sink.close.side_effect=OSError('synthetic')
        def claim(_):r.stop();return 'b'*64
        r.client.claim.side_effect=claim;r._run()
        self.assertTrue(r.cleanup_failed);self.assertIn('cleanup failed',r.status()[0])
    def test_shutdown_drain_does_not_wait_for_network_and_prevents_late_injection(self):
        r,sink=self.make();entered=threading.Event();go=threading.Event()
        def claim(_):entered.set();self.assertTrue(go.wait(2));return 'b'*64
        r.client.claim.side_effect=claim;r.start();self.assertTrue(entered.wait(1))
        try:
            self.assertTrue(receiver.shutdown_all(.2));sink.close.assert_called_once()
            sink.tap.assert_not_called()
        finally:go.set();r.thread.join(2)
        self.assertFalse(r.thread.is_alive());sink.close.assert_called_once()
        r.client.stream.assert_not_called()
    def test_failed_closed_window_receiver_remains_visible_to_quit_barrier(self):
        r,sink=self.make();sink.close.side_effect=OSError('synthetic')
        def claim(_):r.stop();return 'b'*64
        r.client.claim.side_effect=claim;r.start();r.thread.join(2)
        try:
            self.assertFalse(r.thread.is_alive());self.assertIn(r,receiver._ACTIVE)
            self.assertFalse(receiver.shutdown_all(.2))
        finally:
            with receiver._ACTIVE_LOCK:receiver._ACTIVE.discard(r)

    def test_shutdown_timeout_is_not_reported_as_clean(self):
        r,sink=self.make();r.inject_lock.acquire()
        try:self.assertFalse(r._close_local(0))
        finally:r.inject_lock.release()
        self.assertIn('did not drain',r.status()[0])
    def test_native_sink_not_opened_when_stopped_before_start(self):
        r,sink=self.make();r.stop();r._run()
        sink.tap.assert_not_called();sink.close.assert_not_called();r.client.claim.assert_not_called()


class SinkTests(unittest.TestCase):
    def test_linux_capabilities_and_tap_are_media_only(self):
        from client.linux.minikey import Sink
        device=Mock();factory=Mock(return_value=device)
        with patch.dict('sys.modules',{'evdev':SimpleNamespace(UInput=factory)}):sink=Sink()
        self.assertEqual(set(factory.call_args.args[0][1]),set(wire.MEDIA_KEYS))
        sink.tap('mute')
        self.assertEqual([c.args for c in device.write.call_args_list],[(1,113,1),(1,113,0)])
        with self.assertRaises(KeyError):sink.tap('C')
        sink.close();device.close.assert_called_once()
    def test_linux_keyup_attempted_after_keydown_failure(self):
        from client.linux.minikey import Sink
        device=Mock();device.write.side_effect=[OSError('down'),None]
        with patch.dict('sys.modules',{'evdev':SimpleNamespace(UInput=Mock(return_value=device))}):sink=Sink()
        with self.assertRaises(OSError):sink.tap('volume_up')
        self.assertEqual(device.write.call_args.args,(1,115,0))
    def test_windows_batch_and_partial_send_are_checked(self):
        from client.windows import minikey
        send=Mock(return_value=2)
        with patch.object(minikey.ctypes,'windll',SimpleNamespace(user32=SimpleNamespace(SendInput=send)),create=True):sink=minikey.Sink()
        sink.tap('play_pause')
        count,events,size=send.call_args.args
        self.assertEqual(count,2);self.assertEqual(events[0].union.ki.wVk,0xB3)
        self.assertEqual([events[i].union.ki.dwFlags for i in (0,1)],[1,3])
        self.assertEqual(sink.pending,set())
        send.side_effect=[1,1]
        with self.assertRaises(OSError):sink.tap('mute')
        self.assertEqual(send.call_args.args[0],1)
        send.side_effect=None;send.return_value=1;sink.close()
        self.assertEqual(sink.pending,set())
        with self.assertRaises(KeyError):sink.tap('C')


if __name__=='__main__':unittest.main()
