"""Explicit hub Bluetooth control; no local Bluetooth, redirects, proxies or retries.

Construction performs no I/O. Tokens and per-window session IDs are headers only.
All public failures are ordinary exceptions with bounded, non-secret messages.
"""
from __future__ import annotations

import http.client
import json
import re
from urllib import error, request
from urllib.parse import urlsplit

TOKEN_HEADER = "X-Usb-Loom-Token"
SESSION_HEADER = "X-PortClaim-Bluetooth-Session"
TIMEOUT = 5
MAX_RESPONSE = 1024 * 1024
ACTIONS = {"scan", "pair", "connect", "disconnect", "forget", "cancel", "answer"}


class BluetoothError(Exception):
    """Safe-to-display client failure (never contains transport exception text)."""


class OutcomeUnknown(BluetoothError):
    """A command may have reached the hub. Refresh before another mutation."""


def hub_origin(hub):
    """Accept only an explicit http(s) origin, never URL-carried credentials."""
    try:
        if not isinstance(hub, str) or any(c.isspace() or ord(c) < 32 for c in hub):
            raise ValueError
        url = urlsplit(hub)
        if (url.scheme not in {"http", "https"} or not url.hostname
                or url.username is not None or url.password is not None
                or "?" in hub or "#" in hub or "\\" in hub
                or url.path not in {"", "/"} or url.port == 0):
            raise ValueError
        # Access port to reject malformed/out-of-range values before any request.
        _ = url.port
        return url.scheme + "://" + url.netloc
    except (ValueError, TypeError):
        raise BluetoothError("Hub must be an http(s) origin without credentials, path, query or fragment.") from None


def _string(value, maximum=4096, *, empty=False):
    return isinstance(value, str) and (empty or bool(value)) and len(value) <= maximum


def _path(value):
    return _string(value, 512) and re.fullmatch(r"/(?:[A-Za-z0-9_]+/)*[A-Za-z0-9_]+", value) is not None


def _bad():
    raise BluetoothError("Invalid Bluetooth response. Refresh before retrying.")


def validate_operation(value):
    if not isinstance(value, dict):
        _bad()
    if (not _string(value.get("id"), 256)
            or not _string(value.get("action"), 32) or value["action"] not in ACTIONS
            or not _string(value.get("state"), 32) or value["state"] not in {"running", "done", "error", "cancelled"}
            or not _string(value.get("message"), empty=True) or "prompt" not in value):
        _bad()
    prompt = value["prompt"]
    if prompt is not None:
        if (not isinstance(prompt, dict) or not _string(prompt.get("id"), 256)
                or not _string(prompt.get("kind"), 32) or prompt["kind"] not in {"confirm", "pin", "passkey", "display"}
                or not _string(prompt.get("message"), empty=True)
                or ("value" in prompt and not _string(prompt["value"], 256, empty=True))
                or (prompt.get("kind") == "display" and not _string(prompt.get("value"), 256))
                or value["state"] != "running"):
            _bad()
    return value


def validate_snapshot(value):
    if (not isinstance(value, dict) or value.get("enabled") is not True
            or type(value.get("busy")) is not bool or "operation" not in value
            or not isinstance(value.get("adapters"), list)
            or not isinstance(value.get("devices"), list)
            or len(value["adapters"]) > 64 or len(value["devices"]) > 4096):
        _bad()
    adapters = set()
    for adapter in value["adapters"]:
        if (not isinstance(adapter, dict) or not _path(adapter.get("id"))
                or adapter["id"] in adapters
                or not _string(adapter.get("address"), 128)
                or not _string(adapter.get("name"), 512, empty=True)
                or type(adapter.get("powered")) is not bool
                or type(adapter.get("discovering")) is not bool):
            _bad()
        adapters.add(adapter["id"])
    devices = set()
    for device in value["devices"]:
        if (not isinstance(device, dict) or not _path(device.get("id"))
                or device["id"] in devices or not _path(device.get("adapter")) or device["adapter"] not in adapters
                or not _string(device.get("address"), 128)
                or not _string(device.get("name"), 512, empty=True)
                or not _string(device.get("icon"), 256, empty=True)
                or any(type(device.get(key)) is not bool for key in ("paired", "trusted", "connected"))
                or "bonded" not in device or (device["bonded"] is not None and type(device["bonded"]) is not bool)
                or any(key not in device or (device[key] is not None and type(device[key]) is not int)
                       for key in ("rssi", "battery"))
                or (device["battery"] is not None and not 0 <= device["battery"] <= 100)):
            _bad()
        devices.add(device["id"])
    if value["operation"] is not None:
        validate_operation(value["operation"])
    return value


