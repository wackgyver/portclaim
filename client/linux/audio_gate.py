"""Receiver-owned microphone injection gate; never changes desktop audio defaults."""
from __future__ import annotations
import threading
import time


class InjectionGate:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.Lock()
        self.blocked = threading.Event()
        self.idle = threading.Event()
        self.idle.set()
        self.owned = False
        self.quiescent = True
        self.error = False
        self.generation = 0
        self.last_frame = 0.0

    def attach(self):
        with self.lock:
            if self.owned or self.error or not self.quiescent:
                raise RuntimeError('Microphone injector owned or previous cleanup unconfirmed')
            self.owned = True
            self.quiescent = True
            self.error = False
            self.idle.set()

    def detach(self):
        with self.lock:
            self.owned = False
            self.last_frame = 0.0

    def cut(self):
        self.blocked.set()  # First, prevent new writes; worker then aborts paplay.
        with self.lock:
            self.generation += 1
            self.last_frame = 0.0
            return self.generation

    def resume(self, generation=None):
        with self.lock:
            if (not self.owned or self.error or not self.quiescent or
                    generation is not None and generation != self.generation):
                raise RuntimeError('Microphone injector not ready')
            self.generation += 1
            self.last_frame = 0.0
            self.blocked.clear()

    def opened(self):
        with self.lock:
            self.quiescent = False
            self.idle.clear()

    def closed(self, confirmed=True):
        with self.lock:
            self.quiescent = bool(confirmed)
            self.error = not confirmed
            self.last_frame = 0.0
            if confirmed:
                self.idle.set()

    def wait_quiescent(self, timeout=1.2):
        return self.idle.wait(timeout) and self.snapshot()['quiescent']

    def forwarded(self):
        with self.lock:
            if not self.blocked.is_set():
                self.last_frame = self.clock()

    def snapshot(self):
        with self.lock:
            return {'owned': self.owned, 'blocked': self.blocked.is_set(),
                    'quiescent': self.quiescent, 'error': self.error,
                    'generation': self.generation,
                    'live': bool(self.last_frame and self.clock() - self.last_frame < .75)}


INJECTION = InjectionGate()
