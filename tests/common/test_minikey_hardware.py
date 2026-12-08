"""Descriptor/IL-grounded fixtures. No USB access or claim of hardware writes."""
import hashlib
import unittest

from proto.minikey import (
    CONFIG_REPORT_DESCRIPTOR, CONFIG_REPORT_SHA256, USB_DESCRIPTOR_SHA256,
    MiniKeyError, button1_canary, configuration_contract, default_profile,
    report3_buffers,
)

# Cached sysfs descriptors read from the selected MINI on 2026-12-08.
USB_DESCRIPTOR = bytes.fromhex(
    "12011001000000088911908800000000000109026d00040100a032"
    "0904000001030101000921110100012240000705810340000a"
    "0904010001030000000921000100012224000705020340000a"
    "0904020001030000000921000100012256000705830304000a"
    "0904030001030102000921100100012234000705820304000a"
)
# Independently literal fixture from one standard GET_DESCRIPTOR read (36 bytes).
REPORT_DESCRIPTOR = bytes.fromhex(
    "06 00 ff 09 01 a1 01 85 03 09 02 15 00 26 00 ff 75 08 95 40 81 06 "
    "09 02 15 00 26 00 ff 75 08 95 40 91 06 c0"
)


class ConfigurationContractTests(unittest.TestCase):
    def test_literal_evidence_hashes(self):
        self.assertEqual(hashlib.sha256(USB_DESCRIPTOR).hexdigest(), USB_DESCRIPTOR_SHA256)
        self.assertEqual(hashlib.sha256(REPORT_DESCRIPTOR).hexdigest(), CONFIG_REPORT_SHA256)
        self.assertEqual(CONFIG_REPORT_DESCRIPTOR, REPORT_DESCRIPTOR)

    def test_exact_match_never_grants_programming_or_firmware_trust(self):
        contract = configuration_contract(USB_DESCRIPTOR, REPORT_DESCRIPTOR)
        self.assertEqual((contract['interface'], contract['endpoint_out']), (1, 2))
        self.assertEqual((contract['report_id'], contract['output_data_bytes']), (3, 64))
        self.assertEqual(contract['report_bytes'], 65)
        self.assertGreater(contract['report_bytes'], contract['endpoint_max_packet'])
        self.assertFalse(contract['programming_allowed'])
        self.assertFalse(contract['firmware_semantics_verified'])

    def test_any_descriptor_byte_change_is_unsupported(self):
        for source in ('usb', 'report'):
            original = USB_DESCRIPTOR if source == 'usb' else REPORT_DESCRIPTOR
            for i in range(len(original)):
                changed = bytearray(original)
                changed[i] ^= 1
                args = ((bytes(changed), REPORT_DESCRIPTOR) if source == 'usb'
                        else (USB_DESCRIPTOR, bytes(changed)))
                with self.subTest(source=source, offset=i), self.assertRaises(MiniKeyError):
                    configuration_contract(*args)

    def test_invalid_shapes_fail_closed(self):
        for value in (None, '', [], bytearray(USB_DESCRIPTOR), USB_DESCRIPTOR[:-1],
                      USB_DESCRIPTOR + b'\0', b'\0' * 16385):
            with self.subTest(value=type(value)), self.assertRaises(MiniKeyError):
                configuration_contract(value, REPORT_DESCRIPTOR)
        for value in (None, '', [], bytearray(REPORT_DESCRIPTOR), REPORT_DESCRIPTOR[:-1],
                      REPORT_DESCRIPTOR + b'\0'):
            with self.subTest(value=type(value)), self.assertRaises(MiniKeyError):
                configuration_contract(USB_DESCRIPTOR, value)

    def test_no_fallback_to_other_protocol_candidates(self):
        for variant in ('unverified', 'report0', 'report2'):
            p = default_profile()
            p['variant'] = variant
            with self.subTest(variant=variant), self.assertRaises(MiniKeyError):
                report3_buffers(p, USB_DESCRIPTOR, REPORT_DESCRIPTOR)

    def test_omitting_all_bindings_produces_no_reports(self):
        p = default_profile()
        p['variant'] = 'report3'
        p['bindings'] = dict.fromkeys(p['bindings'], 'unchanged')
        self.assertEqual(report3_buffers(p, USB_DESCRIPTOR, REPORT_DESCRIPTOR), ())

    def test_one_button_play_pause_proposal_has_exact_three_reports(self):
        plan = button1_canary('play_pause', USB_DESCRIPTOR, REPORT_DESCRIPTOR)
        reports = [bytes.fromhex(r) for r in plan['reports_hex']]
        expected = [bytes.fromhex('03 a1 01'), bytes.fromhex('03 01 12 cd 00'),
                    bytes.fromhex('03 aa aa')]
        self.assertEqual(reports, [prefix.ljust(65, b'\0') for prefix in expected])
        self.assertEqual(len(reports), 3)
        self.assertFalse(plan['programming_allowed'])
        self.assertEqual(plan['status'], 'proposed-not-executed')
        self.assertEqual(plan['profile']['layer'], 1)
        self.assertEqual(plan['profile']['bindings']['button_1'], 'play_pause')
        self.assertTrue(all(action == 'unchanged' for control, action in
                            plan['profile']['bindings'].items() if control != 'button_1'))

    def test_canary_action_allowlist(self):
        for action in ('previous', 'play_pause', 'next', 'mute', 'volume_up', 'volume_down'):
            self.assertEqual(len(button1_canary(action, USB_DESCRIPTOR, REPORT_DESCRIPTOR)
                                 ['reports_hex']), 3)
        for action in ('unchanged', 'KEY_C', '', {}, [], None, True):
            with self.subTest(action=action), self.assertRaises(MiniKeyError):
                button1_canary(action, USB_DESCRIPTOR, REPORT_DESCRIPTOR)


if __name__ == '__main__':
    unittest.main()
