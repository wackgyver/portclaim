"""OpenDeck device-provider boundary. No hardware, mapping engine or startup I/O."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import socket
import struct
import threading

from client.common.control_surface import hub_origin
from proto import control_surface as wire

MODEL = 'akp03e_v2'
PLUGIN = 'org.portclaim.device.sdPlugin'
MAX_LOCAL = 8192
MAX_IMAGE = 524288
STATES = {
    'connecting': 'Connecting to OpenDeck — Preview',
    'active': 'Relaying to OpenDeck — Preview; mapping/actions belong to OpenDeck',
    'stopped': 'OpenDeck relay stopped; hub released',
    'error': 'OpenDeck relay failed; inspect hub and plugin before an explicit restart',
    'uncertain': 'OpenDeck relay stopped locally; hub outcome unconfirmed — inspect before restart',
    'busy': 'OpenDeck relay busy; stop the existing session first',
    'unavailable': 'OpenDeck provider unavailable; open OpenDeck with the PortClaim plugin installed',
}


def desktop_environment():
    """Do not hand the receiver's hub token or harness credentials to an app/plugin."""
    allowed = {'HOME', 'USER', 'LOGNAME', 'PATH', 'LANG', 'LANGUAGE', 'TZ',
               'DISPLAY', 'WAYLAND_DISPLAY', 'XAUTHORITY', 'XDG_RUNTIME_DIR',
               'XDG_CURRENT_DESKTOP', 'XDG_SESSION_TYPE', 'DBUS_SESSION_BUS_ADDRESS',
               'XDG_CONFIG_HOME', 'XDG_CACHE_HOME', 'XDG_DATA_HOME', 'XDG_DATA_DIRS',
               'XDG_CONFIG_DIRS', 'PULSE_SERVER'}
    return {key: value for key, value in os.environ.items()
            if key in allowed or key.startswith('LC_')}


def local_address():
    # Linux abstract socket: process lifetime, no stale filesystem socket to remove.
    return '\0portclaim-opendeck-' + str(os.getuid())


def check_peer(sock):
    _, uid, _ = struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if uid != os.getuid():
        raise ValueError('OpenDeck bridge requires the same local user')


def device_id(origin, target):
    target = wire.target(target)
    # Stable by explicitly selected hub/port, not an expiring inventory generation.
    identity = hub_origin(origin) + '\0' + target['connection_id'] + '\0' + MODEL
    return 'pc-' + hashlib.sha256(identity.encode()).hexdigest()[:24]


def registration(identifier):
    return {'event': 'registerDevice', 'payload': {
        'id': identifier, 'name': 'PortClaim AJAZZ AKP03E rev.2 — Preview',
        'rows': 3, 'columns': 3, 'encoders': 3, 'touchpoints': 0, 'infobars': 0, 'type': 0,
    }}


def input_message(identifier, event):
    event = wire.validate_event(MODEL, event)
    encoder = event['control'].startswith('knob_')
    position = int(event['control'].rsplit('_', 1)[1]) - 1
    payload = {'device': identifier, 'position': position}
    if event['kind'] == 'rotate':
        name, payload['ticks'] = 'encoderChange', event['delta']
    else:
        name = ('encoder' if encoder else 'key') + ('Down' if event['state'] else 'Up')
    return {'event': name, 'payload': payload}


def image_jpeg(value):
    """OpenDeck rendered PNG/JPEG -> bounded clockwise-90-degree 64px LCD JPEG."""
    from PIL import Image
    if value is None:
        image = Image.new('RGB', (64, 64))
    else:
        if not isinstance(value, str) or len(value) > MAX_IMAGE:
            raise ValueError('Oversized OpenDeck image')
        header, comma, data = value.partition(',')
        if not comma or header not in ('data:image/png;base64', 'data:image/jpeg;base64'):
            raise ValueError('Only inline PNG/JPEG images are supported')
        raw = base64.b64decode(data, validate=True)
        with Image.open(io.BytesIO(raw)) as source:
            if source.format not in ('PNG', 'JPEG') or not all(1 <= n <= 1024 for n in source.size):
                raise ValueError('Invalid OpenDeck image dimensions/type')
            if getattr(source, 'n_frames', 1) != 1:
                raise ValueError('Animated device images are unsupported')
            source.load()
            rgba = source.convert('RGBA').resize((64, 64), Image.Resampling.LANCZOS)
            image = Image.new('RGB', (64, 64))
            image.paste(rgba, mask=rgba.getchannel('A'))
        image = image.transpose(Image.Transpose.ROTATE_270)
    for quality in (90, 75, 60):
        out = io.BytesIO()
        image.save(out, format='JPEG', quality=quality, optimize=True)
        if len(out.getvalue()) <= 4096:
            return base64.b64encode(out.getvalue()).decode('ascii')
    raise ValueError('OpenDeck LCD JPEG exceeds its bound')


