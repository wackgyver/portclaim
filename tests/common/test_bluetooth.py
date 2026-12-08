"""Bluetooth HTTP contract tests: mocked urllib only, never a live hub."""
import copy
import http.client
import io
import json
import unittest
from urllib import error, request
from unittest.mock import Mock, patch

from client.common import bluetooth as bt

ADAPTER = "/org/bluez/hci0"
ADDRESS = "AA:BB:CC:DD:EE:FF"
DEVICE = ADAPTER + "/dev_11_22_33_44_55_66"


def adapter(path=ADAPTER, address=ADDRESS, powered=True):
    return {"id": path, "address": address, "name": "Hub adapter", "powered": powered, "discovering": False}


def device(path=DEVICE, adapter_path=ADAPTER, paired=False, connected=False, bonded=None, trusted=False):
    return {"id": path, "adapter": adapter_path, "address": "11:22:33:44:55:66", "name": "Device",
            "paired": paired, "bonded": bonded, "trusted": trusted, "connected": connected,
            "icon": "input-keyboard", "rssi": -42, "battery": None}


def operation(action="pair", state="running", prompt=None, ident="op-1"):
    return {"id": ident, "action": action, "state": state, "message": "Working", "prompt": prompt}


def snapshot(adapters=None, devices=None, busy=False, op=None):
    return {"enabled": True, "adapters": [adapter()] if adapters is None else adapters,
            "devices": [device()] if devices is None else devices, "busy": busy, "operation": op}


