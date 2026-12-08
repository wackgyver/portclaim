# Hub Bluetooth controls

**Hub Bluetooth** in the Receiver manages devices through a Bluetooth dongle
attached to the **hub**, not the Receiver's local Bluetooth controller. It is a
separate explicit control window, not a new USB/HID claim or a bulk Connect action.

## Daily use

1. Open **Hub Bluetooth**. The displayed Hub origin is frozen for that window.
   Close the window before switching to another hub.
2. **Refresh** reads BlueZ's adapters, known devices and saved pairings. It does
   not scan, pair, connect, power on an adapter, or claim an input device.
3. Select the intended adapter. One adapter can be preselected; multiple adapters
   require an explicit choice. Its address is checked again on every mutation so
   reusing an `hci` index after a dongle swap cannot silently change the target.
   Pair/save also rechecks that address after Pair and Trust before proceeding to
   the next step. These separate D-Bus calls are not an atomic transaction;
   unplugging during an operation requires Refresh, not an automatic retry.
4. Put the remote device into pairing mode, then **Search (20s)**. Select the
   intended device by its name **and address**. BlueZ's known-device list can
   contain cached devices that are not currently reachable; RSSI is not a
   guarantee that a device is still present.
5. **Pair & save** performs an explicit pair, shows any code/PIN/authorization
   question, verifies `Paired` and `Bonded`, sets/verifies `Trusted`, then asks
   BlueZ to connect its supported profiles. A completed pair with failed trust
   or connection is reported as partial; no automatic forget/re-pair occurs.
6. Saved devices remain in BlueZ across Receiver exits. Select **Connect** to
   reconnect. It also asks for missing profiles on an already connected device.
   **Disconnect** retains pairing. **Forget** removes the hub's pairing/trust
   and may disconnect the device. Both interruptive actions require confirmation.

BlueZ owns the bond keys and trust state in its normal protected storage. The
Receiver stores no pairing database or keys. Pairing state, verified persistent
bond state and trust are distinct: a missing `Bonded` property is **unknown**, not
proof that a pairing was saved. Such a hub cannot complete the verified save
path until its BlueZ exposes `Bonded=true`; existing paired devices can still be
listed, connected, disconnected or forgotten.

Device-initiated reconnection depends on BlueZ and the device. PortClaim does
not promise automatic reconnection, run a reconnect loop, or connect all saved
devices on Receiver startup. Unplugged/powered-off adapters fail with a visible
error; the app does not change rfkill, adapter power or global security settings.

## Headsets: control is not audio forwarding

Pairing a headset to the hub does **not** make it a local Receiver audio output.
This feature does not send workstation audio to the hub, create an audio sink,
change audio defaults, or implement a headset microphone stream. The hub also
needs an appropriate audio/profile service before a headset's audio profiles can
connect; without it, pairing can succeed while Connect reports a profile error.
`Connected` can cover only some Bluetooth profiles, not audible sound.

Workstation → hub audio transport and explicit output/profile selection are
separate work. Existing microphone transport runs hub → Receiver and is not a
headphone output path. For an already-supported Bluetooth input device (such as
the Magic Trackpad), BlueZ connection makes it available to the hub's existing
capture logic; it does not automatically change the active Receiver claim.
See [native touchpad setup](native-touchpad.md).

## Runtime and security boundaries

- Disabled unless the **hub** has `USB_LOOM_BLUETOOTH_ENABLED=1` exactly.
- Optional hub dependency: BlueZ and **dbus-next 0.2.3** (`python3-dbus-next` on
  Debian). An existing flat hub installation can instead keep the pinned pure-
  Python wheel's `dbus_next/` package and matching `.dist-info/` privately in
  `/usr/local/lib/usb-loom/`, avoiding unrelated distribution-library upgrades.
  Verify the wheel and preserve root ownership; do not modify system Python or
  use `--break-system-packages`. The Receiver needs only its existing Python/Tk
  dependencies. Hub startup and ordinary HID requests neither import dbus-next
  nor start a Bluetooth thread.
- The transport connects only to `/run/dbus/system_bus_socket`. Its small
  `OwnedMessageBus` adapter defers Unix socket connection into a timed coroutine,
  rejects authentication EOF/oversized lines, closes descriptors deterministically,
  and handles Agent replies without the dependency's unobserved async-error path.
  This deliberately touches pinned dependency internals; changes to dbus-next
  require rerunning the private-bus compatibility/fault tests.
- One hub Bluetooth operation at a time; another window cannot steal or cancel
  it. Each window generates an in-memory random session header. Its operation and
  pairing prompt are returned only to that session; sessions are not separate user
  accounts, and **every holder of the hub token has Bluetooth control authority**.
- The pairing agent is registered only for the explicit pair/save operation,
  never as the default agent. Only the pinned BlueZ unique bus owner can call it,
  and device-bearing requests must match the selected device. There is no blanket
  incoming pairing approval, adapter discoverability/pairability change, or
  relaxation of bonded-only HID/security policy.
- Each operation uses its own D-Bus connection. Search releases only its own
  discovery reference; another application's search may remain active. Cleanup
  closes that connection on success, failure, cancellation and timeout.
- Search lasts 20 seconds plus bounded setup/cleanup; pair has a 90-second work
  deadline; other actions have a 20-second work deadline. Cancellation cleanup
  can take a few additional seconds. Closing a window best-effort cancels its
  known operation; an in-flight/unknown request relies on the hub deadline.
