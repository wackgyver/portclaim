"""Real dbus-next messages on a PRIVATE test bus with a fake BlueZ service.

Never uses DBUS_SYSTEM_BUS_ADDRESS or hardware. Optional dependency is installed
by the hub CI job; plain source tests skip when dbus-next/dbus-daemon is absent.
"""
import asyncio
import gc
import importlib.util
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "hub"))
from tests.hub.test_bluetooth import OWNER, OTHER, ADAPTER, ADDRESS, DEVICE, action
import bluetooth_control as control

AVAILABLE = importlib.util.find_spec("dbus_next") is not None and shutil.which("dbus-daemon") is not None and os.name == "posix"
if AVAILABLE:
    from dbus_next import Message, MessageType, PropertyAccess
    from dbus_next.service import ServiceInterface, dbus_property, method
    from bluetooth_bluez import BlueZBackend, OwnedMessageBus as MessageBus, AGENT, ADAPTER_IFACE, DEVICE as DEVICE_IFACE

    class Adapter(ServiceInterface):
        def __init__(self, bluez):
            super().__init__(ADAPTER_IFACE)
            self.bluez = bluez
            self.discovering = False

        @dbus_property(access=PropertyAccess.READ)
        def Address(self) -> 's':
            return ADDRESS

        @dbus_property(access=PropertyAccess.READ)
        def Alias(self) -> 's':
            return "Fake hub dongle"

        @dbus_property(access=PropertyAccess.READ)
        def Powered(self) -> 'b':
            return True

        @dbus_property(access=PropertyAccess.READ)
        def Discovering(self) -> 'b':
            return self.discovering

        @method()
        def StartDiscovery(self):
            self.bluez.events.append("start")
            self.discovering = True

        @method()
        def StopDiscovery(self):
            self.bluez.events.append("stop")
            self.discovering = False

        @method()
        def RemoveDevice(self, device: 'o'):
            self.bluez.events.append("forget")
            self.bluez.bus.unexport(device)

    class Device(ServiceInterface):
        def __init__(self, bluez):
            super().__init__(DEVICE_IFACE)
            self.bluez = bluez
            self.paired = False
            self.connected = False
            self.trusted = False

        @dbus_property(access=PropertyAccess.READ)
        def Address(self) -> 's':
            return "11:22:33:44:55:66"

        @dbus_property(access=PropertyAccess.READ)
        def Adapter(self) -> 'o':
            return ADAPTER

        @dbus_property(access=PropertyAccess.READ)
        def Alias(self) -> 's':
            return "Fake headset"

        @dbus_property(access=PropertyAccess.READ)
        def Paired(self) -> 'b':
            return self.paired

        @dbus_property(access=PropertyAccess.READ)
        def Bonded(self) -> 'b':
            return self.paired

        @dbus_property(access=PropertyAccess.READ)
        def Connected(self) -> 'b':
            return self.connected

        @dbus_property()
        def Trusted(self) -> 'b':
            return self.trusted

        @Trusted.setter
        def Trusted(self, value: 'b'):
            self.bluez.events.append("trust")
            self.trusted = value

        @method()
        async def Pair(self):
            self.bluez.events.append("pair")
            result = await self.bluez.agent_call("RequestConfirmation", "ou", [DEVICE, 123456])
            if result.message_type != MessageType.ERROR:
                self.paired = True

        @method()
        def CancelPairing(self):
            self.bluez.events.append("cancel-pair")

        @method()
        def Connect(self):
            self.bluez.events.append("connect")
            self.connected = True

        @method()
        def Disconnect(self):
            self.bluez.events.append("disconnect")
            self.connected = False

    class FakeBlueZ(ServiceInterface):
        def __init__(self, bus):
            super().__init__("org.bluez.AgentManager1")
            self.bus = bus
            self.events = []
            self.agent_sender = None
            self.agent_path = None

        def capture_sender(self, msg):
            if msg.message_type == MessageType.METHOD_CALL and msg.member == "RegisterAgent":
                self.agent_sender = msg.sender

        @method()
        def RegisterAgent(self, path: 'o', capability: 's'):
            assert capability == "KeyboardDisplay"
            self.events.append("agent")
            self.agent_path = path

        async def agent_call(self, member, signature, body, bus=None):
            return await asyncio.wait_for((bus or self.bus).call(Message(
                destination=self.agent_sender, path=self.agent_path, interface=AGENT,
                member=member, signature=signature, body=body)), 2)


