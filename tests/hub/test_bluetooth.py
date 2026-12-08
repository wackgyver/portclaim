"""Hub Bluetooth control tests: synthetic state, never the system bus/radio."""
import asyncio
import copy
import http.client
import json
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "hub"))
import bluetooth_control as bt
import server

OWNER = "a" * 32
OTHER = "b" * 32
ADAPTER = "/org/bluez/hci0"
ADDRESS = "AA:BB:CC:DD:EE:FF"
DEVICE = ADAPTER + "/dev_11_22_33_44_55_66"


def action(name="pair", **extra):
    result = {"action": name, "adapter": ADAPTER, "adapter_address": ADDRESS}
    if name != "scan":
        result["device"] = DEVICE
    return {**result, **extra}


class Model:
    def __init__(self):
        self.rows = {"adapters": [{"id": ADAPTER, "address": ADDRESS, "name": "Hub", "powered": True, "discovering": False}],
                     "devices": [{"id": DEVICE, "adapter": ADAPTER, "address": "11:22:33:44:55:66", "name": "Headset",
                                  "paired": False, "bonded": False, "trusted": False, "connected": False,
                                  "icon": "audio-headset", "rssi": -45, "battery": None}]}
        self.events = []
        self.agents = []
        self.fail = None
        self.question = None
        self.pair_bonded = True
        self.report_connected = True

    @property
    def device(self):
        return self.rows["devices"][0]

    def backend(self):
        return FakeBackend(self)


class FakeBackend:
    def __init__(self, model):
        self.model = model
        self.prompt = None
        self.opened = False

    def event(self, name):
        self.model.events.append(name)
        if self.model.fail == name:
            raise bt.BluetoothError("synthetic " + name + " failure")

    async def open(self):
        self.event("open")
        self.opened = True

    def close(self):
        self.model.events.append("close")
        self.opened = False

    async def inventory(self):
        self.event("inventory")
        return copy.deepcopy(self.model.rows)

    async def register_agent(self, device, prompt, dismiss):
        self.event("agent")
        self.model.agents.append((prompt, dismiss))
        self.prompt = prompt

    async def start_discovery(self, adapter):
        self.event("start")

    async def stop_discovery(self, adapter):
        self.event("stop")

    async def pair(self, device):
        self.event("pair")
        if self.model.question:
            await self.prompt(self.model.question, "Pair selected device?", "123456")
        self.model.device.update(paired=True, bonded=self.model.pair_bonded)

    async def cancel_pairing(self, device):
        self.event("cancel-pair")

    async def trust(self, device):
        self.event("trust")
        self.model.device["trusted"] = True

    async def connect_device(self, device):
        self.event("connect")
        self.model.device["connected"] = self.model.report_connected

    async def disconnect_device(self, device):
        self.event("disconnect")
        self.model.device["connected"] = False

    async def remove_device(self, adapter, device):
        self.event("forget")
        self.model.rows["devices"] = []


class ValidationTests(unittest.TestCase):
    def test_strict_action_fields_and_identity(self):
        for body in ({}, {"action": []}, {**action(), "extra": "x"}, action(adapter="/org/bluez/hci0/../hci1"),
                     action(adapter_address="bad"), action(device="/org/bluez/hci1/dev_11_22_33_44_55_66"),
                     action(device=True), {"action": "cancel", "operation": "wrong"},
                     {"action": "answer", "operation": OWNER, "prompt": "bad", "response": "yes"}):
            with self.subTest(body=body), self.assertRaises(bt.BluetoothError):
                bt.validate_action(body)
        self.assertEqual(bt.validate_action(action()), "pair")
        self.assertEqual(bt.validate_action(action("scan")), "scan")

    def test_disabled_and_invalid_session_never_start_thread(self):
        service = bt.BluetoothService()
        with patch.object(bt.threading, "Thread") as thread:
            with self.assertRaises(bt.BluetoothError):
                service.snapshot(OWNER)
            service.enabled = True
            with self.assertRaises(bt.BluetoothError):
                service.snapshot("bad")
        thread.assert_not_called()
        self.assertIsNone(service._loop)


class ControllerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.model = Model()
        self.controller = bt.Controller(self.model.backend, scan_seconds=.01, pair_seconds=.2, action_seconds=.2)

    async def asyncTearDown(self):
        if self.controller.busy():
            self.controller.task.cancel()
            await self.controller.task

    async def finish(self, body=None):
        result = await self.controller.action(OWNER, body or action())
        await self.controller.task
        self.assertEqual(self.controller.current["id"], result["operation"]["id"])
        return self.controller.current

    async def wait_prompt(self):
        for _ in range(100):
            if self.controller.current["prompt"]:
                return self.controller.current["prompt"]
            await asyncio.sleep(.001)
        self.fail("No pairing prompt")

    async def test_read_only_inventory_and_construction(self):
        self.assertEqual(self.model.events, [])
        snapshot = await self.controller.snapshot(OWNER)
        self.assertFalse(snapshot["busy"])
        self.assertIsNone(snapshot["operation"])
        self.assertEqual(self.model.events, ["open", "inventory", "close"])

    async def test_pair_verifies_then_trusts_and_connects(self):
        op = await self.finish()
        self.assertEqual(op["state"], "done")
        self.assertEqual(self.model.events, ["open", "inventory", "agent", "pair", "cancel-pair", "inventory",
                                             "trust", "inventory", "connect", "inventory", "close"])
        self.assertTrue(self.model.device["paired"] and self.model.device["trusted"] and self.model.device["connected"])
        self.assertIsNone(op["prompt"])

    async def test_adapter_swap_between_pairing_steps_blocks_followup_mutation(self):
        for stage in ('pair', 'trust'):
            with self.subTest(stage=stage):
                self.model = Model()
                self.controller = bt.Controller(self.model.backend)
                original = getattr(FakeBackend, stage)
                async def swapped(backend, device):
                    await original(backend, device)
                    backend.model.rows['adapters'][0]['address'] = '00:11:22:33:44:55'
                with patch.object(FakeBackend, stage, swapped):
                    op = await self.finish()
                self.assertEqual(op['state'], 'error')
                self.assertIn('adapter disappeared or changed', op['message'])
                self.assertNotIn('connect', self.model.events)
                if stage == 'pair':
                    self.assertNotIn('trust', self.model.events)
                self.assertEqual(self.model.events[-1], 'close')

    async def test_pair_without_persistent_bond_never_trusts(self):
        self.model.pair_bonded = False
        op = await self.finish()
        self.assertEqual(op["state"], "error")
        self.assertNotIn("trust", self.model.events)
        self.assertNotIn("connect", self.model.events)

    async def test_unknown_bond_persistence_is_not_promoted_to_saved(self):
        self.model.pair_bonded = None
        self.assertEqual((await self.finish())["state"], "error")
        self.assertNotIn("trust", self.model.events)

    async def test_already_connected_still_requests_missing_profiles(self):
        self.model.device.update(paired=True, connected=True)
        self.assertEqual((await self.finish(action("connect")))["state"], "done")
        self.assertIn("connect", self.model.events)

    async def test_pair_connection_failure_preserves_saved_state_and_reports_partial(self):
        self.model.fail = "connect"
        op = await self.finish()
        self.assertEqual(op["state"], "error")
        self.assertIn("Pairing saved", op["message"])
        self.assertTrue(self.model.device["paired"] and self.model.device["trusted"])
        self.assertNotIn("forget", self.model.events)

    async def test_connect_checks_observed_property(self):
        self.model.device["paired"] = True
        self.model.report_connected = False
        op = await self.finish(action("connect"))
        self.assertEqual(op["state"], "error")
        self.assertIn("Connected", op["message"])
        self.assertNotIn("agent", self.model.events)

    async def test_unpaired_connect_never_implicitly_pairs(self):
        op = await self.finish(action("connect"))
        self.assertEqual(op["state"], "error")
        self.assertNotIn("connect", self.model.events)
        self.assertNotIn("pair", self.model.events)

    async def test_stale_adapter_identity_or_missing_device_fail_before_effect(self):
        for body in (action(adapter_address="00:00:00:00:00:00"), action(device=ADAPTER + "/dev_00_00_00_00_00_00")):
            self.model.events.clear()
            self.assertEqual((await self.finish(body))["state"], "error")
            self.assertEqual(self.model.events, ["open", "inventory", "close"])

    async def test_powered_off_adapter_not_automatically_changed(self):
        self.model.rows["adapters"][0]["powered"] = False
        self.assertEqual((await self.finish(action("scan")))["state"], "error")
        self.assertNotIn("start", self.model.events)

    async def test_scan_is_bounded_and_explicitly_releases(self):
        self.assertEqual((await self.finish(action("scan")))["state"], "done")
        self.assertEqual(self.model.events, ["open", "inventory", "start", "stop", "close"])

    async def test_unknown_scan_start_still_releases_private_session(self):
        self.model.fail = "start"
        self.assertEqual((await self.finish(action("scan")))["state"], "error")
        self.assertEqual(self.model.events[-2:], ["stop", "close"])

    async def test_disconnect_preserves_bond_forget_removes_only_selected(self):
        self.model.device.update(paired=True, trusted=True, connected=True)
        self.assertEqual((await self.finish(action("disconnect")))["state"], "done")
        self.assertTrue(self.model.device["paired"] and self.model.device["trusted"])
        self.assertFalse(self.model.device["connected"])
        self.assertEqual((await self.finish(action("forget")))["state"], "done")
        self.assertEqual(self.model.rows["devices"], [])

    async def test_operation_and_prompt_are_private_to_owner_and_answers_expire(self):
        self.model.question = "confirm"
        op = (await self.controller.action(OWNER, action()))["operation"]
        prompt = await self.wait_prompt()
        stranger = await self.controller.snapshot(OTHER)
        self.assertTrue(stranger["busy"])
        self.assertIsNone(stranger["operation"])
        with self.assertRaises(bt.BluetoothError):
            await self.controller.action(OTHER, action("scan"))
        answer = {"action": "answer", "operation": op["id"], "prompt": prompt["id"], "response": "yes"}
        with self.assertRaises(bt.BluetoothError):
            await self.controller.action(OTHER, answer)
        with self.assertRaises(bt.BluetoothError):
            await self.controller.action(OWNER, {**answer, "response": "anything"})
        await self.controller.action(OWNER, answer)
        await self.controller.task
        with self.assertRaises(bt.BluetoothError):
            await self.controller.action(OWNER, answer)
        self.assertEqual(self.controller.current["state"], "done")
        snapshot = await self.controller.snapshot(OWNER)
        self.assertNotIn("owner", snapshot["operation"])
        self.assertIsNone(snapshot["operation"]["prompt"])
        self.assertNotIn("123456", str(snapshot))

    async def test_rejection_cancel_and_timeout_never_trust(self):
        for ending in ("no", "cancel", "timeout"):
            with self.subTest(ending=ending):
                self.model.events.clear()
                self.model.question = "confirm"
                op = (await self.controller.action(OWNER, action()))["operation"]
                prompt = await self.wait_prompt()
                if ending == "no":
                    await self.controller.action(OWNER, {"action": "answer", "operation": op["id"], "prompt": prompt["id"], "response": "no"})
                elif ending == "cancel":
                    with self.assertRaises(bt.BluetoothError):
                        await self.controller.action(OTHER, {"action": "cancel", "operation": op["id"]})
                    await self.controller.action(OWNER, {"action": "cancel", "operation": op["id"]})
                await self.controller.task
                self.assertNotEqual(self.controller.current["state"], "done")
                self.assertIsNone(self.controller.current["prompt"])
                self.assertNotIn("trust", self.model.events)
                self.assertEqual(self.model.events[-2:], ["cancel-pair", "close"])

    async def test_old_agent_callbacks_cannot_modify_a_later_pairing(self):
        await self.finish()
        old_prompt, old_dismiss = self.model.agents[0]
        self.model.device.update(paired=False, bonded=False, trusted=False)
        self.model.question = "confirm"
        await self.controller.action(OWNER, action())
        prompt = await self.wait_prompt()
        old_dismiss()
        self.assertEqual(self.controller.current["prompt"], prompt)
        with self.assertRaises(bt.BluetoothError):
            await old_prompt("confirm", "Stale prompt", "111111")
        self.assertEqual(self.controller.current["prompt"], prompt)
        self.assertFalse(self.controller.answer_future.done())

    async def test_history_is_bounded(self):
        for index in range(40):
            await self.controller.action(f"{index:032x}", action("scan"))
            await self.controller.task
        self.assertEqual(len(self.controller.history), 32)


