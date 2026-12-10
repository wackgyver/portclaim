"""CS/1 pure-data regressions; no SDK, receiver or hardware imports."""
import json
import unittest

from proto import control_surface as wire


class ModelProfileTests(unittest.TestCase):
    def test_sdk_input_maps_not_key_count_or_image_count(self):
        self.assertEqual(wire.MODELS['n1']['buttons'], tuple(range(1, 18)))
        self.assertEqual(wire.MODELS['n1']['images'], tuple(range(1, 19)))
        self.assertEqual(wire.MODELS['n3']['buttons'], tuple(range(1, 10)))
        self.assertEqual(wire.MODELS['n3']['images'], tuple(range(1, 7)))
        self.assertNotIn(5, wire.MODELS['n4pro']['buttons'])
        self.assertEqual(wire.MODELS['n4pro']['pulse_buttons'], (1, 2, 3, 4))
        for model, knobs in (('n1', 1), ('n3', 3), ('n4pro', 4)):
            self.assertEqual(wire.MODELS[model]['knobs'], knobs)

    def test_akp03e_v2_is_not_an_n3_or_other_oem_alias(self):
        spec = wire.model_spec('akp03e_v2')
        self.assertEqual(spec['buttons'], tuple(range(1, 10)))
        self.assertEqual(spec['images'], tuple(range(1, 7)))
        self.assertEqual(spec['knobs'], 3)
        self.assertFalse(spec['touch'])
        self.assertEqual(spec['sdk'], 'ajazz_akp03e')
        self.assertEqual(wire.SDK_REVISIONS[spec['sdk']], wire.AKP03E_SDK_REVISION)
        self.assertEqual(wire.model_for_usb(0x0300, 0x3002), 'akp03e_v2')
        for pid in (0x1001, 0x1002, 0x1003, 0x3003):
            self.assertIsNone(wire.model_for_usb(0x0300, pid))
        self.assertEqual(wire.model_for_usb(0x6603, 0x1002), 'n3')
        # Identical control counts do not permit mixing model-tagged streams.
        with self.assertRaises(ValueError):
            wire.Guard('akp03e_v2').accept(wire.encode('n3', 1, 0))

    def test_all_none_defaults_are_model_complete_and_independent(self):
        for model in wire.MODELS:
            profile = wire.default_profile(model)
            self.assertEqual(set(profile['bindings']), set(wire.binding_slots(model)))
            self.assertEqual(set(profile['bindings'].values()), {'none'})
            copy = wire.validate_profile(profile)
            copy['bindings']['button_1'] = 'mute'
            self.assertEqual(profile['bindings']['button_1'], 'none')
            self.assertEqual(wire.default_profile(model)['bindings']['button_1'], 'none')

    def test_strict_profile_schema_model_slots_and_action_allowlist(self):
        for field, value in (('schema', True), ('schema', 1.0), ('schema', 2), ('model', 'N3'),
                             ('model', []), ('bindings', {})):
            profile = wire.default_profile()
            profile[field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                wire.validate_profile(profile)
        for action in ('shell:echo hi', 'ctrl+c', True, None):
            profile = wire.default_profile()
            profile['bindings']['button_1'] = action
            with self.assertRaises(ValueError):
                wire.validate_profile(profile)
        profile = wire.default_profile()
        profile['extra'] = 1
        with self.assertRaises(ValueError):
            wire.validate_profile(profile)

    def test_event_booleans_unknown_fields_and_model_mismatch(self):
        cases = [('n3', {'kind': 'button', 'control': 'button_1', 'state': True}),
                 ('n3', {'kind': 'rotate', 'control': 'knob_1', 'delta': True}),
                 ('n4pro', {'kind': 'touch', 'control': 'touch', 'x': False, 'y': 2}),
                 ('n3', {'kind': 'button', 'control': 'button_1', 'state': 1, 'action': 'mute'}),
                 ('n4pro', {'kind': 'button', 'control': 'button_1', 'state': 0}),
                 ('n3', {'kind': 'pulse', 'control': 'button_1'}),
                 ('n1', {'kind': 'rotate', 'control': 'knob_2', 'delta': 1}),
                 ('n3', {'kind': 'swipe', 'control': 'touch', 'direction': 'left'})]
        for model, event in cases:
            with self.subTest(model=model, event=event), self.assertRaises(ValueError):
                wire.validate_event(model, event)


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.now = 10.0
        self.guard = wire.Guard('n3', clock=lambda: self.now)
        self.event = {'kind': 'button', 'control': 'button_1', 'state': 1}

    def start(self):
        self.assertIsNone(self.guard.accept(wire.encode('n3', 1, 5000)))

    def test_initial_heartbeat_and_monotonic_offset(self):
        with self.assertRaises(ValueError):
            self.guard.accept(wire.encode('n3', 1, 5000, self.event))
        self.start()
        self.now += .1
        self.assertEqual(self.guard.accept(wire.encode('n3', 2, 5100, self.event)), self.event)
        self.assertIsNone(self.guard.accept(wire.encode('n3', 3, 5100)))

    def test_strict_fields_booleans_schema_and_model(self):
        template = json.loads(wire.encode('n3', 1, 5000))
        for field, value in (('schema', True), ('schema', 1.0), ('schema', 2), ('model', 'n1'),
                             ('model', None), ('seq', True), ('seq', 1.0), ('seq', 0),
                             ('seq', 2**53), ('sent_ms', True), ('sent_ms', -1),
                             ('sent_ms', 2**53), ('sent_ms', float('nan'))):
            frame = dict(template, **{field: value})
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                self.guard.accept((json.dumps(frame) + '\n').encode())
        for frame in ({}, dict(template, extra=1), [], None):
            with self.assertRaises(ValueError):
                self.guard.accept((json.dumps(frame) + '\n').encode())
        self.assertEqual(self.guard.sequence, 0)

    def test_duplicate_fields_json_size_and_framing(self):
        raw = wire.encode('n3', 1, 5000)
        cases = [raw.replace(b'"schema":1', b'"schema":1,"schema":1'),
                 raw[:-1], raw + raw, raw.decode(), bytearray(raw), b'\xff\n',
                 b' ' * wire.MAX_LINE + raw, b'{\n', b'null\n', b'[]\n']
        for frame in cases:
            with self.subTest(frame=repr(frame)[:80]), self.assertRaises(ValueError):
                self.guard.accept(frame)
        self.start()
        nested = wire.encode('n3', 2, 5000, self.event).replace(b'"state":1', b'"state":1,"state":0')
        with self.assertRaises(ValueError):
            self.guard.accept(nested)

    def test_duplicate_skipped_and_reordered_sequence(self):
        self.start()
        for sequence in (1, 3, 4):
            with self.subTest(sequence=sequence), self.assertRaises(ValueError):
                self.guard.accept(wire.encode('n3', sequence, 5000))
        self.assertEqual(self.guard.sequence, 1)
        self.guard.accept(wire.encode('n3', 2, 5000))
        with self.assertRaises(ValueError):
            self.guard.accept(wire.encode('n3', 1, 5000))

    def test_stale_future_and_regressing_time_rejected(self):
        self.start()
        for sent in (4999, 5501):
            with self.subTest(sent=sent), self.assertRaises(ValueError):
                self.guard.accept(wire.encode('n3', 2, sent))
        self.now = 11.001
        with self.assertRaises(ValueError):
            self.guard.accept(wire.encode('n3', 2, 5000))
        self.assertEqual(self.guard.sequence, 1)


class ActionRouterTests(unittest.TestCase):
    def test_rising_edges_and_release_rearm(self):
        profile = wire.default_profile('n3')
        profile['bindings']['button_7'] = 'play_pause'
        router = wire.ActionRouter(profile)
        down = {'kind': 'button', 'control': 'button_7', 'state': 1}
        up = dict(down, state=0)
        self.assertIsNone(router.accept(up))
        self.assertEqual(router.accept(down), 'play_pause')
        self.assertIsNone(router.accept(down))
        self.assertIsNone(router.accept(up))
        self.assertEqual(router.accept(down), 'play_pause')

    def test_pulses_repeat_without_synthetic_release(self):
        profile = wire.default_profile('n4pro')
        profile['bindings']['button_1'] = 'next'
        router = wire.ActionRouter(profile)
        pulse = {'kind': 'pulse', 'control': 'button_1'}
        self.assertEqual(router.accept(pulse), 'next')
        self.assertEqual(router.accept(pulse), 'next')
        self.assertFalse(router.held)

    def test_knob_mapping_press_edges_swipe_and_touch_observer(self):
        profile = wire.default_profile('n4pro')
        profile['bindings'].update({'knob_4.left': 'volume_down', 'knob_4.right': 'volume_up',
                                    'knob_4.press': 'mute', 'swipe.left': 'previous', 'swipe.right': 'next'})
        router = wire.ActionRouter(profile)
        for delta, action in ((-1, 'volume_down'), (1, 'volume_up')):
            for _ in range(2):
                self.assertEqual(router.accept({'kind': 'rotate', 'control': 'knob_4', 'delta': delta}), action)
        down = {'kind': 'button', 'control': 'knob_4', 'state': 1}
        self.assertEqual(router.accept(down), 'mute')
        self.assertIsNone(router.accept(down))
        self.assertIsNone(router.accept(dict(down, state=0)))
        self.assertEqual(router.accept(down), 'mute')
        for direction, action in (('left', 'previous'), ('right', 'next')):
            self.assertEqual(router.accept({'kind': 'swipe', 'control': 'touch', 'direction': direction}), action)
        self.assertIsNone(router.accept({'kind': 'touch', 'control': 'touch', 'x': 1, 'y': 2}))

    def test_none_defaults_never_dispatch(self):
        for model, spec in wire.MODELS.items():
            router = wire.ActionRouter(wire.default_profile(model))
            for key in spec['buttons']:
                event = {'kind': 'pulse', 'control': f'button_{key}'} if key in spec['pulse_buttons'] else {
                    'kind': 'button', 'control': f'button_{key}', 'state': 1}
                self.assertIsNone(router.accept(event))
            for knob in range(1, spec['knobs'] + 1):
                for delta in (-1, 1):
                    self.assertIsNone(router.accept({'kind': 'rotate', 'control': f'knob_{knob}', 'delta': delta}))
                self.assertIsNone(router.accept({'kind': 'button', 'control': f'knob_{knob}', 'state': 1}))


if __name__ == '__main__':
    unittest.main()
