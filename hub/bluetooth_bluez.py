"""Optional Linux BlueZ D-Bus transport (dbus-next 0.2.3).

Only imported after explicit Bluetooth use. No bluetoothctl parsing, shell,
default-agent takeover, adapter security changes, or filesystem bond storage.
API: org.bluez.{Adapter1,Device1,Agent1,AgentManager1}, ObjectManager.
"""
import asyncio
import inspect
import socket

from dbus_next import DBusError, Message, MessageType, Variant
from dbus_next.aio import MessageBus
from dbus_next.service import ServiceInterface, method

from bluetooth_control import ADAPTER, BluetoothError, text

AGENT_PATH = "/org/portclaim/BluetoothAgent"
AGENT = "org.bluez.Agent1"
DEVICE = "org.bluez.Device1"
ADAPTER_IFACE = "org.bluez.Adapter1"
PROPERTIES = "org.freedesktop.DBus.Properties"
REJECTED = "org.bluez.Error.Rejected"


class OwnedMessageBus(MessageBus):
    """Close descriptors deterministically with pinned dbus-next 0.2.3.

    That release's disconnect only shutdown()s the socket; _finalize removes
    loop watchers but leaves socket/file wrappers to GC. Polling must not leak
    descriptors between collections. Kept here, tested on a private bus.
    """
    def _setup_socket(self):
        # Base construction normally performs a blocking connect(). Support
        # only local Unix buses and defer connection until the timed coroutine.
        if len(self._bus_address) != 1 or self._bus_address[0][0] != "unix":
            raise BluetoothError("Bluetooth requires one local Unix system bus")
        options = self._bus_address[0][1]
        self._socket_address = options.get("path") or ("\0" + options["abstract"] if "abstract" in options else None)
        if self._socket_address is None:
            raise BluetoothError("Invalid local D-Bus address")
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.setblocking(False)
        self._stream = self._sock.makefile("rwb")
        self._fd = self._sock.fileno()

    async def connect(self):
        await self._loop.sock_connect(self._sock, self._socket_address)
        return await super().connect()

    async def _auth_readline(self):
        # 0.2.3 loops forever on EOF; fail closed and bound the handshake line.
        line = bytearray()
        while not line.endswith(b"\r\n"):
            chunk = await self._loop.sock_recv(self._sock, 2)
            if not chunk:
                raise EOFError("D-Bus disconnected during authentication")
            line.extend(chunk)
            if len(line) > 4096:
                raise BluetoothError("D-Bus authentication line too long")
        return line[:-2].decode("ascii")

    def _finalize(self, err=None):
        try:
            super()._finalize(err)
            # A backend can lose BlueZ while no call is waiting on this future.
            if self._disconnect_future.done() and not self._disconnect_future.cancelled():
                self._disconnect_future.exception()
        finally:
            self._stream.close()
            self._sock.close()

    def disconnect(self):
        # Closing after watcher removal also works if connect/auth never finished.
        self._user_disconnect = True
        self._finalize()


class PairingAgent(ServiceInterface):
    def __init__(self, device, prompt, dismiss):
        super().__init__(AGENT)
        self.device = device
        self.prompt = prompt
        self.dismiss = dismiss
        self.active = True

    def check(self, device):
        if not self.active or device != self.device:
            raise DBusError(REJECTED, "No explicit pairing for this device")

    async def ask(self, device, kind, message, value=""):
        self.check(device)
        try:
            return await self.prompt(kind, message, value)
        except (BluetoothError, asyncio.CancelledError):
            raise DBusError(REJECTED, "Pairing question rejected or cancelled") from None

    @method()
    def Release(self):
        self.active = False
        self.dismiss()

    @method()
    def Cancel(self):
        self.dismiss()

    @method()
    async def RequestPinCode(self, device: 'o') -> 's':
        return await self.ask(device, "pin", "Enter the PIN for the selected device.")

    @method()
    async def RequestPasskey(self, device: 'o') -> 'u':
        return await self.ask(device, "passkey", "Enter the six-digit passkey shown on the selected device.")

    @method()
    async def RequestConfirmation(self, device: 'o', passkey: 'u'):
        await self.ask(device, "confirm", "Does this code match the selected device?", f"{passkey:06d}")

    @method()
    async def RequestAuthorization(self, device: 'o'):
        await self.ask(device, "confirm", "Allow pairing with the selected device?")

    @method()
    async def AuthorizeService(self, device: 'o', uuid: 's'):
        await self.ask(device, "confirm", "Allow this service on the selected device?", text(uuid))

    @method()
    async def DisplayPinCode(self, device: 'o', pincode: 's'):
        await self.ask(device, "display", "Type this PIN on the selected device, then press Enter.", pincode)

    @method()
    async def DisplayPasskey(self, device: 'o', passkey: 'u', entered: 'q'):
        await self.ask(device, "display", f"Type this passkey on the selected device ({entered} digits entered), then Enter.", f"{passkey:06d}")


