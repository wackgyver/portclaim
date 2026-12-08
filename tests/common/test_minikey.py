"""Offline vendor-byte fixtures and profiles; no USB or network operations."""
import copy
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from proto.minikey import MiniKeyError, default_profile, preview, validate_profile
from client.common import minikey as client


def snapshot():
    return {"schema": 1, "device": "1189:8890", "programming_allowed": False,
            "forwarding_available": False, "devices": []}


class ProfileTests(unittest.TestCase):
    def test_default_is_inert_and_dial_press_omitted(self):
        profile = default_profile()
        self.assertEqual(profile["bindings"]["dial_press"], "unchanged")
        self.assertEqual(preview(profile)["frames"], [])
        self.assertFalse(preview(profile)["programming_allowed"])
        profile["bindings"]["button_1"] = "mute"
        self.assertEqual(default_profile()["bindings"]["button_1"], "previous")

    def test_report3_golden_prefixes_and_save_after_each_slot(self):
        profile = default_profile()
        profile["variant"] = "report3"
        plan = preview(profile)
        frames = plan["frames"]
        self.assertEqual(len(frames), 15)
        expected = ["01 12 b6 00 00 00 00 00", "02 12 cd 00 00 00 00 00",
                    "03 12 b5 00 00 00 00 00", "0d 12 ea 00 00 00 00 00",
                    "0f 12 e9 00 00 00 00 00"]
        self.assertEqual([f["data_prefix_hex"] for f in frames[1::3]], expected)
        self.assertEqual([f["data_prefix_hex"] for f in frames[::3]], ["a1 01 00 00 00 00 00 00"] * 5)
        self.assertEqual([f["data_prefix_hex"] for f in frames[2::3]], ["aa aa 00 00 00 00 00 00"] * 5)
        self.assertTrue(all(f["report_id"] == 3 for f in frames))
        self.assertFalse(plan["programming_allowed"])
        self.assertEqual(plan["status"], "offline-unverified")

    def test_report2_golden_prefixes_layer3(self):
        profile = default_profile()
        profile.update(variant="report2", layer=3)
        frames = preview(profile)["frames"]
        self.assertEqual([f["data_prefix_hex"] for f in frames[1::3]], [
            "01 32 00 0b 00 00 00 00", "02 32 00 04 00 00 00 00", "03 32 00 0a 00 00 00 00",
            "0d 32 80 00 00 00 00 00", "0f 32 40 00 00 00 00 00"])
        self.assertEqual(frames[0]["data_prefix_hex"], "a1 03 00 00 00 00 00 00")

    def test_report0_has_no_layer_switch(self):
        profile = default_profile()
        profile["variant"] = "report0"
        frames = preview(profile)["frames"]
        self.assertEqual(len(frames), 10)
        self.assertEqual([f["data_prefix_hex"] for f in frames[::2]], [
            "01 02 80 00 00 00 00 00", "02 02 40 00 00 00 00 00", "03 02 00 01 00 00 00 00",
            "0d 02 01 00 00 00 00 00", "0f 02 02 00 00 00 00 00"])
        profile["layer"] = 2
        with self.assertRaises(MiniKeyError):
            preview(profile)

    def test_mute_slot_and_unchanged_do_not_mean_disable(self):
        for variant, expected in (("report0", "0e 02 04 00"), ("report2", "0e 12 00 01"), ("report3", "0e 12 e2 00")):
            p = default_profile()
            p["variant"] = variant
            p["bindings"] = {key: "unchanged" for key in p["bindings"]}
            self.assertEqual(preview(p)["frames"], [])
            p["bindings"]["dial_press"] = "mute"
            frames = [f for f in preview(p)["frames"] if f["purpose"] == "set-media-mapping"]
            self.assertEqual(len(frames), 1)
            self.assertEqual(frames[0]["data_prefix_hex"], expected + " 00 00 00 00")

    def test_malformed_profiles_fail_closed(self):
        mutations = [{"schema": True}, {"schema": 2}, {"device": "other"}, {"layer": True},
                     {"layer": "1"}, {"layer": 4}, {"variant": []}, {"variant": "auto"},
                     {"bindings": {}}, {"bindings": []}, {"approved": True}]
        for change in mutations:
            with self.subTest(change=change), self.assertRaises(MiniKeyError):
                validate_profile({**default_profile(), **change})
        for action in ("C", "shell:whoami", 1, None, [], "disabled"):
            p = default_profile()
            p["bindings"]["button_1"] = action
            with self.subTest(action=action), self.assertRaises(MiniKeyError):
                validate_profile(p)

    def test_roundtrip_is_local_and_does_not_store_approval(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config" / "minikey.json"
            profile = default_profile()
            client.save_profile(profile, p)
            self.assertEqual(client.load_profile(p), profile)
            self.assertNotIn("approved", p.read_text())
            self.assertFalse(list(p.parent.glob("*.tmp")))
            if os.name != "nt":
                self.assertEqual(p.stat().st_mode & 0o777, 0o600)

    def test_atomic_failure_preserves_previous_profile(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "minikey.json"
            client.save_profile(default_profile(), p)
            before = p.read_bytes()
            value = default_profile()
            value["bindings"]["button_1"] = "mute"
            with patch.object(client.os, "replace", side_effect=OSError("fail")), self.assertRaises(MiniKeyError):
                client.save_profile(value, p)
            self.assertEqual(p.read_bytes(), before)
            self.assertEqual(list(p.parent.iterdir()), [p])

    def test_load_rejects_size_duplicate_and_invalid_json(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "minikey.json"
            for raw in (b"x" * (client.MAX_PROFILE + 1), b"{", b'{"schema":1,"schema":1}'):
                p.write_bytes(raw)
                with self.assertRaises(MiniKeyError):
                    client.load_profile(p)

    def test_profile_locations_never_fall_back_to_cwd(self):
        with patch.object(client.sys, "platform", "win32"), patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(MiniKeyError):
                client.profile_path()
        with patch.object(client.sys, "platform", "linux"), patch.dict(os.environ, {"XDG_CONFIG_HOME": "relative"}):
            with self.assertRaises(MiniKeyError):
                client.profile_path()


class ClientTests(unittest.TestCase):
    def response(self, raw):
        response = Mock(status=200)
        response.read1.side_effect = io.BytesIO(raw).read1
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        return response

    def test_get_only_header_token_and_no_constructor_io(self):
        with patch.object(client.request, "build_opener") as factory:
            c = client.MiniKeyClient("http://hub.test:27180", "test-secret")
            factory.return_value.open.assert_not_called()
            factory.return_value.open.return_value = self.response(json.dumps(snapshot()).encode())
            self.assertEqual(c.snapshot(), snapshot())
            req = factory.return_value.open.call_args.args[0]
            self.assertEqual(req.method, "GET")
            self.assertEqual(req.full_url, "http://hub.test:27180/v1/minikey")
            self.assertIsNone(req.data)
            self.assertEqual(req.get_header("X-usb-loom-token"), "test-secret")
            self.assertEqual(len(c.session), 64)
            self.assertEqual(factory.call_args.args[0].proxies, {})

    def test_invalid_hubs_and_tokens_rejected_before_request(self):
        for hub in ("", "hub", "file:///tmp/x", "http://user:secret@host", "http://host?token=secret",
                    "http://host/path", "http://host#x", "http://host:99999", "http://host:0", "http://ho st"):
            with self.subTest(hub=hub), self.assertRaises(MiniKeyError):
                client.MiniKeyClient(hub, "test-token")
        for token in ("", "x\ny", "é", 1):
            with self.subTest(token=token), self.assertRaises(MiniKeyError):
                client.MiniKeyClient("http://hub", token)

    def test_redirect_refused_and_does_not_build_next_request(self):
        with self.assertRaises(MiniKeyError):
            client._NoRedirect().redirect_request(None, None, 302, "", {}, "http://evil")

    def test_errors_are_sanitized_and_old_hub_is_not_success(self):
        for code in (401, 404, 503, 302):
            c = client.MiniKeyClient("http://hub", "secret")
            c._opener = Mock()
            c._opener.open.side_effect = HTTPError("http://secret", code, "secret", {}, io.BytesIO(b"secret"))
            with self.subTest(code=code), self.assertRaises(MiniKeyError) as raised:
                c.snapshot()
            self.assertNotIn("secret", str(raised.exception))
            if code == 404:
                self.assertIn("update", str(raised.exception))

    def test_response_limits_and_malformed_payloads(self):
        for raw in (b"x" * client.MAX_RESPONSE, b"{", b'{"schema":1,"schema":1}',
                    json.dumps({**snapshot(), "programming_allowed": True}).encode()):
            c = client.MiniKeyClient("http://hub", "secret")
            c._opener = Mock()
            c._opener.open.return_value = self.response(raw)
            with self.assertRaises(MiniKeyError):
                c.snapshot()

    def test_inventory_schema_rejects_ambiguous_authority_and_bad_fields(self):
        valid = snapshot()
        valid["devices"] = [{"connection_id": "6-1", "manufacturer": "", "product": "",
                            "descriptor_sha256": "a" * 64, "interfaces": [
                                {"number": 2, "alternate": 0, "class": 3, "subclass": 0,
                                 "protocol": 0, "endpoints": [131]}]}]
        self.assertEqual(client.validate_snapshot(valid), valid)
        bad = copy.deepcopy(valid)
        bad["devices"][0]["interfaces"][0]["number"] = True
        with self.assertRaises(MiniKeyError):
            client.validate_snapshot(bad)
        bad = copy.deepcopy(valid)
        bad["devices"].append(copy.deepcopy(bad["devices"][0]))
        with self.assertRaises(MiniKeyError):
            client.validate_snapshot(bad)
        bad = copy.deepcopy(valid)
        bad["devices"][0]["product"] = "spoof\nApplied!"
        with self.assertRaises(MiniKeyError):
            client.validate_snapshot(bad)


if __name__ == "__main__":
    unittest.main()
