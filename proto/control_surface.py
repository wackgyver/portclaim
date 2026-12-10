"""CS/1 control-surface contract; pure data, no SDK imports or device I/O.

Model facts are derived from the pinned MIT SDK references in SDK_REVISIONS.
These are protocol templates, NOT hardware qualification or activation approval.
Physical inputs, activation semantics and image slots are deliberately separate.
"""
from __future__ import annotations

import base64
import json
import re
import time

SDK_REVISION = 'fc124cb5bc8fe0cd6c72d3f2af80588adc7dcffb'  # Legacy inventory v1 pin.
AKP03E_SDK_REVISION = '5db8e47ec492c7d46bdfb8399ba6d8910f88eb68'
SDK_REVISIONS = {'streamdock': SDK_REVISION, 'ajazz_akp03e': AKP03E_SDK_REVISION}
SESSION_HEADER = 'X-PortClaim-Surface-Session'
LEASE_HEADER = 'X-PortClaim-Surface-Lease'
CONTENT_TYPE = 'application/x-portclaim-control-surface+jsonl'
MAX_LINE = 1024
MAX_PROFILE = 16384
MAX_OUTPUT = 49152  # Whole HTTP body and private command frame, including newline.
OUTPUT_CAPABILITIES = {'akp03e_v2': ['images', 'brightness', 'clear']}
ACTIONS = {'none': 'Unassigned', 'previous': 'Previous track', 'play_pause': 'Play / pause',
           'next': 'Next track', 'mute': 'Mute', 'volume_down': 'Volume down', 'volume_up': 'Volume up'}
WOW_ACTIONS = {**{f'wow.macro.{n}': f'WoW macro screen {n}' for n in range(1, 7)},
               'wow.general': 'WoW General chat', 'wow.party': 'WoW Party chat',
               'wow.whisper': 'WoW open whisper', 'wow.dictate': 'WoW dictation toggle'}
MODELS = {
    'n3': {'sdk': 'streamdock', 'title': 'StreamDock N3 (SDK template)', 'buttons': tuple(range(1, 10)),
           'pulse_buttons': (), 'knobs': 3, 'images': tuple(range(1, 7)), 'touch': False,
           'usb_ids': ((0x6602, 0x1000), (0x6603, 0x1002), (0x6603, 0x1003),
                       (0x6602, 0x1002), (0x6602, 0x1003), (0x6602, 0x2929), (0x1500, 0x3001))},
    'n1': {'sdk': 'streamdock', 'title': 'StreamDock N1 (SDK template)', 'buttons': tuple(range(1, 18)),
           'pulse_buttons': (), 'knobs': 1, 'images': tuple(range(1, 19)), 'touch': False,
           'usb_ids': ((0x6603, 0x1011), (0x6603, 0x1000))},
    'n4pro': {'sdk': 'streamdock', 'title': 'StreamDock N4 Pro (SDK template)',
              'buttons': (1, 2, 3, 4, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15),
              'pulse_buttons': (1, 2, 3, 4), 'knobs': 4,
              'images': (1, 2, 3, 4, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15), 'touch': True,
              'usb_ids': ((0x5548, 0x1008), (0x5548, 0x1023), (0x5548, 0x1021))},
    # Revision-2 USB variant only: do not alias other AKP03 generations or N3.
    'akp03e_v2': {'sdk': 'ajazz_akp03e', 'title': 'AJAZZ AKP03E rev.2 (SDK template)',
                  'buttons': tuple(range(1, 10)), 'pulse_buttons': (), 'knobs': 3,
                  'images': tuple(range(1, 7)), 'touch': False, 'usb_ids': ((0x0300, 0x3002),)},
}


def model_spec(model):
    if not isinstance(model, str) or model not in MODELS:
        raise ValueError('Unsupported control-surface model')
    return MODELS[model]


def model_for_usb(vid, pid):
    if type(vid) is not int or type(pid) is not int:
        return None
    return next((name for name, spec in MODELS.items() if (vid, pid) in spec['usb_ids']), None)


def binding_slots(model):
    spec = model_spec(model)
    slots = {f'button_{n}': f'Key {n}' + (' (activation pulse)' if n in spec['pulse_buttons'] else '')
             for n in spec['buttons']}
    for n in range(1, spec['knobs'] + 1):
        for suffix, title in (('left', 'left'), ('right', 'right'), ('press', 'press')):
            slots[f'knob_{n}.{suffix}'] = f'Knob {n} — {title}'
    if spec['touch']:
        slots.update({'swipe.left': 'Swipe left', 'swipe.right': 'Swipe right'})
    return slots


def default_profile(model='n3'):
    return {'schema': 1, 'model': model, 'bindings': dict.fromkeys(binding_slots(model), 'none')}


def default_wow_profile():
    profile = default_profile('akp03e_v2')
    profile.update(schema=2, wow={'install_root': '', 'character': '', 'macros': [None] * 6,
                                  'general': 'general'})
    for n in range(1, 7):
        profile['bindings'][f'button_{n}'] = f'wow.macro.{n}'
    profile['bindings'].update(button_7='wow.general', button_8='wow.party', button_9='wow.whisper')
    # Never guess which physical dial is the large one.
    return profile