def validate_answer(kind, response):
    if not isinstance(response, str):
        return False
    if kind == "confirm":
        return response in {"yes", "no"}
    if kind == "pin":
        return 1 <= len(response) <= 16 and all(32 <= ord(c) <= 126 for c in response)
    if kind == "passkey":
        return re.fullmatch(r"[0-9]{1,6}", response) is not None
    return False


def _validate_action(body):
    if not isinstance(body, dict) or not _string(body.get("action"), 32) or body["action"] not in ACTIONS:
        raise BluetoothError("Invalid Bluetooth action.")
    action = body["action"]
    keys = {"action"}
    if action == "scan":
        keys |= {"adapter", "adapter_address"}
    elif action in {"pair", "connect", "disconnect", "forget"}:
        keys |= {"adapter", "adapter_address", "device"}
    elif action == "cancel":
        keys |= {"operation"}
    else:
        keys |= {"operation", "prompt", "response"}
    if set(body) != keys:
        raise BluetoothError("Invalid Bluetooth action fields.")
    for key in keys - {"action", "response"}:
        if not (_path(body[key]) if key in {"adapter", "device"} else _string(body[key], 128 if key == "adapter_address" else 256)):
            raise BluetoothError("Invalid Bluetooth action target.")
    if "response" in body and not validate_answer("pin", body["response"]):
        raise BluetoothError("Invalid Bluetooth prompt response.")
    return body


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never construct a redirected Request carrying either authentication header.
        raise BluetoothError("Bluetooth hub redirects are refused. Check the Hub origin.")


def _http_message(code):
    if code == 404:
        return "This hub does not support Bluetooth control. Update the hub, then Refresh."
    if code == 503:
        return "Bluetooth control is disabled or unavailable on the hub. Enable/check the hub Bluetooth backend."
    if code in {401, 403}:
        return "Bluetooth authorization failed. Check USB_LOOM_TOKEN and the hub configuration."
    if 300 <= code < 400:
        return "Bluetooth hub redirects are refused. Check the Hub origin."
    return "Bluetooth request rejected (HTTP %d). Refresh to check current state." % code


class BluetoothClient:
    def __init__(self, hub, token, session):
        self.origin = hub_origin(hub)
        if (not _string(token, 4096) or any(ord(c) < 33 or ord(c) > 126 for c in token)):
            raise BluetoothError("Set USB_LOOM_TOKEN to use hub Bluetooth control.")
        if not isinstance(session, str) or re.fullmatch(r"[0-9a-f]{32}", session) is None:
            raise BluetoothError("Invalid Bluetooth window session.")
        self._token, self._session = token, session
        # Explicitly ignore environment/system proxies, including platform discovery.
        self._opener = request.build_opener(request.ProxyHandler({}), _NoRedirect())

    def _request(self, body=None):
        mutation = body is not None
        headers = {TOKEN_HEADER: self._token, SESSION_HEADER: self._session, "Accept": "application/json"}
        data = None
        if mutation:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body, ensure_ascii=True).encode("ascii")
        req = request.Request(self.origin + "/v1/bluetooth" + ("/actions" if mutation else ""),
                              data=data, headers=headers, method="POST" if mutation else "GET")
        try:
            with self._opener.open(req, timeout=TIMEOUT) as response:
                if response.status != 200:
                    raise BluetoothError(_http_message(response.status))
                raw = response.read(MAX_RESPONSE)
                if len(raw) >= MAX_RESPONSE:
                    # Do not read a sentinel byte beyond the budget. Reject the
                    # exact boundary too, since truncation cannot be ruled out.
                    raise BluetoothError("Bluetooth response reaches the 1 MiB limit.")
                result = json.loads(raw)
                if mutation:
                    if not isinstance(result, dict) or "operation" not in result:
                        _bad()
                    return validate_operation(result["operation"])
                return validate_snapshot(result)
        except error.HTTPError as exc:
            message = _http_message(exc.code)
            exc.close()
        except BluetoothError as exc:
            message = str(exc)
        except (TimeoutError, OSError, http.client.HTTPException):
            message = "Bluetooth hub request timed out or could not be completed. Check the hub and Refresh."
        except (ValueError, TypeError, RecursionError):
            message = "Invalid Bluetooth response. Refresh before retrying."
        if mutation:
            raise OutcomeUnknown(message + " Command outcome unknown; Refresh before another action.") from None
        raise BluetoothError(message) from None

    def snapshot(self):
        return self._request()

    def action(self, action, **fields):
        return self._request(_validate_action({"action": action, **fields}))
