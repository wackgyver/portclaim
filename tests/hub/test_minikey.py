"""Synthetic cached-sysfs inventory and authenticated handler tests. No devices."""
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "hub"))
import minikey
import server
from client.common.minikey import validate_snapshot

# Cached descriptor bytes from the inspected 1189:8890 device; no proprietary code.
DESCRIPTOR = bytes.fromhex(
    "12011001000000088911908800000000000109026d00040100a032"
    "0904000001030101000921110100012240000705810340000a"
    "0904010001030000000921000100012224000705020340000a"
    "0904020001030000000921000100012256000705830304000a"
    "0904030001030102000921100100012234000705820304000a")


class InventoryTests(unittest.TestCase):
    def device(self, root, name="6-1", vid="1189", pid="8890"):
        d = root / name
        d.mkdir()
        (d / "idVendor").write_text(vid)
        (d / "idProduct").write_text(pid)
        (d / "descriptors").write_bytes(DESCRIPTOR)
        return d

    def test_descriptor_and_inventory_do_not_open_device_nodes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.device(root)
            self.device(root, "2-1", "1234", "abcd")
            result = minikey.snapshot(root)
            self.assertEqual(validate_snapshot(result), result)
            self.assertEqual(len(result["devices"]), 1)
            device = result["devices"][0]
            self.assertEqual(device["connection_id"], "6-1")
            self.assertEqual(device["descriptor_sha256"], "32b5f5f7079bd94d5afa79664052b59c06782ea37ca5007534c8585cf171bf9d")
            self.assertEqual([i["number"] for i in device["interfaces"]], [0, 1, 2, 3])
            self.assertEqual([i["endpoints"] for i in device["interfaces"]], [[129], [2], [131], [130]])
            self.assertFalse(result["programming_allowed"])
            self.assertFalse(result["forwarding_available"])

    def test_empty_inventory_not_same_as_unavailable(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(minikey.snapshot(Path(directory))["devices"], [])
            with self.assertRaises(OSError):
                minikey.snapshot(Path(directory) / "missing")

    def test_matching_identity_does_not_select_first_of_multiple(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.device(root, "6-1")
            self.device(root, "6-2")
            self.assertEqual(len(minikey.snapshot(root)["devices"]), 2)

    def test_bad_descriptor_and_identity_change_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            d = self.device(root)
            for data in (b"", b"\0\1", DESCRIPTOR[:-1], b"x" * 17000, b"\x12\1" + b"\0" * 16):
                (d / "descriptors").write_bytes(data)
                with self.subTest(data=data[:10]), self.assertRaises(ValueError):
                    minikey.snapshot(root)

    def test_descriptor_count_bounds(self):
        interface = bytes.fromhex("090400000003000000")
        with self.assertRaises(ValueError):
            minikey.parse_interfaces(interface * 65)
        with self.assertRaises(ValueError):
            minikey.parse_interfaces(bytes.fromhex("0705810340000a"))

    def test_product_text_is_bounded_and_not_a_target_selector(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            d = self.device(root)
            (d / "product").write_text("Claimed!\n" + "x" * 500)
            (d / "serial").write_text("not returned")
            device = minikey.snapshot(root)["devices"][0]
            self.assertLessEqual(len(device["product"]), 128)
            self.assertNotIn("\n", device["product"])
            self.assertNotIn("serial", device)


class HandlerTests(unittest.TestCase):
    def handler(self, path="/v1/minikey", auth=True):
        return SimpleNamespace(path=path, _auth=Mock(return_value=auth), _json=Mock(),
                               _read_body=Mock(return_value={}), headers={}, client_address=("127.0.0.1", 1))

    def test_authentication_precedes_discovery(self):
        h = self.handler(auth=False)
        with patch.object(server.minikey_hub, "snapshot") as scan:
            server.Handler.do_GET(h)
            scan.assert_not_called()
            self.assertEqual(h._json.call_args.args[0], 401)

    def test_get_only_and_errors_not_disguised_as_absence(self):
        h = self.handler()
        with patch.object(server.MINIKEY, "snapshot", return_value={"example": True}) as scan:
            server.Handler.do_GET(h)
            scan.assert_called_once_with()
            h._json.assert_called_once_with(200, {"example": True})
        h = self.handler()
        with patch.object(server.MINIKEY, "snapshot", side_effect=OSError("sensitive path")):
            server.Handler.do_GET(h)
            self.assertEqual(h._json.call_args.args[0], 503)
            self.assertNotIn("sensitive", str(h._json.call_args))

    def test_rejected_query_is_not_logged_verbatim(self):
        h = self.handler("/v1/minikey?token=private-value")
        with patch.object(server.sys.stderr, "write") as log:
            server.Handler.log_message(h, '"%s"', h.path)
            self.assertNotIn("private-value", str(log.call_args_list))

    def test_query_parameters_rejected_without_discovery(self):
        h = self.handler("/v1/minikey?device=/dev/input/event0")
        with patch.object(server.minikey_hub, "snapshot") as scan:
            server.Handler.do_GET(h)
            scan.assert_not_called()
            self.assertEqual(h._json.call_args.args[0], 400)

    def test_programming_disabled_by_default_and_not_a_generic_claim(self):
        for path, expected in (("/v1/minikey", 404), ("/v1/minikey/apply", 503)):
            h = self.handler(path)
            with patch.object(server.MINIKEY, 'enabled', False), patch.object(server.MINIKEY.backend, 'program') as program:
                server.Handler.do_POST(h)
                program.assert_not_called()
                self.assertEqual(h._json.call_args.args[0], expected)
        self.assertNotIn("minikey", server.CLAIMABLE)
        with self.assertRaises(ValueError):
            server.REG.claim("minikey", {"dest": "127.0.0.1:12345"})

    def test_device_catalog_reports_feature_state_without_a_mini_operation(self):
        for enabled in (False, True):
            h = self.handler('/v1/devices')
            with self.subTest(enabled=enabled), \
                    patch.object(server, 'inventory', return_value=[]), \
                    patch.object(server.REG, 'snapshot', return_value={'routes': {}, 'clients': {}}), \
                    patch.object(server.MINIKEY, 'enabled', enabled), \
                    patch.object(server.MINIKEY, 'snapshot') as inspect, \
                    patch.object(server.MINIKEY.backend, 'program') as program:
                server.Handler.do_GET(h)
                payload = h._json.call_args.args[1]
                self.assertEqual(payload['capabilities']['minikey'], {'schema': 2, 'enabled': enabled})
                self.assertEqual(payload['devices'], [])
                inspect.assert_not_called()
                program.assert_not_called()

    def test_device_catalog_capabilities_require_authentication(self):
        h = self.handler('/v1/devices', auth=False)
        with patch.object(server, 'inventory') as scan:
            server.Handler.do_GET(h)
            scan.assert_not_called()
            h._json.assert_called_once_with(401, {'error': 'token'})

    def test_installer_contains_discovery_module(self):
        install = Path(__file__).resolve().parents[2] / "deploy/install.sh"
        self.assertIn('"$ROOT/hub/minikey.py"', install.read_text())


if __name__ == "__main__":
    unittest.main()
