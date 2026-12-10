"""Availability is separate from physical verification. No SDK/device execution."""
import unittest
from unittest.mock import Mock

from hub.control_surface_control import Service, Error
from client.common.control_surface import validate_snapshot, verify_target
from proto import control_surface as wire

TARGET = {'connection_id': '2-1', 'generation': 'd' * 64}


class PreviewContractTests(unittest.TestCase):
    def backend(self, model='akp03e_v2', capture_available=True):
        vid, pid = wire.model_spec(model)['usb_ids'][0]
        row = {**TARGET, 'model': model, 'vid': f'{vid:04x}', 'pid': f'{pid:04x}',
               'usb_revision': '0002', 'product': 'Fake SDK surface', 'qualified': False,
               'capture_available': capture_available}
        return Mock(available=True, reason='Preview; input unverified',
                    snapshot=Mock(return_value=[row]), verify=Mock(return_value=row))

    def test_preview_can_be_selected_and_reserved_without_fake_qualification(self):
        backend = self.backend()
        service = Service(backend)
        status = validate_snapshot(service.snapshot())
        self.assertEqual(status['schema'], 3)
        row = verify_target(status, TARGET, 'akp03e_v2')
        self.assertFalse(row['qualified'])
        self.assertTrue(row['capture_available'])
        lease = service.claim('e' * 64, {'target': TARGET, 'model': 'akp03e_v2'})
        backend.capture.assert_not_called()
        self.assertEqual(service.release('e' * 64, {'lease': lease['lease']}), {'released': True})

    def test_preview_is_not_a_generic_model_unlock(self):
        for model, enabled in (('n3', True), ('akp03e_v2', False)):
            service = Service(self.backend(model, enabled))
            with self.subTest(model=model), self.assertRaises(Error):
                service.claim('e' * 64, {'target': TARGET, 'model': model})
            service.backend.capture.assert_not_called()

    def test_legacy_fake_rows_get_explicit_false_preview_flag(self):
        backend = self.backend()
        row = backend.snapshot.return_value[0]
        del row['capture_available']
        row['qualified'] = True
        status = validate_snapshot(Service(backend).snapshot())
        self.assertFalse(status['devices'][0]['capture_available'])
        self.assertTrue(verify_target(status, TARGET, 'akp03e_v2')['qualified'])