@unittest.skipUnless(AVAILABLE, "Requires optional dbus-next and dbus-daemon; no system bus used")
class PrivateBusTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.daemon = subprocess.Popen([shutil.which("dbus-daemon"), "--session", "--nofork", "--print-address=1", "--nopidfile"],
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.addCleanup(self.cleanup_daemon)
        if not select.select([self.daemon.stdout], [], [], 3)[0]:
            self.fail("Private D-Bus startup timed out")
        self.address = self.daemon.stdout.readline().strip()
        self.assertTrue(self.address.startswith("unix:"))
        self.bus = await MessageBus(bus_address=self.address).connect()
        await self.bus.request_name("org.bluez")
        self.bluez = FakeBlueZ(self.bus)
        self.adapter = Adapter(self.bluez)
        self.device = Device(self.bluez)
        self.bus.add_message_handler(self.bluez.capture_sender)
        self.bus.export("/org/bluez", self.bluez)
        self.bus.export(ADAPTER, self.adapter)
        self.bus.export(DEVICE, self.device)
        self.controller = control.Controller(lambda: BlueZBackend(lambda: MessageBus(bus_address=self.address)),
                                             scan_seconds=.01, pair_seconds=2, action_seconds=2)

    def cleanup_daemon(self):
        if self.daemon.poll() is None:
            self.daemon.terminate()
            self.daemon.wait(timeout=3)
        self.daemon.stdout.close()

    async def asyncTearDown(self):
        if self.controller.busy():
            self.controller.task.cancel()
            await self.controller.task
        self.bus.disconnect()
        await self.bus.wait_for_disconnect()
        self.bus = None
        gc.collect()
        await asyncio.sleep(.01)

    async def wait_prompt(self):
        for _ in range(200):
            if self.controller.current["prompt"]:
                return self.controller.current["prompt"]
            await asyncio.sleep(.005)
        self.fail(str(self.controller.current))

    async def test_unix_connect_is_deferred_nonblocking_and_cancellable(self):
        loop = asyncio.get_running_loop()
        pending = loop.create_future()
        async def blocked_connect(*args):
            await pending
        with patch.object(loop, "sock_connect", side_effect=blocked_connect) as connect:
            bus = MessageBus(bus_address=self.address)
            connect.assert_not_called()  # Constructor only creates a nonblocking socket.
            try:
                with self.assertRaises(asyncio.TimeoutError):
                    await asyncio.wait_for(bus.connect(), .01)
            finally:
                bus.disconnect()
            self.assertEqual(bus._sock.fileno(), -1)

    async def test_authentication_eof_and_oversized_line_fail_without_spinning(self):
        for payload in (b"", b"x" * 5000):
            with tempfile.TemporaryDirectory() as directory:
                path = str(Path(directory) / "bus")
                async def reject(reader, writer):
                    await reader.read(64)
                    writer.write(payload)
                    await writer.drain()
                    writer.close()
                    await writer.wait_closed()
                fake = await asyncio.start_unix_server(reject, path=path)
                backend = BlueZBackend(lambda: MessageBus(bus_address="unix:path=" + path))
                try:
                    with self.assertRaises(control.BluetoothError):
                        await asyncio.wait_for(backend.open(), .5)
                    self.assertIsNone(backend.bus)
                finally:
                    backend.close()
                    fake.close()
                    await fake.wait_closed()

    async def test_inventory_and_scan_roundtrip_on_private_bus(self):
        data = await self.controller.snapshot(OWNER)
        self.assertEqual(data["adapters"][0]["address"], ADDRESS)
        self.assertFalse(data["devices"][0]["paired"])
        self.assertEqual(self.bluez.events, [])
        await self.controller.action(OWNER, action("scan"))
        await self.controller.task
        self.assertEqual(self.controller.current["state"], "done")
        self.assertEqual(self.bluez.events, ["start", "stop"])
        self.assertFalse(self.adapter.discovering)

    async def test_pair_prompt_trust_connect_and_disconnect_roundtrip(self):
        op = (await self.controller.action(OWNER, action()))["operation"]
        prompt = await self.wait_prompt()
        self.assertEqual(prompt["value"], "123456")
        await self.controller.action(OWNER, {"action": "answer", "operation": op["id"], "prompt": prompt["id"], "response": "yes"})
        await self.controller.task
        self.assertEqual(self.controller.current["state"], "done", str(self.controller.current))
        self.assertTrue(self.device.paired and self.device.trusted and self.device.connected)
        self.assertEqual(self.bluez.events, ["agent", "pair", "cancel-pair", "trust", "connect"])
        await self.controller.action(OWNER, action("disconnect"))
        await self.controller.task
        self.assertFalse(self.device.connected)
        self.assertTrue(self.device.paired)

    async def test_unselected_device_and_spoofed_bluez_sender_rejected(self):
        await self.controller.action(OWNER, action())
        await self.wait_prompt()
        result = await self.bluez.agent_call("RequestAuthorization", "o", [ADAPTER + "/dev_00_00_00_00_00_00"])
        self.assertEqual(result.error_name, "org.bluez.Error.Rejected")
        rogue = await MessageBus(bus_address=self.address).connect()
        try:
            result = await self.bluez.agent_call("RequestAuthorization", "o", [DEVICE], bus=rogue)
            self.assertEqual(result.error_name, "org.bluez.Error.Rejected")
            self.assertIsNone((await self.controller.snapshot(OTHER))["operation"])
        finally:
            rogue.disconnect()
            await rogue.wait_for_disconnect()
        op = self.controller.current
        await self.controller.action(OWNER, {"action": "answer", "operation": op["id"],
                                            "prompt": op["prompt"]["id"], "response": "no"})
        await self.controller.task
        self.assertFalse(self.device.trusted)
        self.assertEqual(op["state"], "error")


if __name__ == "__main__":
    unittest.main()
