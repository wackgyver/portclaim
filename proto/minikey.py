"""MINI 1189:8890 mapping model and INERT vendor-report previews.

Recovered from MINI KeyBoard.exe SHA-256
4ae53d3a40921e4f57444c489fa1b38fe91a2e907feda17630450fc97a7cd7b1.
No device transport, report-ID probing, firmware verification or execution.
Eight-byte data prefixes below are NOT a validated USB transfer envelope.
"""
from __future__ import annotations

import hashlib

VID, PID = "1189", "8890"
SCHEMA = 1
CONTROLS = (
    ("button_1", "Button 1 (left)", 1),
    ("button_2", "Button 2 (middle)", 2),
    ("button_3", "Button 3 (right)", 3),
    ("dial_left", "Dial — left rotation", 13),
    ("dial_press", "Dial — press (if supported)", 14),
    ("dial_right", "Dial — right rotation", 15),
)
ACTIONS = {
    "unchanged": "Leave unchanged",
    "previous": "Previous track",
    "play_pause": "Play / pause",
    "next": "Next track",
    "mute": "Mute",
    "volume_down": "Volume down",
    "volume_up": "Volume up",
}
VARIANTS = ("unverified", "report0", "report2", "report3")
# MULKey handlers: bytes placed at Data_Send_Buff[5:7].
MEDIA_BYTES = {
    "report0": {"play_pause": (0x40, 0), "previous": (0x80, 0), "next": (0, 1),
                "mute": (4, 0), "volume_up": (2, 0), "volume_down": (1, 0)},
    "report2": {"play_pause": (0, 4), "previous": (0, 11), "next": (0, 10),
                "mute": (0, 1), "volume_up": (0x40, 0), "volume_down": (0x80, 0)},
    "report3": {"play_pause": (0xCD, 0), "previous": (0xB6, 0), "next": (0xB5, 0),
                "mute": (0xE2, 0), "volume_up": (0xE9, 0), "volume_down": (0xEA, 0)},
}
# Exact descriptors observed on the selected device. Not a VID/PID-wide trust
# rule: other descriptor bytes are unsupported until independently reviewed.
USB_DESCRIPTOR_SHA256 = "32b5f5f7079bd94d5afa79664052b59c06782ea37ca5007534c8585cf171bf9d"
CONFIG_REPORT_DESCRIPTOR = bytes.fromhex(
    "0600ff0901a1018503090215002600ff750895408106"
    "090215002600ff750895409106c0"
)
CONFIG_REPORT_SHA256 = "52dcb0a84c52038effacf2789cb4ecbe70c20deeb5086fe9f4b4c139762a2a1c"
NOTICE = (
    "Offline plan — proposed settings, not device readback or a backup. "
    "Choosing a protocol candidate does not authorize writes. Live operations "
    "require an exact target, report3/layer 1, prepare and explicit confirmation. "
    "Restoration and untested slot/direction/action combinations remain unverified."
)


class MiniKeyError(ValueError):
    """Bounded, user-displayable validation error."""


def default_profile() -> dict:
    return {"schema": SCHEMA, "device": f"{VID}:{PID}", "layer": 1,
            "variant": "unverified", "bindings": {
                "button_1": "previous", "button_2": "play_pause", "button_3": "next",
                "dial_left": "volume_down", "dial_press": "unchanged", "dial_right": "volume_up",
            }}


def validate_profile(value) -> dict:
    """Reject extras, coercions, unknown actions and falsely trusted profiles."""
    if not isinstance(value, dict) or set(value) != {"schema", "device", "layer", "variant", "bindings"}:
        raise MiniKeyError("Invalid mini-keyboard profile fields.")
    if type(value["schema"]) is not int or value["schema"] != SCHEMA or value["device"] != f"{VID}:{PID}":
        raise MiniKeyError("Unsupported profile schema or device; expected MINI 1189:8890.")
    if type(value["layer"]) is not int or value["layer"] not in (1, 2, 3):
        raise MiniKeyError("Layer must be 1, 2 or 3.")
    if not isinstance(value["variant"], str) or value["variant"] not in VARIANTS:
        raise MiniKeyError("Unknown candidate protocol variant.")
    bindings = value["bindings"]
    if not isinstance(bindings, dict) or set(bindings) != {key for key, _, _ in CONTROLS}:
        raise MiniKeyError("Profile must explicitly contain all six control slots.")
    if any(not isinstance(action, str) or action not in ACTIONS for action in bindings.values()):
        raise MiniKeyError("Only the listed media actions or Leave unchanged are supported.")
    if value["variant"] == "report0" and value["layer"] != 1:
        raise MiniKeyError("The report0 candidate has no layer selector; use layer 1 for this preview.")
    return {**value, "bindings": dict(bindings)}