def validate_profile(value):
    if not isinstance(value, dict) or type(value.get('schema')) is not int:
        raise ValueError('Invalid control-surface profile')
    version = value['schema']
    fields = {'schema', 'model', 'bindings'} | ({'wow'} if version == 2 else set())
    if version not in (1, 2) or set(value) != fields:
        raise ValueError('Invalid control-surface profile')
    slots = binding_slots(value['model'])
    bindings = value['bindings']
    allowed = set(ACTIONS) | (set(WOW_ACTIONS) if version == 2 else set())
    if (not isinstance(bindings, dict) or set(bindings) != set(slots)
            or any(not isinstance(a, str) or a not in allowed for a in bindings.values())):
        raise ValueError('Profile bindings must match this model and action allowlist')
    result = {'schema': version, 'model': value['model'], 'bindings': dict(bindings)}
    if version == 2:
        fixed = default_wow_profile()['bindings']
        dials = {f'knob_{n}.press' for n in (1, 2, 3)}
        if (any(action != fixed.get(slot) for slot, action in bindings.items() if slot not in dials)
                or any(bindings.get(slot) not in ('none', 'wow.dictate') for slot in dials)
                or sum(action == 'wow.dictate' for action in bindings.values()) > 1):
            raise ValueError('WoW board has six fixed macro inputs, three chat inputs and one explicit dial press')
        w = value['wow']
        if (value['model'] != 'akp03e_v2' or not isinstance(w, dict)
                or set(w) != {'install_root', 'character', 'macros', 'general'}
                or w['general'] not in ('general', 'say')):
            raise ValueError('Invalid WoW profile')
        for key in ('install_root', 'character'):
            if not isinstance(w[key], str) or len(w[key]) > 2048 or any(ord(c) < 32 for c in w[key]):
                raise ValueError('Invalid WoW location')
        if (type(w['macros']) is not list or len(w['macros']) != 6
                or any(m is not None and (not isinstance(m, str) or not 1 <= len(m) <= 2048
                                         or any(ord(c) < 32 for c in m)) for m in w['macros'])):
            raise ValueError('Invalid WoW macro references')
        result['wow'] = {**w, 'macros': list(w['macros'])}
    return result


def _jpeg64(data):
    """Bounded JPEG header check without a native decoder in the hub process."""
    pos, dimensions = 2, None
    while pos < len(data) - 2:
        if data[pos] != 255:
            return False
        while pos < len(data) and data[pos] == 255:
            pos += 1
        if pos >= len(data):
            return False
        marker = data[pos]; pos += 1
        if marker in (0, 0xD8, 0xD9) or pos + 2 > len(data):
            return False
        length = int.from_bytes(data[pos:pos + 2], 'big')
        if length < 2 or pos + length > len(data) - 2:
            return False
        if marker in (0xC0, 0xC2):
            if dimensions is not None or length < 8 or data[pos + 2] != 8:
                return False
            channels = data[pos + 7]
            dimensions = (int.from_bytes(data[pos + 3:pos + 5], 'big'),
                          int.from_bytes(data[pos + 5:pos + 7], 'big'))
            if channels not in (1, 3) or length != 8 + 3 * channels or dimensions != (64, 64):
                return False
        if marker == 0xDA:
            return dimensions == (64, 64) and pos + length < len(data) - 2
        pos += length
    return False


def validate_images(value):
    """At most six bounded JPEG thumbnails; no remote paths or arbitrary packets."""
    if not isinstance(value, dict) or len(value) > 6:
        raise ValueError('Invalid display images')
    result = {}
    for key, encoded in value.items():
        if key not in tuple(str(n) for n in range(1, 7)) or not isinstance(encoded, str) or len(encoded) > 5464:
            raise ValueError('Invalid image slot or size')
        try:
            data = base64.b64decode(encoded, validate=True)
        except (ValueError, TypeError):
            raise ValueError('Invalid image encoding') from None
        if not 4 <= len(data) <= 4096 or not data.startswith(b'\xff\xd8') or not data.endswith(b'\xff\xd9'):
            raise ValueError('Display image must be a bounded JPEG')
        if not _jpeg64(data):
            raise ValueError('Display image must have a valid 64x64 JPEG header')
        result[key] = encoded
    return result


def validate_output(value):
    """Typed volatile display operations only; never raw packets or device paths."""
    if not isinstance(value, dict):
        raise ValueError('Invalid surface output command')
    op = value.get('op')
    if op == 'images' and set(value) == {'op', 'images'}:
        return {'op': op, 'images': validate_images(value['images'])}
    if (op == 'brightness' and set(value) == {'op', 'value'}
            and type(value['value']) is int and 0 <= value['value'] <= 100):
        return {'op': op, 'value': value['value']}
    if op == 'clear' and set(value) == {'op'}:
        return {'op': op}
    raise ValueError('Unsupported or malformed surface output command')


