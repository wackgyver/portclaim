"""Microphone cut/abort tests: synthetic PCM, pipes and players only."""
import os
import socket
import struct
import threading
import time
import unittest
from unittest.mock import MagicMock, Mock, patch
from client.linux import audio
from client.linux.audio_gate import InjectionGate


def packet(seq=1):
    pcm = b'\0\0' * 441
    return struct.pack('<IIIBBH', audio.MAGIC, seq, 44100, 1, 16, len(pcm)) + pcm


class GateTests(unittest.TestCase):
    def test_generation_cannot_resume_after_a_later_cut(self):
        gate = InjectionGate()
        gate.attach()
        first = gate.cut()
        gate.cut()
        with self.assertRaises(RuntimeError):
            gate.resume(first)
        self.assertTrue(gate.snapshot()['blocked'])

    def test_uncertain_player_exit_never_becomes_quiescent(self):
        gate = InjectionGate()
        gate.attach()
        gate.opened()
        gate.cut()
        gate.closed(False)
        self.assertFalse(gate.wait_quiescent(.001))
        with self.assertRaises(RuntimeError):
            gate.resume()
        self.assertTrue(gate.snapshot()['error'])

    def test_reattach_never_erases_cleanup_uncertainty(self):
        gate = InjectionGate()
        gate.attach()
        gate.opened()
        gate.closed(False)
        gate.detach()
        with self.assertRaises(RuntimeError):
            gate.attach()
        self.assertTrue(gate.snapshot()['error'])
        self.assertFalse(gate.snapshot()['quiescent'])

    def serve(self, incoming, player, gate, factory=None):
        sock = MagicMock()
        sock.__enter__.return_value = sock
        sock.recvfrom.side_effect = incoming
        probe = Mock()
        with patch.object(audio, 'INJECTION', gate), patch.object(audio, 'pick_linux_sink', return_value='test-only'), \
             patch.object(audio.socket, 'socket', return_value=sock), \
             patch.object(audio, 'ProbeWriter', return_value=probe), \
             patch.object(audio, 'PulsePaplay', side_effect=factory, return_value=player):
            audio.serve(0, 'test-only')
        return probe

    def test_cut_drops_inflight_and_later_pcm_and_aborts_player_once(self):
        gate = InjectionGate()
        player = Mock(rate=44100)
        calls = iter([1, 2, 3, 4])
        def incoming(_size):
            step = next(calls)
            if step == 2:
                gate.cut()
            if step == 4:
                raise KeyboardInterrupt()
            return packet(step), ('192.0.2.1', 9)
        probe = self.serve(incoming, player, gate)
        player.write.assert_called_once()
        player.close.assert_called_once()
        probe.push.assert_called_once()
        self.assertTrue(gate.snapshot()['blocked'])
        self.assertTrue(gate.snapshot()['quiescent'])

    def test_cut_during_spawn_is_not_false_off_and_never_injects(self):
        gate = InjectionGate()
        player = Mock(rate=44100)
        def create(*args):
            gate.cut()
            self.assertFalse(gate.snapshot()['quiescent'])
            return player
        self.serve([(packet(), ('192.0.2.1', 9)), KeyboardInterrupt()], player, gate, create)
        player.write.assert_not_called()
        player.close.assert_called_once()
        self.assertTrue(gate.snapshot()['quiescent'])

    def test_abort_failure_latches_error_without_second_signal_attempt(self):
        gate = InjectionGate()
        player = Mock(rate=44100)
        player.close.side_effect = OSError('fake shutdown failure')
        calls = iter([1, 2])
        def incoming(_size):
            step = next(calls)
            if step == 2:
                gate.cut()
            return packet(step), ('192.0.2.1', 9)
        self.serve(incoming, player, gate)
        player.close.assert_called_once()
        self.assertFalse(gate.snapshot()['quiescent'])
        self.assertTrue(gate.snapshot()['error'])

    def test_full_native_pipe_write_observes_cut_without_waiting_for_reader(self):
        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, read_fd)
        stream = os.fdopen(write_fd, 'wb', buffering=0)
        self.addCleanup(stream.close)
        os.set_blocking(write_fd, False)
        while True:
            try:
                os.write(write_fd, b'x' * 4096)
            except BlockingIOError:
                break
        player = audio.PulsePaplay.__new__(audio.PulsePaplay)
        player.proc = Mock(stdin=stream)
        player.proc.poll.return_value = None
        gate = InjectionGate()
        errors = []
        def work():
            try:
                player.write(b'fake PCM')
            except Exception as exc:
                errors.append(exc)
        with patch.object(audio, 'INJECTION', gate):
            thread = threading.Thread(target=work, daemon=True)
            thread.start()
            time.sleep(.04)
            gate.cut()
            thread.join(.3)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])


if __name__ == '__main__':
    unittest.main()
