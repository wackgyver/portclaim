"""Dedicated media-only uinput sink; lazy dependency and device creation."""
from proto.minikey_media import MEDIA_KEYS


class Sink:
    def __init__(self):
        from evdev import UInput
        self.keys={action:code for code,action in MEDIA_KEYS.items()}
        self.device=UInput({1:list(MEDIA_KEYS)},name='PortClaim Media Keys')

    def tap(self, action):
        code=self.keys[action]  # Strict allowlist, never a supplied raw key code.
        try:
            self.device.write(1,code,1)
            self.device.syn()
        finally:
            self.device.write(1,code,0)
            self.device.syn()

    def close(self):
        try:
            for code in MEDIA_KEYS:
                self.device.write(1,code,0)
            self.device.syn()
        finally:
            self.device.close()
