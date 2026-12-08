"""Read-only MINI 1189:8890 USB inventory from cached sysfs descriptors.

No /dev access, grabs, driver binding, report probing, configuration writes or
startup capture. Matching VID/PID is identification evidence, not a trust grant.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
import re

MAX_DESCRIPTOR = 16384


def _text(path: Path, maximum=128) -> str:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as stream:
            value = stream.read(maximum)
    except FileNotFoundError:
        return ""
    return "".join(c for c in value.strip() if c.isprintable())


def parse_interfaces(data: bytes) -> list[dict]:
    """Bounded descriptor walk. This does not validate firmware compatibility."""
    if not data or len(data) > MAX_DESCRIPTOR:
        raise ValueError("Invalid descriptor size")
    offset = 0
    interfaces = []
    current = None
    while offset < len(data):
        if offset + 2 > len(data):
            raise ValueError("Truncated descriptor")
        length, kind = data[offset:offset + 2]
        if length < 2 or offset + length > len(data):
            raise ValueError("Invalid descriptor length")
        item = data[offset:offset + length]
        if kind == 4:
            if length < 9 or len(interfaces) >= 64:
                raise ValueError("Invalid interface descriptor")
            current = {"number": item[2], "alternate": item[3], "class": item[5],
                       "subclass": item[6], "protocol": item[7], "endpoints": []}
            interfaces.append(current)
        elif kind == 5:
            if length < 7 or current is None or len(current["endpoints"]) >= 16:
                raise ValueError("Invalid endpoint descriptor")
            current["endpoints"].append(item[2])
        offset += length
    return interfaces


def snapshot(root: Path | None = None) -> dict:
    root = Path("/sys/bus/usb/devices") if root is None else Path(root)
    devices = []
    # Bound discovery too, rather than silently returning a partial success.
    entries = []
    for entry in root.iterdir():
        entries.append(entry)
        if len(entries) > 1024:
            raise ValueError("USB inventory exceeds limit")
    for entry in sorted(entries):
        if re.fullmatch(r"[0-9]+-[0-9]+(?:\.[0-9]+)*", entry.name) is None:
            continue
        if (_text(entry / "idVendor", 8).lower(), _text(entry / "idProduct", 8).lower()) != ("1189", "8890"):
            continue
        if len(devices) >= 16:
            raise ValueError("Too many matching mini keyboards")
        with (entry / "descriptors").open("rb") as stream:
            data = stream.read(MAX_DESCRIPTOR + 1)
        interfaces = parse_interfaces(data)
        # Verify the cached device descriptor belongs to the candidate too.
        if len(data) < 18 or data[:2] != b"\x12\x01" or data[8:12] != bytes.fromhex("89119088"):
            raise ValueError("USB identity changed during discovery")
        devices.append({"connection_id": entry.name,
                        "manufacturer": _text(entry / "manufacturer"),
                        "product": _text(entry / "product"),
                        "descriptor_sha256": hashlib.sha256(data).hexdigest(),
                        "interfaces": interfaces})
    return {"schema": 1, "device": "1189:8890", "programming_allowed": False,
            "forwarding_available": False, "devices": devices}