def preview(value) -> dict:
    """Compile reviewed byte prefixes, never send them or assert compatibility."""
    profile = validate_profile(value)
    variant, layer = profile["variant"], profile["layer"]
    frames = []
    if variant != "unverified":
        report_id = int(variant[-1])
        for control, _, slot in CONTROLS:
            action = profile["bindings"][control]
            if action == "unchanged":
                continue  # Omission is not a 'disable' command.
            def frame(purpose, prefix):
                frames.append({"control": control, "slot": slot, "purpose": purpose,
                               "report_id": report_id,
                               "data_prefix_hex": bytes(prefix).ljust(8, b"\0").hex(" ")})
            if report_id:
                frame("select-layer", (0xA1, layer))
            # Download_Click: [slot, (layer << 4) | media_type, low, high, ...].
            kind = 2 if not report_id else (layer << 4) | 2
            frame("set-media-mapping", (slot, kind, *MEDIA_BYTES[variant][action]))
            frame("save-configuration", (0xAA, 0xAA))
    return {"schema": SCHEMA, "status": "offline-unverified", "programming_allowed": False,
            "notice": NOTICE, "profile": profile, "frames": frames}


def configuration_contract(usb_descriptor: bytes, report_descriptor: bytes) -> dict:
    """Recognize the observed descriptor pair, NOT firmware semantics or consent.

    The interface-1 report descriptor declares ID 3, 8-bit items, count 64 for
    both Input and Output. The USB descriptor advertises interrupt OUT 0x02,
    max packet 64. A full report is 65 bytes, so it exceeds one endpoint packet.
    Transfer completion/fragmentation must be tested; never truncate to 64 bytes.
    """
    if (type(usb_descriptor) is not bytes or len(usb_descriptor) != 127
            or hashlib.sha256(usb_descriptor).hexdigest() != USB_DESCRIPTOR_SHA256
            or type(report_descriptor) is not bytes
            or report_descriptor != CONFIG_REPORT_DESCRIPTOR):
        raise MiniKeyError("Unrecognized configuration descriptors; no report envelope generated.")
    return {"status": "descriptor-match-only", "interface": 1, "report_id": 3,
            "output_data_bytes": 64, "report_bytes": 65, "endpoint_out": 2,
            "endpoint_max_packet": 64, "firmware_semantics_verified": False,
            "programming_allowed": False}


def report3_buffers(value, usb_descriptor: bytes, report_descriptor: bytes) -> tuple[bytes, ...]:
    """Construct descriptor-sized candidate reports without opening any transport.

    A returned byte buffer is not an approval, a successful transfer or a verified
    mapping. Keep the exact-current-device/confirmation gate at the hub
    operation boundary. This function has no device discovery or write fallback.
    """
    contract = configuration_contract(usb_descriptor, report_descriptor)
    profile = validate_profile(value)
    if profile["variant"] != "report3":
        raise MiniKeyError("The observed descriptor pair supports only the report3 envelope.")
    return tuple(bytes([contract["report_id"]]) + bytes.fromhex(frame["data_prefix_hex"]).ljust(
        contract["output_data_bytes"], b"\0") for frame in preview(profile)["frames"])


def button1_canary(action: str, usb_descriptor: bytes, report_descriptor: bytes) -> dict:
    """A narrowly specified, inert first-write proposal: button 1, layer 1 only.

    This sends a layer-selection prefix and a persistent save command. Whether
    the prefix selects a programming bank or the active input layer is unverified.
    Other controls are omitted, not backed up or asserted to remain unchanged.
    There is no transfer API, implicit rollback or automatic retry here.
    """
    if not isinstance(action, str) or action not in MEDIA_BYTES["report3"]:
        raise MiniKeyError("Canary requires one supported media action.")
    profile = default_profile()
    profile["variant"] = "report3"
    profile["bindings"] = {key: "unchanged" for key, _, _ in CONTROLS}
    profile["bindings"]["button_1"] = action
    reports = report3_buffers(profile, usb_descriptor, report_descriptor)
    return {"status": "proposed-not-executed", "programming_allowed": False,
            "profile": profile, "reports_hex": [report.hex(" ") for report in reports],
            "effects": ["send layer-1 selection prefix; active-layer effect unverified",
                        f"assign vendor slot 1 to {action}",
                        "send persistent configuration-save command"],
            "limitations": ["No device configuration readback or verified restoration",
                            "Save-command persistence scope is not hardware-verified",
                            "USB completion would not prove mapping or power-cycle persistence",
                            "On failure stop; do not automatically retry or switch report variants"]}