- Cancel/close **cannot undo a bond/trust/connection/removal already applied**.
  A request timeout is an unknown outcome. No POST is automatically retried;
  Refresh inspects current state before the next deliberate action.
- Receiver I/O runs off the Tk thread, one request at a time, with a 5-second
  socket timeout, 1 MiB response limit, no proxies and no redirects. Hub HTTP
  response errors are sanitized rather than echoing raw transport data.

The existing control channel uses the shared `X-Usb-Loom-Token` and is normally
**plain HTTP on a trusted, isolated LAN**. It is authenticated, not encrypted;
pairing answers sent through it are not confidential from that network. Do not
publish it on the internet or use it on an untrusted LAN. Use a separately secured
private tunnel/network or properly configured HTTPS reverse proxy where required;
this feature does not provision either. No CORS or unauthenticated Bluetooth
endpoint is added. Tokens/session IDs/answers are never put in URLs or hub logs.

## API and source map

- `GET /v1/bluetooth`: read adapters/devices, global busy status and the requesting
  session's latest operation. No discovery or persistent change.
- `POST /v1/bluetooth/actions`: explicit allowlisted action. Requires both the
  normal token and `X-PortClaim-Bluetooth-Session` (32 lowercase hex characters).
- `scan`: `action`, `adapter` object path, `adapter_address`.
- `pair`, `connect`, `disconnect`, `forget`: the above plus `device` object path.
- `cancel`: `action`, `operation` ID.
- `answer`: `action`, `operation`, `prompt` ID, `response` string (`yes`/`no`,
  1–16 printable ASCII PIN characters, or 1–6 passkey digits as appropriate).

All fields are required exactly; URLs may not carry parameters. Actions return
quickly with an operation object (`id`, `action`, `state`, `message`, `prompt`).
Poll GET for completion/prompts. States are `running`, `done`, `error`, `cancelled`.
Prompt kinds are `confirm`, `pin`, `passkey`, `display`; `display` needs no reply.
The in-memory history retains at most 32 sessions; restarting the hub loses it,
**not BlueZ's bonds**. HTTP 404 means an older hub; 503 means disabled/unavailable.

| File | Role |
|---|---|
| `hub/bluetooth_control.py` | Strict actions, session ownership, bounded operations and lazy HTTP facade |
| `hub/bluetooth_bluez.py` | Optional D-Bus transport and narrowly scoped pairing agent |
| `hub/server.py` | Authenticated Bluetooth endpoints, separate from claim routes |
| `client/common/bluetooth.py` | Bounded origin-pinned HTTP client and response validation |
| `client/bluetooth_ui.py` | Explicit Tk window and worker/prompt lifecycle |
| `deploy/requirements-bluetooth.txt` | Tested optional transport version for development/CI |

## Installation, acceptance and rollback

**Installing source is not proof of physical-device acceptance.**
Existing installations require separately approved hub and Receiver upgrades.
Do not run the general hub installer casually on a live desk: it applies other
appliance configuration, rewrites `/etc/usb-loom.env`, and restarts the hub.

For a reviewed **fresh** hub install, exporting
`USB_LOOM_BLUETOOTH_ENABLED=1` before `deploy/install.sh` includes `bluez` and
`python3-dbus-next` and records the opt-in. Normal installs leave it disabled.
The installer does not set adapter security/power policy or provision audio.
For an existing hub, use a maintenance window:

1. Preserve existing source/configuration and record current claim destinations;
   hub routes are in memory, so a restart interrupts all active claims.
2. Install/review hub prerequisites and confirm BlueZ is available on the hub's
   system bus. Keep the current bonded-only and pairing-security settings.
3. Deploy `server.py`, `bluetooth_control.py`, `bluetooth_bluez.py` together and
   add the opt-in to the existing private env **without replacing other values**.
4. Deploy the updated Receiver source through its normal owned installer/upgrade
   procedure. For an established source-linked/manual receiver, preserve its
   launcher, unit, helpers and dependencies: back up the checkout and installation,
   verify the new source with that interpreter, then restart in the approved
   interruption window. Do not force an unrelated managed-installer migration.
   No dbus-next/BlueZ dependency belongs in the Receiver environment.
5. Restart only the approved affected services, restore the approved claim routes,
   and test the actual UI against the intended dongle and one selected device.
6. Verify live discovery, code display/accept/reject, `Paired/Bonded/Trusted`,
   connection failure messages, retained pairing after reopening the Receiver,
   saved-device reconnect, and no interference with other HID streams. Forget
   only a disposable test pairing. Do not treat mocked tests as this acceptance.

Rollback: restore the previous Receiver/hub source and config in an approved
interruption window, or disable the Bluetooth opt-in and restart the hub.
Restore prior claim routes as needed. Disabling/removing PortClaim controls does
**not** remove bonds/trust created in BlueZ. Forgetting those is a separate
explicit device action, not an automatic rollback.

Development checks (no real radio/system bus):

```sh
python -m unittest tests.hub.test_bluetooth tests.common.test_bluetooth tests.common.test_bluetooth_ui
# In a disposable development venv, install deploy/requirements-bluetooth.txt:
python -m unittest tests.hub.test_bluetooth_bluez
```

The latter creates its own private `dbus-daemon` and fake BlueZ service, tests
real D-Bus method signatures, prompts, origin rejection and transport faults.
It skips without dbus-next/dbus-daemon; CI installs both and runs it. This is
protocol/lifecycle verification, not proof of pairing with a physical headset.