class HTTPTests(unittest.TestCase):
    def setUp(self):
        self.service = bt.BluetoothService(enabled=False)
        self.patches = [patch.object(server, "DEFAULT_TOKEN", "test-token"), patch.object(server, "BLUETOOTH", self.service)]
        for p in self.patches:
            p.start()
        self.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.worker = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.worker.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.worker.join(2)
        if self.service._loop is not None:
            async def finish_operation():
                if self.service._controller.busy():
                    self.service._controller.task.cancel()
                    await self.service._controller.task
            asyncio.run_coroutine_threadsafe(finish_operation(), self.service._loop).result(3)
            self.service._loop.call_soon_threadsafe(self.service._loop.stop)
            self.service._thread.join(3)
            self.service._loop.close()
        for p in reversed(self.patches):
            p.stop()

    def request(self, method="GET", path="/v1/bluetooth", body=None, token="test-token", session=OWNER):
        conn = http.client.HTTPConnection(*self.httpd.server_address, timeout=3)
        try:
            conn.request(method, path, body=None if body is None else json.dumps(body),
                         headers={"X-Usb-Loom-Token": token, bt.SESSION_HEADER: session})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def test_authentication_precedes_bluetooth_and_query_rejected(self):
        with patch.object(self.service, "snapshot") as snapshot:
            self.assertEqual(self.request(token="bad")[0], 401)
            self.assertEqual(self.request(path="/v1/bluetooth?secret=bad")[0], 400)
        snapshot.assert_not_called()
        self.assertEqual(self.request()[0], 503)
        self.assertIsNone(self.service._loop)

    def test_action_auth_fields_and_disabled_errors_without_radio(self):
        self.assertEqual(self.request("POST", "/v1/bluetooth/actions", action(), token="bad")[0], 401)
        self.assertEqual(self.request("POST", "/v1/bluetooth/actions", action(), session="")[0], 400)
        self.assertEqual(self.request("POST", "/v1/bluetooth/actions", action())[0], 503)
        self.assertEqual(self.request("POST", "/v1/bluetooth/actions?key=bad", action())[0], 400)
        self.assertEqual(self.request("POST", "/v1/bluetooth/actions", {"action": "power"})[0], 400)
        self.assertIsNone(self.service._loop)

    def test_real_receiver_client_http_contract_with_synthetic_hub_backend(self):
        from client.common.bluetooth import BluetoothClient
        model = Model()
        self.service.enabled = True
        self.service.controller_factory = lambda: bt.Controller(model.backend, scan_seconds=.01)
        client = BluetoothClient("http://127.0.0.1:%d" % self.httpd.server_port, "test-token", OWNER)
        snapshot = client.snapshot()
        self.assertFalse(snapshot["devices"][0]["paired"])
        request = action()
        op = client.action(request.pop("action"), **request)
        self.assertEqual(op["state"], "running")
        for _ in range(100):
            snapshot = client.snapshot()
            if not snapshot["busy"]:
                break
            time.sleep(.005)
        self.assertFalse(snapshot["busy"])
        self.assertEqual(snapshot["operation"]["state"], "done")
        self.assertTrue(snapshot["devices"][0]["paired"])
        self.assertTrue(snapshot["devices"][0]["bonded"])
        self.assertTrue(snapshot["devices"][0]["trusted"])
        self.assertTrue(snapshot["devices"][0]["connected"])

    def test_existing_health_does_not_initialize_bluetooth(self):
        self.assertEqual(self.request(path="/v1/health")[0], 200)
        self.assertIsNone(self.service._loop)


if __name__ == "__main__":
    unittest.main()
