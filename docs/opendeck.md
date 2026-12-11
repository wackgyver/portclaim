# OpenDeck device relay — Preview

PortClaim transports the device; **OpenDeck owns profiles, mappings, actions and UI**.
The current bridge targets **AJAZZ AKP03E revision 2 (`0300:3002`) on a Linux hub**.
This is not USB/IP, USB emulation, a new mapper, or hardware qualification.

```text
AJAZZ vendor interface ⇄ isolated hub SDK child ⇄ owner-bound CS/1 lease
                                                 ⇅ input + LCD/brightness
                                      PortClaim OpenDeck provider
                                                 ⇅ OpenAction WebSocket
                                             OpenDeck
```

The keyboard HID interface, MINI, native touchpad and four existing UDP routes are
unchanged. Neither opening PortClaim nor launching OpenDeck captures the AJAZZ.

## Use

1. Run OpenDeck normally from the application launcher.
2. In PortClaim choose **Device controls → StreamDock / AJAZZ → Connect**.
   That click discovers the unique supported AJAZZ and verifies its exact current
   USB connection/generation before claiming. No separate Inspect or profile UI.
   Zero candidates, multiple AJAZZ candidates, another owner, or a failed hub are
   refused before claim; the panel explains what needs attention.
3. Configure buttons/dials in OpenDeck. New device profiles are empty; no WoW
   bindings, macros, dictation, shell commands or automatic sending are imported.
4. **Disconnect** in PortClaim ends the bridge. Hiding PortClaim or selecting a
   different device pane does not disconnect it. Quitting the receiver or OpenDeck
   does. A healthy connection has no idle/session-age cutoff; missing heartbeats,
   transport/output failure or device changes still terminate it. Reconnection
   is always an explicit Connect click, never a background retry.

As with the existing Preview capture, SDK startup sets brightness to 50% and clears
LCD icons. OpenDeck then supplies its brightness and live images. Cleared images
cannot be recovered by rolling back software. Firmware, ROM, boot logos and
persistent device programming are not exposed.

Only one control-surface lease can be active on a hub. The normal panel contains
only Connect/Disconnect and status—no mapping widgets, import/export, event viewer,
WoW board or OpenDeck launcher. Legacy source/private assets remain for recovery,
but the legacy editor is no longer mounted in the receiver. Its per-device keyboard
protection remains installed; global keyboard/dictation settings are unchanged.

General inventory polling is advisory, not the owner of a running connection.
The explicit preflight and provider/CS1 liveness checks enforce availability. In
particular a hub output-failure latch is not misrepresented as lost hardware
qualification. An uncertain write/cleanup still blocks acquisition; do not reset
or reconnect blindly. After inspecting an idle failed worker, recovery may require
an approved hub restart, which can interrupt other routes.

## Installation