def unpack(value):
    if isinstance(value, Variant):
        return unpack(value.value)
    if isinstance(value, dict):
        return {k: unpack(v) for k, v in value.items()}
    if isinstance(value, list):
        return [unpack(v) for v in value]
    return value


def inventory_rows(objects):
    adapters = []
    devices = []
    for path, interfaces in objects.items():
        if ADAPTER_IFACE in interfaces and ADAPTER.fullmatch(path):
            props = interfaces[ADAPTER_IFACE]
            adapters.append({"id": path, "address": text(props.get("Address", "")),
                             "name": text(props.get("Alias") or props.get("Name") or path),
                             "powered": props.get("Powered") is True,
                             "discovering": props.get("Discovering") is True})
    adapter_ids = {a["id"] for a in adapters}
    for path, interfaces in objects.items():
        props = interfaces.get(DEVICE)
        if props is None or props.get("Adapter") not in adapter_ids:
            continue
        address = text(props.get("Address", ""))
        devices.append({"id": path, "adapter": props["Adapter"], "address": address,
                        "name": text(props.get("Alias") or props.get("Name") or address),
                        "paired": props.get("Paired") is True,
                        "bonded": props.get("Bonded") if type(props.get("Bonded")) is bool else None,
                        "trusted": props.get("Trusted") is True,
                        "connected": props.get("Connected") is True,
                        "icon": text(props.get("Icon", "")),
                        "rssi": props.get("RSSI"),
                        "battery": interfaces.get("org.bluez.Battery1", {}).get("Percentage")})
    if len(adapters) > 32 or len(devices) > 1024:
        raise BluetoothError("Hub Bluetooth inventory is too large to display safely")
    return {"adapters": sorted(adapters, key=lambda a: a["id"]),
            "devices": sorted(devices, key=lambda d: (not d["paired"], d["name"], d["id"]))}