def output_command(identifier, message):
    """Ignore notifications and imagery for controls without LCDs; reject malformed output."""
    if not isinstance(message, dict):
        raise ValueError('Invalid OpenDeck message')
    name = message.get('event')
    if name not in ('setImage', 'setBrightness') or message.get('device') != identifier:
        return None
    if name == 'setBrightness':
        return wire.validate_output({'op': 'brightness', 'value': message.get('brightness')})
    position, controller, image = message.get('position'), message.get('controller'), message.get('image')
    if position is None and controller is None and image is None:
        return {'op': 'clear'}
    if controller == 'Encoder':
        return None  # These three dials have no LCD/touch strip.
    if controller != 'Keypad' or type(position) is not int or not 0 <= position < 9:
        raise ValueError('Invalid OpenDeck LCD position')
    if position >= 6:
        return None  # The bottom three buttons are physical, non-display controls.
    return {'op': 'images', 'images': {str(position + 1): image_jpeg(image)}}


class RelayReceiver:
    """Tk-compatible control handle. Closing this socket stops the one-shot provider lease."""
    def __init__(self, origin, token, target):
        self.request = {'hub': hub_origin(origin), 'token': token, 'target': wire.target(target)}
        self.thread = None
        self.lock = threading.Lock()
        self.sock = None
        self.stopping = threading.Event()
        self.state, self.count = STATES['connecting'], 0

    def start(self):
        if self.thread is not None or self.stopping.is_set():
            raise RuntimeError('Relay is one-shot')
        self.thread = threading.Thread(target=self._run, name='opendeck-control', daemon=True)
        self.thread.start()

    def stop(self):
        self.stopping.set()
        with self.lock:
            if self.sock is not None:
                try:
                    self.sock.shutdown(socket.SHUT_WR)  # Still receive the cleanup receipt.
                except OSError:
                    pass

    def status(self):
        with self.lock:
            return self.state, self.count

    def voice_snapshot(self):
        return ('closed', '')

    def drain(self, limit=100):
        return []  # No event/macro data retained by the receiver UI.

    def _run(self):
        connected, terminal = False, False
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(10)
                with self.lock:
                    self.sock = sock
                if self.stopping.is_set():
                    return
                sock.connect(local_address())
                check_peer(sock)
                connected = True
                raw = json.dumps(self.request).encode() + b'\n'
                if len(raw) > MAX_LOCAL:
                    raise ValueError('Relay request exceeds its bound')
                if self.stopping.is_set():
                    return
                sock.sendall(raw)
                self.request = None  # Do not retain the credential beyond transmission.
                with sock.makefile('rb') as stream:
                    while True:
                        line = stream.readline(1025)
                        if not line or len(line) > 1024:
                            break
                        status = json.loads(line, object_pairs_hook=wire.unique_object)
                        if (not isinstance(status, dict) or set(status) != {'state', 'count'}
                                or status['state'] not in STATES or type(status['count']) is not int
                                or not 0 <= status['count'] < 2**53):
                            raise ValueError('Invalid bridge status')
                        with self.lock:
                            self.state, self.count = STATES[status['state']], status['count']
                        terminal = status['state'] not in ('connecting', 'active')
                        if terminal:
                            break
        except (OSError, ValueError, TypeError, RecursionError):
            pass  # Fixed state below; never log tokens, hostnames or response bodies.
        finally:
            self.request = None
            with self.lock:
                self.sock = None
                if not terminal:
                    self.state = STATES['uncertain' if connected else 'unavailable']
