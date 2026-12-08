"""MK/1: bounded, ordered media taps over an authenticated HTTP connection.

No arbitrary key codes, text, shell actions, UDP listener, or import-time I/O.
A new stream starts with a heartbeat; it never replays a previous connection.
"""
from __future__ import annotations

import json
import re
import time

SESSION_HEADER = 'X-PortClaim-Minikey-Session'
LEASE_HEADER = 'X-PortClaim-Minikey-Lease'
CONTENT_TYPE = 'application/x-portclaim-media+jsonl'
MAX_LINE = 256
MEDIA_KEYS = {164: 'play_pause', 165: 'previous', 163: 'next',
              113: 'mute', 114: 'volume_down', 115: 'volume_up'}
ACTIONS = frozenset(MEDIA_KEYS.values())


def secret(value):
    if not isinstance(value, str) or re.fullmatch(r'[0-9a-f]{64}', value) is None:
        raise ValueError('Invalid session/lease identifier')
    return value


def target(value):
    if (not isinstance(value, dict) or set(value) != {'connection_id', 'generation'}
            or not isinstance(value['connection_id'], str)
            or re.fullmatch(r'[0-9]+-[0-9]+(?:\.[0-9]+)*', value['connection_id']) is None
            or len(value['connection_id']) > 128):
        raise ValueError('Select an exact current USB connection')
    secret(value['generation'])
    return dict(value)


def encode(sequence, sent_ms, action=None):
    if (type(sequence) is not int or not 1 <= sequence < 2**53
            or type(sent_ms) is not int or not 0 <= sent_ms < 2**53
            or (action is not None and (not isinstance(action, str) or action not in ACTIONS))):
        raise ValueError('Invalid media frame')
    return (json.dumps({'seq': sequence, 'sent_ms': sent_ms, 'action': action},
                       separators=(',', ':'))+'\n').encode('ascii')


class Guard:
    """Reject duplicate/gap/reordered frames, malformed data and delayed catch-up."""
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.sequence = 0
        self.last_sent = None
        self.offset = None

    def accept(self, raw):
        if type(raw) is not bytes or not raw.endswith(b'\n') or len(raw) > MAX_LINE:
            raise ValueError('Invalid media framing')
        def pairs(items):
            obj = {}
            for key, val in items:
                if key in obj:
                    raise ValueError('Duplicate media field')
                obj[key] = val
            return obj
        value = json.loads(raw, object_pairs_hook=pairs)
        if not isinstance(value, dict) or set(value) != {'seq', 'sent_ms', 'action'}:
            raise ValueError('Invalid media fields')
        encode(value['seq'], value['sent_ms'], value['action'])
        if value['seq'] != self.sequence+1:
            raise ValueError('Media sequence discontinuity')
        now = int(self.clock()*1000)
        if self.sequence == 0:
            if value['action'] is not None:
                raise ValueError('First media frame must be a heartbeat')
            self.offset = now-value['sent_ms']
        elif (value['sent_ms'] < self.last_sent
              or not -500 <= now-(value['sent_ms']+self.offset) <= 1000):
            raise ValueError('Stale media stream; reconnect explicitly')
        self.sequence = value['seq']
        self.last_sent = value['sent_ms']
        return value['action']


class TapFilter:
    """Only fresh rising edges. Held/repeat keys never become repeated toggles."""
    def __init__(self, held=()):
        self.held = set(held)

    def event(self, node, code, value):
        key = (node, code)
        if value == 0:
            self.held.discard(key)
        elif value == 1 and key not in self.held:
            self.held.add(key)
            return MEDIA_KEYS.get(code)
        return None