class BluetoothClientTests(unittest.TestCase):
    def setUp(self):
        self.opener = Mock()
        self.build = self.enterContext(patch.object(bt.request, "build_opener", return_value=self.opener))
        self.client = bt.BluetoothClient("http://hub.test:8080/", "test-token", "a" * 32)

    def respond(self, value, status=200, raw=None):
        response = Mock(status=status)
        response.read.return_value = json.dumps(value).encode() if raw is None else raw
        self.opener.open.return_value.__enter__ = Mock(return_value=response)
        self.opener.open.return_value.__exit__ = Mock(return_value=False)
        return response

    def test_no_network_on_construction_and_no_proxy(self):
        self.opener.open.assert_not_called()
        handlers = self.build.call_args.args
        self.assertEqual(handlers[0].proxies, {})
        self.assertIsInstance(handlers[1], bt._NoRedirect)

    def test_snapshot_headers_and_bounds(self):
        response = self.respond(snapshot())
        self.assertEqual(self.client.snapshot(), snapshot())
        req = self.opener.open.call_args.args[0]
        self.assertEqual(req.full_url, "http://hub.test:8080/v1/bluetooth")
        self.assertEqual(req.get_method(), "GET")
        self.assertIsNone(req.data)
        headers = dict((k.lower(), v) for k, v in req.header_items())
        self.assertEqual(headers[bt.TOKEN_HEADER.lower()], "test-token")
        self.assertEqual(headers[bt.SESSION_HEADER.lower()], "a" * 32)
        self.assertNotIn("test-token", req.full_url)
        self.assertNotIn("a" * 32, req.full_url)
        self.opener.open.assert_called_once_with(req, timeout=5)
        response.read.assert_called_once_with(1024 * 1024)

    def test_all_action_shapes_and_headers(self):
        shapes = {"scan": {"adapter": ADAPTER, "adapter_address": ADDRESS},
                  "cancel": {"operation": "op-1"},
                  "answer": {"operation": "op-1", "prompt": "prompt-1", "response": "yes"}}
        for action in ("pair", "connect", "disconnect", "forget"):
            shapes[action] = {"adapter": ADAPTER, "adapter_address": ADDRESS, "device": DEVICE}
        for action, fields in shapes.items():
            with self.subTest(action=action):
                op = operation(action=action)
                self.respond({"operation": op})
                self.assertEqual(self.client.action(action, **fields), op)
                req = self.opener.open.call_args.args[0]
                self.assertEqual(req.full_url, "http://hub.test:8080/v1/bluetooth/actions")
                self.assertEqual(req.get_method(), "POST")
                self.assertEqual(json.loads(req.data), {"action": action, **fields})
                self.assertEqual(req.get_header(bt.TOKEN_HEADER.capitalize()), "test-token")
                self.assertEqual(req.get_header(bt.SESSION_HEADER.capitalize()), "a" * 32)

    def test_strict_actions_rejected_before_network(self):
        for action, fields in [("scan", {"adapter": ADAPTER}), ("scan", {"adapter": ADAPTER, "adapter_address": ADDRESS, "extra": 1}),
                               ("pair", {"adapter": ADAPTER, "adapter_address": ADDRESS}),
                               ("pair", {"adapter": "not/path", "adapter_address": ADDRESS, "device": DEVICE}),
                               ("power", {}), ("cancel", {"operation": ""}),
                               ("answer", {"operation": "op", "prompt": "p", "response": "\n"})]:
            with self.subTest(action=action, fields=fields):
                with self.assertRaises(bt.BluetoothError):
                    self.client.action(action, **fields)
        self.opener.open.assert_not_called()

    def test_unsafe_origins_and_headers_never_used(self):
        for hub in ("hub", "file:///etc/passwd", "http://u:secret@hub", "http://hub?secret", "http://hub#secret",
                    "http://hub?", "http://hub#", "http://hub/path", "http://hub:bad", "http://hub:65536",
                    "http://hub:0", "http://hub\\evil", "http://hub\n", " http://hub"):
            with self.subTest(hub=hub), self.assertRaises(bt.BluetoothError) as caught:
                bt.BluetoothClient(hub, "token", "a" * 32)
            self.assertNotIn("secret", str(caught.exception))
        for token in ("", "token\r\nX-Evil: value", "token\x00", "ü"):
            with self.assertRaises(bt.BluetoothError):
                bt.BluetoothClient("https://hub", token, "a" * 32)
        for session in ("", "g" * 32, "a" * 31, "a" * 33):
            with self.assertRaises(bt.BluetoothError):
                bt.BluetoothClient("https://hub", "token", session)
        self.opener.open.assert_not_called()

    def test_https_and_ipv6_origin(self):
        self.assertEqual(bt.hub_origin("https://[::1]:8443/"), "https://[::1]:8443")

    def test_redirect_handler_never_constructs_forwarded_request(self):
        req = request.Request("http://hub/v1/bluetooth", headers={bt.TOKEN_HEADER: "secret"})
        for code in (301, 302, 303, 307, 308):
            with self.subTest(code=code), self.assertRaises(bt.BluetoothError):
                bt._NoRedirect().redirect_request(req, None, code, "redirect", {}, "http://elsewhere/secret")

    def test_action_timeout_is_unknown_and_not_retried(self):
        self.opener.open.side_effect = TimeoutError("secret transport detail")
        with self.assertRaises(bt.OutcomeUnknown) as caught:
            self.client.action("scan", adapter=ADAPTER, adapter_address=ADDRESS)
        self.assertIn("Refresh", str(caught.exception))
        self.assertNotIn("secret", str(caught.exception))
        self.opener.open.assert_called_once()

    def test_read_timeout_ordinary_safe_error(self):
        self.opener.open.side_effect = error.URLError("secret transport detail")
        with self.assertRaises(bt.BluetoothError) as caught:
            self.client.snapshot()
        self.assertNotIsInstance(caught.exception, bt.OutcomeUnknown)
        self.assertNotIn("secret", str(caught.exception))

    def test_http_protocol_errors_are_sanitized_and_post_outcome_unknown(self):
        for exc in (http.client.BadStatusLine("secret response"), http.client.IncompleteRead(b"secret")):
            with self.subTest(exc=type(exc).__name__):
                self.opener.open.side_effect = exc
                with self.assertRaises(bt.OutcomeUnknown) as caught:
                    self.client.action("cancel", operation="op-1")
                self.assertNotIn("secret", str(caught.exception))

    def test_actionable_http_errors_ignore_server_body_and_url(self):
        for code, expected in ((404, "Update"), (503, "disabled"), (401, "USB_LOOM_TOKEN"),
                               (403, "authorization"), (302, "redirects"), (409, "Refresh")):
            with self.subTest(code=code):
                body = io.BytesIO(b"secret server detail")
                self.opener.open.side_effect = error.HTTPError("http://secret", code, "secret", {}, body)
                with self.assertRaises(bt.BluetoothError) as caught:
                    self.client.snapshot()
                self.assertIn(expected, str(caught.exception))
                self.assertNotIn("secret", str(caught.exception))
                self.assertTrue(body.closed)

    def test_unexpected_response_status_is_not_success(self):
        self.respond(snapshot(), status=302)
        with self.assertRaisesRegex(bt.BluetoothError, "redirects"):
            self.client.snapshot()

    def test_malformed_and_oversized_response(self):
        for raw in (b"not json", b"[]", b"{}", b"\xff", b" " * bt.MAX_RESPONSE, b" " * (bt.MAX_RESPONSE + 1), b"[" * 2000):
            with self.subTest(size=len(raw)):
                self.respond(None, raw=raw)
                with self.assertRaises(bt.BluetoothError):
                    self.client.snapshot()
        for value in ({}, {"operation": None}, {"operation": {"id": "op"}}, {"operation": {"action": []}}):
            self.respond(value)
            with self.assertRaises(bt.OutcomeUnknown):
                self.client.action("cancel", operation="op")

    def test_missing_or_wrong_inventory_fields_fail_closed(self):
        bad = []
        for key in snapshot():
            value = snapshot()
            del value[key]
            bad.append(value)
        for section, key, wrong in (("adapters", "powered", 1), ("adapters", "id", "bad"),
                                    ("devices", "paired", "false"), ("devices", "bonded", 0),
                                    ("devices", "battery", 101), ("devices", "rssi", True),
                                    ("devices", "adapter", "/org/bluez/hci99")):
            value = snapshot()
            value[section][0][key] = wrong
            bad.append(value)
        duplicate = snapshot()
        duplicate["devices"].append(copy.deepcopy(duplicate["devices"][0]))
        bad.append(duplicate)
        for value in bad:
            with self.subTest(value=value), self.assertRaises(bt.BluetoothError):
                bt.validate_snapshot(value)

    def test_unhashable_response_fields_raise_bluetooth_error(self):
        for malformed in ([], {}):
            for field in ("action", "state"):
                value = operation()
                value[field] = malformed
                with self.subTest(field=field, malformed=malformed), self.assertRaises(bt.BluetoothError):
                    bt.validate_operation(value)
            value = operation(prompt={"id": "p", "kind": malformed, "message": "Answer"})
            with self.subTest(field="kind", malformed=malformed), self.assertRaises(bt.BluetoothError):
                bt.validate_operation(value)
            value = snapshot()
            value["devices"][0]["adapter"] = malformed
            with self.subTest(field="adapter", malformed=malformed), self.assertRaises(bt.BluetoothError):
                bt.validate_snapshot(value)
            with self.subTest(field="request action", malformed=malformed), self.assertRaises(bt.BluetoothError):
                self.client.action(malformed)
        self.opener.open.assert_not_called()

    def test_missing_bond_property_is_null_but_missing_wire_field_fails_closed(self):
        # BlueZ's missing Bonded property is represented by null in the API.
        for bonded in (None, False, True):
            value = snapshot(devices=[device(paired=True, bonded=bonded)])
            self.assertEqual(bt.validate_snapshot(value), value)
        value = snapshot()
        del value["devices"][0]["bonded"]
        with self.assertRaises(bt.BluetoothError):
            bt.validate_snapshot(value)

    def test_prompt_contract(self):
        for kind in ("confirm", "pin", "passkey", "display"):
            value = operation(prompt={"id": "p", "kind": kind, "message": "Answer", "value": "123456"})
            self.assertEqual(bt.validate_operation(value), value)
        for prompt in ({"id": "p", "kind": "unknown", "message": "?"},
                       {"id": "p", "kind": "display", "message": "?"}, {"kind": "pin"}):
            with self.assertRaises(bt.BluetoothError):
                bt.validate_operation(operation(prompt=prompt))
        with self.assertRaises(bt.BluetoothError):
            bt.validate_operation(operation(state="done", prompt={"id": "p", "kind": "pin", "message": "?"}))

    def test_prompt_answers(self):
        for kind, values in (("confirm", ("yes", "no")), ("pin", ("a", " " * 16, "a!? 09")),
                             ("passkey", ("0", "000001", "123456"))):
            for value in values:
                self.assertTrue(bt.validate_answer(kind, value))
        for kind, values in (("confirm", ("Yes", "true", "")), ("pin", ("", "x" * 17, "é", "\t", "\x7f")),
                             ("passkey", ("", "1234567", "1.2", "١", " 1", "a")), ("display", ("yes", "123456"))):
            for value in values:
                self.assertFalse(bt.validate_answer(kind, value))


if __name__ == "__main__":
    unittest.main()
