"""Bounded, explicit hub Bluetooth operations. No bus, thread or radio I/O on import.

BlueZ owns bonds/trust. PortClaim owns only one short-lived operation at a time;
its pairing agent and discovery session use a private D-Bus connection that is
closed on every terminal path. Nothing here changes the adapter's security,
power, discoverability, audio routing, or existing USB/HID claim routes.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from concurrent.futures import TimeoutError as FutureTimeout
import copy
import re
import secrets
import threading

SESSION_HEADER = "X-PortClaim-Bluetooth-Session"
ADAPTER = re.compile(r"/org/bluez/hci[0-9]+\Z")
ADDRESS = re.compile(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}\Z")
SESSION = re.compile(r"[0-9a-f]{32}\Z")
SCAN_SECONDS = 20
PAIR_SECONDS = 90
ACTION_SECONDS = 20


class BluetoothError(Exception):
    def __init__(self, message, status=503):
        super().__init__(message)
        self.status = status


def text(value, limit=240):
    return "".join(c for c in str(value)[:limit] if c.isprintable())


def validate_session(session):
    if not isinstance(session, str) or not SESSION.fullmatch(session):
        raise BluetoothError("Bluetooth window session header required", 400)


def validate_action(body):
    if not isinstance(body, dict):
        raise BluetoothError("Bluetooth action must be an object", 400)
    action = body.get("action")
    fields = {
        "scan": {"action", "adapter", "adapter_address"},
        "pair": {"action", "adapter", "adapter_address", "device"},
        "connect": {"action", "adapter", "adapter_address", "device"},
        "disconnect": {"action", "adapter", "adapter_address", "device"},
        "forget": {"action", "adapter", "adapter_address", "device"},
        "cancel": {"action", "operation"},
        "answer": {"action", "operation", "prompt", "response"},
    }
    if not isinstance(action, str) or action not in fields or set(body) != fields[action]:
        raise BluetoothError("Invalid Bluetooth action fields", 400)
    if any(not isinstance(v, str) or len(v) > 256 for v in body.values()):
        raise BluetoothError("Invalid Bluetooth action value", 400)
    if action in {"cancel", "answer"}:
        if not SESSION.fullmatch(body["operation"]):
            raise BluetoothError("Invalid operation ID", 400)
        if action == "answer" and not SESSION.fullmatch(body["prompt"]):
            raise BluetoothError("Invalid prompt ID", 400)
        return action
    if not ADAPTER.fullmatch(body["adapter"]) or not ADDRESS.fullmatch(body["adapter_address"]):
        raise BluetoothError("Select a specific hub Bluetooth adapter", 400)
    if action != "scan":
        suffix = body["device"].removeprefix(body["adapter"] + "/dev_")
        if not body["device"].startswith(body["adapter"] + "/dev_") or not re.fullmatch(r"(?:[0-9A-Fa-f]{2}_){5}[0-9A-Fa-f]{2}", suffix):
            raise BluetoothError("Device does not belong to the selected adapter", 400)
    return action


def bluez_backend():
    # Optional hub-only dependency; a missing module must not break HID startup.
    try:
        from bluetooth_bluez import BlueZBackend
    except ImportError as exc:
        raise BluetoothError("Install hub Bluetooth prerequisites: bluez and python3-dbus-next") from exc
    return BlueZBackend()


class Controller:
    """All state belongs to a single asyncio loop; backend is injectable for tests."""
    def __init__(self, backend_factory=bluez_backend, scan_seconds=SCAN_SECONDS,
                 pair_seconds=PAIR_SECONDS, action_seconds=ACTION_SECONDS):
        self.backend_factory = backend_factory
        self.scan_seconds = scan_seconds
        self.pair_seconds = pair_seconds
        self.action_seconds = action_seconds
        self.history = OrderedDict()
        self.current = None
        self.task = None
        self.answer_future = None

    def _public(self, op):
        return copy.deepcopy({k: v for k, v in op.items() if k != "owner"}) if op else None

    def busy(self):
        return self.task is not None and not self.task.done()

    async def snapshot(self, owner):
        validate_session(owner)
        backend = self.backend_factory()
        try:
            await backend.open()
            inventory = await backend.inventory()
        finally:
            backend.close()
        return {"enabled": True, **inventory, "busy": self.busy(),
                "operation": self._public(self.history.get(owner))}

    async def action(self, owner, body):
        validate_session(owner)
        action = validate_action(body)
        if action in {"cancel", "answer"}:
            op = self.current
            if not self.busy() or not op or op["owner"] != owner or op["id"] != body["operation"]:
                raise BluetoothError("Operation is no longer owned/running; refresh status", 409)
            if action == "cancel":
                self.task.cancel()
                return {"operation": self._public(op)}
            prompt = op["prompt"]
            if not prompt or prompt["id"] != body["prompt"] or not self.answer_future or self.answer_future.done():
                raise BluetoothError("Pairing prompt expired; refresh status", 409)
            value = body["response"]
            kind = prompt["kind"]
            valid = ((kind == "confirm" and value in {"yes", "no"})
                     or (kind == "pin" and 1 <= len(value) <= 16 and all(32 <= ord(c) < 127 for c in value))
                     or (kind == "passkey" and re.fullmatch(r"[0-9]{1,6}", value)))
            if not valid:
                raise BluetoothError("Invalid pairing response", 400)
            self.answer_future.set_result(value)
            return {"operation": self._public(op)}
        if self.busy():
            raise BluetoothError("Another Bluetooth operation is running; wait or cancel your own operation", 409)
        op = {"id": secrets.token_hex(16), "owner": owner, "action": action,
              "state": "running", "message": "Working on the selected hub device…", "prompt": None}
        self.current = op
        self.history[owner] = op
        self.history.move_to_end(owner)
        while len(self.history) > 32:
            self.history.popitem(last=False)
        self.task = asyncio.create_task(self._run(op, dict(body)))
        return {"operation": self._public(op)}

    async def prompt(self, kind, message, value=""):
        op = self.current
        if not self.busy() or op["action"] != "pair":
            raise BluetoothError("No explicit pairing operation", 409)
        if self.answer_future and not self.answer_future.done():
            raise BluetoothError("A pairing question is already pending", 409)
        prompt = {"id": secrets.token_hex(16), "kind": kind, "message": text(message), "value": text(value)}
        op["prompt"] = prompt
        if kind == "display":
            return None
        future = asyncio.get_running_loop().create_future()
        self.answer_future = future
        try:
            response = await future
            if kind == "confirm" and response != "yes":
                raise BluetoothError("Pairing rejected by the user", 409)
            return int(response) if kind == "passkey" else response
        finally:
            if self.answer_future is future:
                self.answer_future = None
            op["prompt"] = None

    def dismiss_prompt(self):
        if self.answer_future and not self.answer_future.done():
            self.answer_future.set_exception(BluetoothError("BlueZ cancelled the pairing question", 409))
        if self.current:
            self.current["prompt"] = None

    async def _run(self, op, body):
        backend = None
        try:
            backend = self.backend_factory()
            # wait_for is available on the hub's Python 3.10+, unlike timeout().
            duration = self.pair_seconds if body["action"] == "pair" else self.action_seconds
            if body["action"] == "scan":
                duration = self.scan_seconds + 10
            message = await asyncio.wait_for(self._execute(backend, body), duration)
            op.update(state="done", message=message)
        except asyncio.CancelledError:
            op.update(state="cancelled", message="Operation cancelled. Changes already applied are not undone; refresh device state.")
        except asyncio.TimeoutError:
            op.update(state="error", message="Bluetooth operation timed out. Outcome may be partial; refresh before another action.")
        except Exception as exc:
            op.update(state="error", message=text(exc) or "Bluetooth unavailable; refresh before another action")
        finally:
            self.dismiss_prompt()
            # Private bus disconnect releases our discovery reference and agent;
            # never stop another app's discovery or make ourselves default agent.
            if backend is not None:
                backend.close()
            op["prompt"] = None

    async def _execute(self, backend, body):
        await backend.open()
        inventory = await backend.inventory()
        adapter_id = body["adapter"]
        adapter = next((a for a in inventory["adapters"] if a["id"] == adapter_id), None)
        if not adapter or adapter["address"].upper() != body["adapter_address"].upper():
            raise BluetoothError("Selected adapter disappeared or changed; refresh and select it again", 409)
        action = body["action"]
        if action != "forget" and not adapter["powered"]:
            raise BluetoothError("Hub adapter is powered off or blocked; enable it on the hub first", 409)
        if action == "scan":
            # Mark possible start before awaiting: a lost reply still needs cleanup.
            try:
                await backend.start_discovery(adapter_id)
                await asyncio.sleep(self.scan_seconds)
            finally:
                await backend.stop_discovery(adapter_id)
            return "Search finished. Select a discovered device to pair; saved devices remain in BlueZ."
        device_id = body["device"]
        device = self._device(inventory, device_id, adapter_id, body['adapter_address'])
        if action == "forget":
            await backend.remove_device(adapter_id, device_id)
            fresh = await backend.inventory()
            if any(d["id"] == device_id and d["paired"] for d in fresh["devices"]):
                raise BluetoothError("Device still reports paired; forget was not verified", 409)
            return "Pairing removed from the hub. Pair again before reconnecting."
        if action == "disconnect":
            await backend.disconnect_device(device_id)
            fresh = await backend.inventory()
            if any(d["id"] == device_id and d["connected"] for d in fresh["devices"]):
                raise BluetoothError("Device still reports connected", 409)
            return "Device disconnected from the hub. Pairing is retained."
        if action == "pair":
            pairing_operation = self.current
            async def selected_prompt(*args):
                if self.current is not pairing_operation:
                    raise BluetoothError("Pairing operation expired", 409)
                return await self.prompt(*args)
            def selected_dismiss():
                if self.current is pairing_operation:
                    self.dismiss_prompt()
            await backend.register_agent(device_id, selected_prompt, selected_dismiss)
            if not device["paired"]:
                try:
                    await backend.pair(device_id)
                finally:
                    # DoesNotExist is harmless after a completed pair. Explicit
                    # cancellation also bounds a Pair call whose reply was lost.
                    await backend.cancel_pairing(device_id)
            device = self._device(await backend.inventory(), device_id, adapter_id, body['adapter_address'])
            if not device["paired"] or device["bonded"] is not True:
                raise BluetoothError("Persistent pairing was not verified (BlueZ must expose Bonded=true); device was not trusted", 409)
            await backend.trust(device_id)
            device = self._device(await backend.inventory(), device_id, adapter_id, body['adapter_address'])
            if not device["trusted"]:
                raise BluetoothError("Pairing exists but saving trust was not verified", 409)
        elif not device["paired"]:
            raise BluetoothError("Pair and save the device before connecting", 409)
        try:
            # Connected may cover only some profiles; an explicit Connect asks
            # BlueZ to connect missing profiles too, including after Pair.
            await backend.connect_device(device_id)
            fresh = self._device(await backend.inventory(), device_id, adapter_id, body['adapter_address'])
            if not fresh["connected"]:
                raise BluetoothError("BlueZ did not report Connected", 409)
        except Exception as exc:
            prefix = "Pairing saved; connection not verified: " if action == "pair" else "Connection not verified: "
            raise BluetoothError(prefix + text(exc)) from exc
        return ("Paired, saved and connected to the hub." if action == "pair" else "Connected to the hub.") + " Headset audio forwarding is not included."

    @staticmethod
    def _device(inventory, device_id, adapter_id, adapter_address):
        # Pair/Trust can await user or D-Bus for seconds. An hci index can be
        # reused meanwhile: path equality alone must not authorize the next step.
        adapter = next((a for a in inventory['adapters'] if a['id'] == adapter_id), None)
        if not adapter or adapter['address'].upper() != adapter_address.upper():
            raise BluetoothError('Selected adapter disappeared or changed; refresh and select it again', 409)
        device = next((d for d in inventory["devices"] if d["id"] == device_id and d["adapter"] == adapter_id), None)
        if device is None:
            raise BluetoothError("Selected device disappeared; search/refresh and select it again", 409)
        return device


class BluetoothService:
    """Thread-safe HTTP facade. Disabled and unused instances are entirely inert."""
    def __init__(self, enabled=False, controller_factory=Controller):
        self.enabled = enabled
        self.controller_factory = controller_factory
        self._lock = threading.Lock()
        self._loop = None
        self._controller = None
        self._thread = None

    def _ensure(self):
        if not self.enabled:
            raise BluetoothError("Hub Bluetooth controls are disabled. Install prerequisites and set USB_LOOM_BLUETOOTH_ENABLED=1 on the hub.")
        with self._lock:
            if self._loop is None:
                self._loop = asyncio.new_event_loop()
                self._controller = self.controller_factory()
                self._thread = threading.Thread(target=self._loop.run_forever, name="hub-bluetooth", daemon=True)
                self._thread.start()

    def _call(self, method, owner, *args):
        validate_session(owner)
        self._ensure()
        future = asyncio.run_coroutine_threadsafe(getattr(self._controller, method)(owner, *args), self._loop)
        try:
            return future.result(timeout=4)
        except FutureTimeout as exc:
            future.cancel()
            raise BluetoothError("Bluetooth request timed out; refresh status before retrying any action", 504) from exc
        except BluetoothError:
            raise
        except Exception as exc:
            raise BluetoothError(text(exc) or "Hub Bluetooth unavailable") from exc

    def snapshot(self, owner):
        return self._call("snapshot", owner)

    def action(self, owner, body):
        validate_action(body)
        return self._call("action", owner, body)