def secret(value):
    if not isinstance(value, str) or re.fullmatch(r'[0-9a-f]{64}', value) is None:
        raise ValueError('Invalid surface session/lease/generation')
    return value


def target(value):
    if (not isinstance(value, dict) or set(value) != {'connection_id', 'generation'}
            or not isinstance(value['connection_id'], str) or len(value['connection_id']) > 128
            or re.fullmatch(r'[0-9]+-[0-9]+(?:\.[0-9]+)*', value['connection_id']) is None):
        raise ValueError('Select an exact current USB connection')
    secret(value['generation'])
    return dict(value)


def validate_event(model, value):
    spec = model_spec(model)
    if not isinstance(value, dict) or not isinstance(value.get('control'), str):
        raise ValueError('Invalid control event')
    kind, control = value.get('kind'), value['control']
    buttons = {f'button_{n}' for n in spec['buttons']}
    pulses = {f'button_{n}' for n in spec['pulse_buttons']}
    knobs = {f'knob_{n}' for n in range(1, spec['knobs'] + 1)}
    if kind == 'button':
        valid = (set(value) == {'kind', 'control', 'state'} and control in (buttons - pulses) | knobs
                 and type(value['state']) is int and value['state'] in (0, 1))
    elif kind == 'pulse':
        valid = set(value) == {'kind', 'control'} and control in pulses
    elif kind == 'rotate':
        valid = (set(value) == {'kind', 'control', 'delta'} and control in knobs
                 and type(value['delta']) is int and value['delta'] in (-1, 1))
    elif kind == 'swipe':
        valid = (set(value) == {'kind', 'control', 'direction'} and spec['touch'] and control == 'touch'
                 and value['direction'] in ('left', 'right'))
    elif kind == 'touch':
        # Raw SDK touch coordinates: observer only; not desktop/pixel coordinates.
        valid = (set(value) == {'kind', 'control', 'x', 'y'} and spec['touch'] and control == 'touch'
                 and all(type(value[n]) is int and 0 <= value[n] <= 65535 for n in ('x', 'y')))
    else:
        valid = False
    if not valid:
        raise ValueError('Event does not match the selected model')
    return dict(value)


def encode(model, sequence, sent_ms, event=None):
    model_spec(model)
    if (type(sequence) is not int or not 1 <= sequence < 2**53
            or type(sent_ms) is not int or not 0 <= sent_ms < 2**53):
        raise ValueError('Invalid surface frame sequence/time')
    event = None if event is None else validate_event(model, event)
    return (json.dumps({'schema': 1, 'model': model, 'seq': sequence, 'sent_ms': sent_ms, 'event': event},
                       separators=(',', ':')) + '\n').encode('ascii')


def unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError('Duplicate JSON field')
        value[key] = item
    return value


class Guard:
    def __init__(self, model, clock=time.monotonic):
        model_spec(model)
        self.model, self.clock = model, clock
        self.sequence = 0
        self.offset = self.last_sent = None

    def accept(self, raw):
        if type(raw) is not bytes or not raw.endswith(b'\n') or len(raw) > MAX_LINE:
            raise ValueError('Invalid surface framing')
        try:
            value = json.loads(raw, object_pairs_hook=unique_object)
            if (not isinstance(value, dict) or set(value) != {'schema', 'model', 'seq', 'sent_ms', 'event'}
                    or type(value['schema']) is not int or value['schema'] != 1 or value['model'] != self.model):
                raise ValueError('Invalid surface frame fields/model')
            encode(value['model'], value['seq'], value['sent_ms'], value['event'])
            if value['seq'] != self.sequence + 1:
                raise ValueError('Surface sequence discontinuity')
            now = int(self.clock() * 1000)
            if not self.sequence:
                if value['event'] is not None:
                    raise ValueError('First surface frame must be a heartbeat')
                self.offset = now - value['sent_ms']
            elif (value['sent_ms'] < self.last_sent
                  or not -500 <= now - (value['sent_ms'] + self.offset) <= 1000):
                raise ValueError('Stale surface stream; restart explicitly')
            self.sequence, self.last_sent = value['seq'], value['sent_ms']
            return value['event']
        except (RecursionError, UnicodeError, TypeError, KeyError) as exc:
            raise ValueError('Invalid surface frame') from None


class ActionRouter:
    """Local receiver profile only; never accepts remote action names or commands."""
    def __init__(self, profile):
        self.profile = validate_profile(profile)
        self.held = set()

    def accept(self, event):
        event = validate_event(self.profile['model'], event)
        control, kind = event['control'], event['kind']
        if kind == 'button':
            if event['state'] == 0:
                self.held.discard(control)
                return None
            if control in self.held:
                return None
            self.held.add(control)
            slot = control + '.press' if control.startswith('knob_') else control
        elif kind == 'pulse':
            slot = control
        elif kind == 'rotate':
            slot = control + ('.left' if event['delta'] < 0 else '.right')
        elif kind == 'swipe':
            slot = 'swipe.' + event['direction']
        else:
            return None  # Touch points cannot cause desktop input in this version.
        action = self.profile['bindings'][slot]
        return None if action == 'none' else action
