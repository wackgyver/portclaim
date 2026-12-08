"""Media-only SendInput sink. No registry, drag-threshold or keybinding changes."""
import ctypes
from ctypes import wintypes
from client.windows.input import INPUT

KEYS={'play_pause':0xB3,'previous':0xB1,'next':0xB0,
      'mute':0xAD,'volume_down':0xAE,'volume_up':0xAF}


class Sink:
    def __init__(self):
        self.send=ctypes.windll.user32.SendInput
        self.send.argtypes=[wintypes.UINT,ctypes.POINTER(INPUT),ctypes.c_int]
        self.send.restype=wintypes.UINT
        self.pending=set()

    def _key(self, code, up):
        event=INPUT();event.type=1
        event.union.ki.wVk=code
        event.union.ki.dwFlags=1 | (2 if up else 0)
        if self.send(1,ctypes.byref(event),ctypes.sizeof(INPUT))!=1:
            raise OSError('SendInput rejected the media key')

    def tap(self, action):
        code=KEYS[action]
        events=(INPUT*2)()
        for index in range(2):
            events[index].type=1
            events[index].union.ki.wVk=code
            events[index].union.ki.dwFlags=1 | (2 if index else 0)
        self.pending.add(code)
        # Insert down/up as one OS batch. If partially accepted, release explicitly.
        if self.send(2,events,ctypes.sizeof(INPUT))!=2:
            self._key(code,True)
            self.pending.discard(code)
            raise OSError('SendInput did not accept a complete media tap')
        self.pending.discard(code)

    def close(self):
        for code in tuple(self.pending):
            self._key(code,True)
            self.pending.discard(code)
