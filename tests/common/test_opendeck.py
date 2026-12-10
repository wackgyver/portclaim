import base64
import io
import os
import unittest
from unittest.mock import patch

from client.common import opendeck as deck


TARGET = {'connection_id': '6-1', 'generation': 'a' * 64}


class OpenDeckContractTests(unittest.TestCase):
    def test_app_launch_environment_does_not_disclose_receiver_or_harness_secrets(self):
        with patch.dict(os.environ, {'USB_LOOM_TOKEN': 'private', 'PROVIDER_API_KEY': 'private',
                                    'PI_SESSION_TOKEN': 'private', 'DISPLAY': ':0', 'LC_TIME': 'en_US'}, clear=True):
            self.assertEqual(deck.desktop_environment(), {'DISPLAY': ':0', 'LC_TIME': 'en_US'})

    def test_identity_stable_for_generation_but_not_hub_or_port(self):
        ident = deck.device_id('http://hub.test:27180', TARGET)
        self.assertTrue(ident.startswith('pc-'))
        self.assertEqual(ident, deck.device_id('http://hub.test:27180', dict(TARGET, generation='b' * 64)))
        self.assertNotEqual(ident, deck.device_id('http://other.test:27180', TARGET))
        self.assertNotEqual(ident, deck.device_id('http://hub.test:27180', dict(TARGET, connection_id='6-2')))
        self.assertNotIn('hub.test', ident)

    def test_registration_is_nine_keys_three_dials_no_touch(self):
        payload = deck.registration('pc-test')['payload']
        self.assertEqual((payload['rows'], payload['columns'], payload['encoders']), (3, 3, 3))
        self.assertEqual((payload['touchpoints'], payload['infobars']), (0, 0))
        self.assertIn('Preview', payload['name'])

    def test_all_button_edges_and_dial_edges_ticks(self):
        for prefix, maximum, kind in (('button', 9, 'key'), ('knob', 3, 'encoder')):
            for number in range(1, maximum + 1):
                for state, suffix in ((0, 'Up'), (1, 'Down')):
                    self.assertEqual(deck.input_message('pc-test', {'kind': 'button', 'control': f'{prefix}_{number}', 'state': state}),
                                     {'event': kind + suffix, 'payload': {'device': 'pc-test', 'position': number - 1}})
        for number in range(1, 4):
            for delta in (-1, 1):
                self.assertEqual(deck.input_message('pc-test', {'kind': 'rotate', 'control': f'knob_{number}', 'delta': delta}),
                                 {'event': 'encoderChange', 'payload': {'device': 'pc-test', 'position': number - 1, 'ticks': delta}})
        with self.assertRaises(ValueError):
            deck.input_message('pc-test', {'kind': 'button', 'control': 'button_10', 'state': 1})

    def test_brightness_clear_and_non_display_controls(self):
        self.assertEqual(deck.output_command('pc-test', {'event': 'setBrightness', 'device': 'pc-test', 'brightness': 50}),
                         {'op': 'brightness', 'value': 50})
        for bad in (True, -1, 101, '50'):
            with self.assertRaises(ValueError):
                deck.output_command('pc-test', {'event': 'setBrightness', 'device': 'pc-test', 'brightness': bad})
        self.assertEqual(deck.output_command('pc-test', {'event': 'setImage', 'device': 'pc-test',
                         'controller': None, 'position': None, 'image': None}), {'op': 'clear'})
        for controller, position in (('Encoder', 0), ('Keypad', 6), ('Keypad', 7), ('Keypad', 8)):
            self.assertIsNone(deck.output_command('pc-test', {'event': 'setImage', 'device': 'pc-test',
                              'controller': controller, 'position': position, 'image': 'not decoded'}))
        self.assertIsNone(deck.output_command('other', {'event': 'setBrightness', 'device': 'pc-test', 'brightness': 50}))
        with self.assertRaises(ValueError):
            deck.output_command('pc-test', {'event': 'setImage', 'device': 'pc-test', 'controller': 'Keypad', 'position': True})

    def test_images_are_bounded_rotated_and_black_on_removal(self):
        from PIL import Image
        image = Image.new('RGB', (72, 72), 'black')
        for x in range(36):
            for y in range(36):
                image.putpixel((x, y), (255, 0, 0))
        data = io.BytesIO(); image.save(data, format='PNG')
        uri = 'data:image/png;base64,' + base64.b64encode(data.getvalue()).decode()
        command = deck.output_command('pc-test', {'event': 'setImage', 'device': 'pc-test', 'controller': 'Keypad', 'position': 5, 'image': uri})
        raw = base64.b64decode(command['images']['6'])
        self.assertLessEqual(len(raw), 4096)
        with Image.open(io.BytesIO(raw)) as result:
            self.assertEqual(result.size, (64, 64))
            self.assertGreater(result.getpixel((50, 10))[0], 220)
            self.assertLess(result.getpixel((10, 10))[0], 20)
        with Image.open(io.BytesIO(base64.b64decode(deck.image_jpeg(None)))) as blank:
            self.assertEqual(blank.getpixel((30, 30)), (0, 0, 0))
        for bad in ('file:///etc/passwd', 'https://example.com/icon.png', 'data:image/png;base64,!', 'x' * (deck.MAX_IMAGE + 1)):
            with self.assertRaises(ValueError):
                deck.image_jpeg(bad)
        huge = io.BytesIO(); Image.new('RGB', (1025, 2)).save(huge, format='PNG')
        with self.assertRaises(ValueError):
            deck.image_jpeg('data:image/png;base64,' + base64.b64encode(huge.getvalue()).decode())


if __name__ == '__main__':
    unittest.main()