Install a native [OpenDeck](https://github.com/nekename/OpenDeck) build appropriate
for the host, then a separate optional Python provider runtime:

```sh
python3 -m venv ~/.local/lib/portclaim/opendeck-runtime
~/.local/lib/portclaim/opendeck-runtime/bin/python -m pip install \
  -r integrations/opendeck/requirements.txt
python3 tools/install_opendeck.py \
  --source /absolute/path/to/portclaim \
  --python ~/.local/lib/portclaim/opendeck-runtime/bin/python
```

The installer creates `~/.config/opendeck/plugins/org.portclaim.device.sdPlugin`
(or `$XDG_CONFIG_HOME/opendeck/plugins/...`). It does not install OpenDeck, install
Python dependencies, activate a device, persist credentials, or overwrite an
existing plugin. Inspect/back up an existing provider before replacing it. The
launcher preserves the selected venv path and removes inherited AppImage loader
variables in the provider child only. Restart OpenDeck after installing/updating
the provider. Normal receiver packaging includes the optional installer/assets;
OpenDeck and its provider dependencies are not main-hub dependencies.

Do **not** install the local-USB AJAZZ plugin for this network device: it expects
local hardware and is not the PortClaim bridge. For a relay-only installation,
OpenDeck's Elgato discovery, automatic launch and statistics can remain disabled.
The device-provider installer installs no action plugins. The separate optional
[PortClaim Controls](opendeck-controls.md) plugin adds drag-and-drop microphone/
camera stream actions with observed LCD state. Third-party action availability
and Wayland/Proton behavior must be assessed separately; replacing the WoW
helpers is not implied.

### Host packaging caveat

Arch's `opendeck 2.14.3-1` was observed requiring `libssl.so.4` / `libcrypto.so.4`
while declaring an unversioned `openssl` dependency. A host with OpenSSL 3 can
therefore satisfy package metadata but fail to launch the binary. Do not upgrade
core libraries or do a partial system upgrade just for this integration. The
official upstream **2.14.3 AppImage** includes compatible libraries and can be
extracted/installed user-locally. Verify the release checksum, add a desktop entry,
and keep a versioned installation/rollback path. This is an upstream portable
installation, not an Arch package tracked by pacman.

## Optional microphone/camera screen buttons

See [PortClaim Controls](opendeck-controls.md) for Microphone and Camera actions,
Toggle/Start/Stop settings, Live/Off/transition/error LCD feedback, coordinated hub/
receiver prerequisites and an inert separate installer. Assign your own keys in
OpenDeck; existing buttons and encoder mappings are not changed. A microphone
Stop cuts the stream but preserves the virtual microphone. LCD state is software
feedback and can freeze on plugin/app/provider failure—not a hardware privacy lamp.

## Optional Omarchy dial commands

See [Omarchy dial controls](omarchy-dials.md) for the inert helper installer,
physical encoder identification, native volume/mute/idle commands, bounded
Sunshine-picture dimming, and AJAZZ brightness/blank settings. Bindings remain in
OpenDeck. No private profile or fixed physical dial order is installed, and the
normal receiver installer does not enable these optional commands.

## Bridge contract

The provider API was inspected against OpenDeck v2.14.3; its device registration,
input/output definitions and plugin manifest schema are identical in v2.14.1.
The manifest owns device namespace `pc` and declares **no actions**.

- Nine buttons become zero-based OpenDeck keypad positions `0..8`.
- Three dial presses/releases become encoder positions `0..2`; signed rotations
  remain `-1` or `+1`. No knob is guessed to be the “large” knob. Native input
  reports are checked for exact length, known active codes and binary press
  states before the pinned SDK parser runs; disagreement terminates capture.
- Six LCD slots correspond to keypad positions `0..5`; the remaining buttons and
  all dials have no display. Images for those non-display controls are ignored.
- OpenDeck inline PNG/JPEG images are bounded, decoded, resized to 64×64, rotated
  clockwise 90°, and encoded as ≤4096-byte JPEGs. Image removal yields black.
- `setBrightness` accepts integers `0..100`; whole-device `setImage` with null
  controller/position/image becomes the reviewed volatile clear command.
- Pre-registration events are drained/validated but **not replayed as actions**.
  Pre-activation holds stay suppressed until their release. Duplicate downs are
  not forwarded. Forwarded holds receive best-effort releases during disconnect.
- Device IDs hash the selected hub/model/USB connection, not the short-lived
  inventory generation. Moving ports/hubs intentionally gives a different ID;
  profiles are not silently reassigned to another device.

PortClaim's UI controls a same-user Linux abstract UNIX socket. Both ends check
peer UID. Hub credentials are sent only over that local connection, held in the
owned HTTP clients, and never written to plugin settings, arguments, or logs.
PortClaim launches OpenDeck with a desktop-environment allowlist rather than
inheriting the receiver's hub token or harness credentials.
This is local-user isolation, not a sandbox against other software under the same
UID. The existing hub token/TLS policy still applies to network transport.

`POST /v1/control-surfaces/output` accepts exactly:

```json
{"lease":"<owner's lease>","command":{"op":"brightness","value":50}}
```

Other commands are `{"op":"images","images":{"1":"<base64 JPEG>"}}` (up to
six slots) and `{"op":"clear"}`. The active ready AKP03E stream owner/session is
required. Images are fully decoded inside the isolated child **before command
writes**. A separate bounded JSON command socket keeps USB operations on the
capture thread; `{"applied":true}` means native calls completed, **not** that
physical pixels were verified. Concurrent commands, wrong owners and stale
leases are rejected. Output uncertainty is terminal, with no retry/replay.

Output coalescing keeps only the latest bounded per-slot images and brightness;
a clear discards older pending images. Inputs are never coalesced or replayed.
Disconnect stops new actions/queued output, drains an already-sent bounded display
operation while still consuming input heartbeats, then closes transport sockets,
deregisters the OpenDeck device and requests lease cancellation. It does not abort
a healthy in-flight write merely because the user clicked Disconnect. Because the release response
acknowledges cancellation rather than completed native cleanup, a bounded
read-only idle/availability check is required before reporting “hub released”.
Unconfirmed cleanup is reported as such; it is never an automatic restart cue.
An already in-flight native write cannot be undone. The worker's heartbeat budget
accounts for its single bounded in-flight output command (one-second ACK deadline
plus a short loop/IPC margin); a following output waits for renewed worker liveness
rather than extending missing-heartbeat grace indefinitely. Input timestamps and
freshness checks are unchanged.
Confirmed cancellation before dispatch does not fabricate output uncertainty;
unknown/dispatched failures remain sticky. Fixed failure categories are logged
without SDK exception contents, credentials or image/action data.

## Validation and limits

```sh
PYTHONDONTWRITEBYTECODE=1 python -m unittest \
  tests.common.test_opendeck tests.linux.test_opendeck_provider \
  tests.linux.test_opendeck_install tests.common.test_control_surface_output \
  tests.hub.test_control_surface_output tests.hub.test_control_surface_output_native
```

Tests cover the provider ABI/data conversion, exact selection, delayed registration,
stop-during-claim, duplicate edges, output failure, cleanup receipts, bounded IPC,
image decoding, native packet plans with fake transport, and package assets.
An actual OpenDeck application can be checked against a fake loopback hub without
opening USB or creating a desktop input sink. Those are software integration
checks, not physical control, display orientation, gaming or action-plugin tests.

Physical correspondence remains **Preview**. No WoW/Proton action compatibility,
real-speech qualification, Windows provider, automatic capture/reconnection, or
replacement for every legacy optional feature is claimed.