class BlueZBackend:
    def __init__(self, bus_factory=None):
        self.bus_factory = bus_factory or (lambda: OwnedMessageBus(bus_address="unix:path=/run/dbus/system_bus_socket"))
        self.bus = None
        self.owner = None
        self.agent = None
        self.agent_tasks = set()

    async def open(self):
        try:
            self.bus = self.bus_factory()
            await asyncio.wait_for(self.bus.connect(), 3)
            reply = await self._call("/org/freedesktop/DBus", "org.freedesktop.DBus", "GetNameOwner",
                                     "s", ["org.bluez"], destination="org.freedesktop.DBus")
            self.owner = reply[0]
            self.bus.add_message_handler(self._guard_agent)
        except Exception as exc:
            self.close()
            raise BluetoothError("Cannot reach BlueZ on the hub system bus; check bluetooth.service and D-Bus permissions") from exc

    def _guard_agent(self, message):
        # dbus-next exported methods otherwise receive no sender metadata.
        # Only the exact BlueZ owner from this private connection may call us.
        if message.message_type != MessageType.METHOD_CALL or message.path != AGENT_PATH:
            return None
        if message.sender != self.owner:
            return Message.new_error(message, REJECTED, "Only BlueZ may call the pairing agent")
        if message.interface != AGENT:
            return None  # Standard introspection remains available to BlueZ.
        signatures = {"Release": ("", ""), "Cancel": ("", ""), "RequestPinCode": ("o", "s"),
                      "RequestPasskey": ("o", "u"), "RequestConfirmation": ("ou", ""),
                      "RequestAuthorization": ("o", ""), "AuthorizeService": ("os", ""),
                      "DisplayPinCode": ("os", ""), "DisplayPasskey": ("ouq", "")}
        expected = signatures.get(message.member)
        if not self.agent or not expected or message.signature != expected[0] or len(self.agent_tasks) >= 4:
            return Message.new_error(message, REJECTED, "Invalid or unavailable pairing request")
        task = asyncio.create_task(self._reply_agent(message, expected[1]))
        self.agent_tasks.add(task)
        task.add_done_callback(self.agent_tasks.discard)
        return True

    async def _reply_agent(self, message, signature):
        # dbus-next 0.2.3's async exported-method callback re-raises DBusError
        # after sending it and does not observe send failures on disconnect.
        # Dispatch this small allowlist ourselves, keeping exported introspection.
        bus = self.bus
        try:
            method_fn = getattr(self.agent, message.member).__wrapped__
            result = method_fn(self.agent, *message.body)
            if inspect.isawaitable(result):
                result = await result
            reply = Message.new_method_return(message, signature, [] if not signature else [result])
        except asyncio.CancelledError:
            return  # Operation cleanup disconnected the private agent bus.
        except Exception:
            reply = Message.new_error(message, REJECTED, "Pairing request rejected or cancelled")
        if self.bus is bus:
            try:
                await bus.send(reply)
            except (OSError, EOFError):
                pass  # Requester disconnected; no approval was fabricated.

    async def _call(self, path, interface, member, signature="", body=None, *, timeout=3, destination=None, ignore=()):
        if self.bus is None:
            raise BluetoothError("Hub Bluetooth connection is closed")
        try:
            reply = await asyncio.wait_for(self.bus.call(Message(
                destination=destination or self.owner, path=path, interface=interface,
                member=member, signature=signature, body=body or [])), timeout)
        except asyncio.TimeoutError:
            raise BluetoothError(f"BlueZ {member} timed out; outcome may be partial") from None
        if reply.message_type == MessageType.ERROR:
            if reply.error_name in ignore:
                return []
            # Do not echo service error bodies: they can contain PINs or other
            # uncontrolled strings. The standard error name is enough to act on.
            name = text(reply.error_name).rsplit(".", 1)[-1]
            raise BluetoothError(f"BlueZ {member}: {name}. Refresh before retrying.")
        return unpack(reply.body)

    async def inventory(self):
        result = await self._call("/", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects")
        return inventory_rows(result[0])

    async def register_agent(self, device, prompt, dismiss):
        self.agent = PairingAgent(device, prompt, dismiss)
        self.bus.export(AGENT_PATH, self.agent)
        await self._call("/org/bluez", "org.bluez.AgentManager1", "RegisterAgent", "os", [AGENT_PATH, "KeyboardDisplay"])
        # Deliberately NOT RequestDefaultAgent: no incoming/unselected pairing.

    async def start_discovery(self, adapter):
        await self._call(adapter, ADAPTER_IFACE, "StartDiscovery")

    async def stop_discovery(self, adapter):
        await self._call(adapter, ADAPTER_IFACE, "StopDiscovery", ignore=("org.bluez.Error.NotReady", "org.bluez.Error.NotAuthorized"))

    async def pair(self, device):
        await self._call(device, DEVICE, "Pair", timeout=85)

    async def cancel_pairing(self, device):
        await self._call(device, DEVICE, "CancelPairing", ignore=("org.bluez.Error.DoesNotExist",))

    async def trust(self, device):
        await self._call(device, PROPERTIES, "Set", "ssv", [DEVICE, "Trusted", Variant("b", True)])

    async def connect_device(self, device):
        await self._call(device, DEVICE, "Connect", timeout=15, ignore=("org.bluez.Error.AlreadyConnected",))

    async def disconnect_device(self, device):
        await self._call(device, DEVICE, "Disconnect", timeout=15, ignore=("org.bluez.Error.NotConnected",))

    async def remove_device(self, adapter, device):
        await self._call(adapter, ADAPTER_IFACE, "RemoveDevice", "o", [device])

    def close(self):
        for task in tuple(self.agent_tasks):
            task.cancel()
        if self.agent:
            self.agent.active = False
            self.agent.dismiss()
            self.agent = None
        if self.bus is not None:
            bus, self.bus = self.bus, None
            # Disconnect drops only this client's discovery/agent registrations.
            bus.disconnect()
