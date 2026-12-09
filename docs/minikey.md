# Mini keyboard mapper — PortClaim integration

## Status: integrated source, limited hardware qualification

Select **Mini keyboard** in the receiver's **Device controls** selector to edit
and operate the MINI `1189:8890` three-button/one-dial device inside PortClaim. There is no separate product/service,
Windows vendor executable or vendor-runtime dependency. The implementation includes:

- Six vendor control slots, media presets, explicit local profile save/load and
  offline previews for layers 1–3 and three candidate protocols.
- Authenticated cached-sysfs inspection and explicit current-device selection.
- Hub-owned prepare/confirm/apply for **report3, layer 1**, pinned to the reviewed
  descriptor pair, with one-shot operation IDs and a durable uncertainty journal.
- Exclusive, explicitly started MK/1 media forwarding to dedicated Linux uinput
  or Windows SendInput sinks. Only six named media actions cross this boundary.

Nothing is claimed, probed or programmed at import/startup or bulk Connect. The
hub must opt in; even then selecting a variant, saving a profile or matching a
VID/PID does not automatically authorize an operation. Deployment and physical
acceptance are distinct from source/repository shipment.

A separately approved one-shot hardware canary was sent on 2026-12-08, before the
integrated backend existed. Three USB transfers completed. After two inconclusive
empty capture windows, a synchronized capture confirmed **left-button Play/Pause
presses and releases**, with the exercised other controls still emitting C.
The same sequence was observed after physical unplug/replug **without rewriting**.
This qualifies that tested mapping/persistence on one unit, not arbitrary slots,
firmware or the integrated native receiver. No configuration backup or verified
restoration exists; the original one-write authorization has been consumed.

## Operator flow

1. Select **Mini keyboard** under **Device controls**. Hardware presence and hub
   capability are reported separately: missing hardware, an old hub needing an
   update, and disabled operations are not the same state. The editor's Hub origin
   is frozen; explicitly reopen the editor to use a different hub.
2. Edit desired assignments. These are a proposed profile, **not current device
   settings**. The window does not load a file or inspect a device automatically.
3. **Save local profile** writes only the receiver's `portclaim/minikey.json`:
   - Linux: `$XDG_CONFIG_HOME/portclaim/minikey.json`, default
     `~/.config/portclaim/minikey.json`.
   - Windows: `%LOCALAPPDATA%/portclaim/minikey.json`.
   Invalid existing files are reported, not silently replaced during load.
   An explicit save replaces this one dedicated profile atomically.
4. **Inspect hub (read-only)** calls `GET /v1/minikey`; explicitly select a row
   even if only one device matches. A schema-1 hub remains inspection-only; an
   older hub without the route reports an actionable update requirement.
5. **Preview packets** remains offline. `unverified` emits no frames; `report0`,
   `report2` and `report3` show candidate prefixes/save operations, not a USB
   transport. Live writes require **report3 / layer 1** and at least one change.
6. **Prepare selected device** performs a standard interface-1 report-descriptor
   read, not vendor detection/probe writes. The hub freezes the target generation,
   exact profile/hash and report count in an owner-bound, 60-second proposal.
7. **Confirm & apply** shows the selected target, actual changed slots, report
   count and no-backup/partial-save warning. Approval must precede expiry; the
   client rechecks after the modal dialog. The hub revalidates descriptors and
   connection before output, claims only configuration interface 1, and emits
   one planned sequence without retries, reset, kernel-driver detachment or
   protocol fallback. Per-slot saves mean a profile is **not atomic**.
8. Read the outcome: `reports-sent` means every transfer and cleanup completed,
   **not** verified key behavior. `not-sent` means no output attempt began.
   `preparing`/`started` are nonterminal. `uncertain` (or an HTTP timeout) is not
   permission to retry. Inspect before continuing and follow journal recovery.
9. Separately choose **Start media here**. This opens the dedicated local sink
   and an exclusive hub lease. **Stop media**, window close or application Quit
   stops local injection and releases the lease; an attached hub capture drains
   asynchronously on its next bounded poll. Another receiver cannot steal it.
   Switching receiver requires Stop on the owner, then an explicit Start on the
   new receiver. Closing/reopening a window never automatically reconnects.

**Leave unchanged means omit the slot, not disable it.** No original device
configuration has been read or backed up. Loading a saved candidate never saves
an approval, validation result or trust flag.

## Static contract evidence

Analysis source: user-selected `Release/MINI KeyBoard.exe`, SHA-256
`4ae53d3a40921e4f57444c489fa1b38fe91a2e907feda17630450fc97a7cd7b1`.
This repo contains an independently expressed small protocol model, not the
vendor binary, decompiled UI or vendor assets. Static findings are version-bound;
no device compatibility claim follows from reproducing their bytes.

| Vendor handler | Programming slot |
|---|---:|
| `KEY1_Click`, `KEY2_Click`, `KEY3_Click` | 1, 2, 3 |
| `K1_Left_Click`, `K1_Centre_Click`, `K1_Right_Click` | 13, 14, 15 |

Slot 1 was correlated with the physical left button in the canary sequence below.
Other slot correspondence, rotation direction, presence of a dial switch and
broader compatibility of the generic UI still require confirmation.

`KeyParam` starts with a zeroed 65-byte working buffer. Media handlers populate
bytes 5/6 and set type 2. `Download_Click` constructs a separate outgoing buffer:
slot, type/layer, then media bytes. The HidLibrary path copies the first eight
data bytes into a descriptor-sized report and supplies the report ID separately.
Our previews contain **only those eight data bytes plus a separate report ID**;
the report3 buffer envelope is now supported by the descriptor observation and
HidLibrary serialization described below. One Linux output attempt subsequently
reported full transfer lengths, and the canary's Play/pause mapping was observed
in input events (see below). This qualifies only that tested command sequence;
persistence was then confirmed across one unplug/replug. Other assignments and
layers remain unverified.

| Action | report0 bytes | report2 bytes | report3-path bytes |
|---|---|---|---|
| Play/pause | `40 00` | `00 04` | `CD 00` |
| Previous | `80 00` | `00 0B` | `B6 00` |
| Next | `00 01` | `00 0A` | `B5 00` |
| Mute | `04 00` | `00 01` | `E2 00` |
| Volume up | `02 00` | `40 00` | `E9 00` |
| Volume down | `01 00` | `80 00` | `EA 00` |

For nonzero report IDs the vendor sends `A1 <layer>` before each assignment,
then encodes `(layer << 4) | 2` in its type byte. The report0 branch uses plain
`02` and no layer command; the preview refuses layers 2/3 for that candidate.
Each assignment is followed by a separate `AA AA` save prefix. The integrated
writer accounts for partial persistence; this is not an atomic multi-key update.

The vendor's version-selection code probes report IDs with **writes**. It is not
implemented as discovery here. Device readback/restoration was not established.

### Configuration descriptor observation — 2026-12-08

At 13:12:39 UTC, one targeted standard USB **GET_DESCRIPTOR** read on the X200
returned the configuration interface's 36-byte HID report descriptor. Request:
`bmRequestType=0x81`, `bRequest=6`, `wValue=0x2200`, `wIndex=1`, length 36,
timeout 1500 ms. No interface claim, driver detach, configuration change, reset,
HID report probe, output report or flash-save command was performed. The handle,
device list and libusb context were released afterward. The cached USB identity
was checked immediately before and after the read.

- Cached 127-byte USB descriptor SHA-256:
  `32b5f5f7079bd94d5afa79664052b59c06782ea37ca5007534c8585cf171bf9d`.
- Configuration report descriptor SHA-256:
  `52dcb0a84c52038effacf2789cb4ecbe70c20deeb5086fe9f4b4c139762a2a1c`.
- Interface 1, vendor-defined usage page `FF00`, report ID **3**.
- Report size 8 bits, count 64 for Input and Output: **64 data bytes**, hence
  **65 bytes including the report ID**.
- Interface 1 advertises only interrupt OUT endpoint `02`, maximum packet 64.
  The report exceeds one endpoint packet. Do not truncate it, remove its report
  ID, or assume successful multi-packet output without testing.
- Interface 1 had no bound driver; there was no corresponding `hidraw` path.
  Its advertised Input report does not establish an accessible readback channel:
  there is no input interrupt endpoint, and no configuration-readback command
  was established. No speculative GET_REPORT request was sent.

The retained HidLibrary evidence was checked against the DLL hash again:
`CreateReport` uses `OutputReportByteLength`; the `HidReport` constructor reserves
one byte for the ID, `GetBytes` prepends it, and `WriteData` passes the complete
report buffer to Windows `WriteFile`. This supports a candidate report3 envelope;
it does not demonstrate Linux transfer behavior or that this firmware implements
the recovered commands. The descriptor's `26 00 FF` declares Logical Maximum
`0xFF00` (65280), despite its 8-bit fields; `81 06` / `91 06` declare
Data/Variable/**Relative**, not Absolute. These oddities do not alter report
length, but parser acceptance and interpretation remain unverified. Do not
normalize these fixture bytes. This is not a compliance certification.

`configuration_contract()` rejects any different USB/report descriptor pair.
`report3_buffers()` provides zero-padded 65-byte candidate reports only for this
pair and the explicit report3 profile. Matching descriptors are **not** durable
device identity, approval, or a guarantee against a different same-descriptor
unit. Neither helper opens USB devices or unlocks the editor's Apply button.
The literal descriptor fixtures are in `tests/common/test_minikey_hardware.py`.

### One-button canary — INPUT AND UNPLUG/REPLUG PERSISTENCE VERIFIED

The Visionary explicitly approved vendor **slot 1**, layer **1**, to
**Play/pause**, accepting no configuration backup or verified rollback. The
physical left-button correspondence was subsequently observed in the instructed
sequence. The other five control slots were omitted. `button1_canary()` supplied
the following three buffers:

| Order | Full report prefix, zero-padded to 65 bytes | Intended effect |
|---|---|---|
| 1 | `03 A1 01` | Send layer-1 selection prefix; active-layer effect unverified |
| 2 | `03 01 12 CD 00` | Set vendor slot 1 to Play/pause |
| 3 | `03 AA AA` | Save configuration persistently |

**Execution record — 2026-12-08:**

- Target uniqueness, bus/address, sysfs generation, exact USB descriptors, active
  USB configuration and input-driver state were checked before output. A fresh
  standard report-descriptor read matched the approved fixture.
- Only configuration interface 1 was claimed. No driver was detached. Each of
  the three reports was sent once to interrupt OUT `02`, with a 500 ms timeout
  and 50 ms pacing. No fallback, reset, or retry was performed.
- Report completion times: 13:33:55.992, 13:33:56.056 and 13:33:56.120 UTC.
  Each libusb result was 0 with **65 bytes transferred**. Interface release also
  returned 0; the handle, device list and libusb context were closed.
- The concatenated 195 report bytes have SHA-256
  `4bfe9f06dec77076422b2a44b989f23a8f309ba2c5c78e127d13f6fb2ed8ad02`.
- First bounded evdev capture: **13:33:56–13:36:26 UTC, zero input events**.
- Second, input-only capture: **14:19:28–14:24:28 UTC, zero input events**.
  No USB programming API was present in that second capture script. Neither
  capture reported disconnection, overflow, malformed events or a capture error.
- Both captures opened/grabbed only the three evdev nodes belonging to this
  exact MINI. All three grabs were explicitly released after each window, and
  both temporary capture processes exited.
- The operator reported exercising the requested sequence, with three presses
  of both the left and middle buttons. Whether those presses occurred inside
  the capture windows is not established. Zero captured events therefore cannot
  establish either successful mapping or confirmed loss of device input.
- A later cached-identity check still matched the same USB generation and driver
  bindings. The hub service retained its PID and active/running state. No hub or
  receiver installation/restart was performed.

**Synchronized third capture — input behavior verified:**

The operator said the earlier presses might have missed the capture window and
requested a new capture while standing by. This input-only capture became ready
at **14:45:19 UTC**, with all three nodes open and no held keys. Between
**14:45:26 and 14:45:37 UTC**, it recorded the following ordered sequence:

| Instructed physical action | Observed press/release pairs | Interface / scan |
|---|---|---|
| Left button, three presses | 3 × `KEY_PLAYPAUSE` (164) | 2 / `0x000C00CD` |
| Middle button, three presses | 3 × `KEY_C` (46) | 0 / `0x00070006` |
| Right button, one press | 1 × `KEY_C` (46) | 0 / `0x00070006` |
| Dial counterclockwise, one notch | 1 × `KEY_C` (46) | 0 / `0x00070006` |
| Dial clockwise, one notch | 1 × `KEY_C` (46) | 0 / `0x00070006` |

Physical attribution is correlated with the instructed sequence and operator's
completion report; evdev does not label the original physical control. The log
contains 36 input records: 18 MSC_SCAN records and 18 EV_KEY records. Every press
has a release, with no repeats or stuck key in the sequence. The expected
consumer-control event path is now observed, not merely inferred from USB output.

After the operator reported completion, the owned capture process was identified
by its exact command, start generation and open MINI input descriptors, then
stopped with SIGTERM. This intentional early stop is logged as `STOPPED`, not an
input failure. All three grabs were explicitly released; `FINISHED` was recorded
at **14:46:26 UTC**, and process exit was verified. No USB writes were repeated.
Final capture-log SHA-256:
`7892c59843b8f005b0ddc3ecd41cb7d905e2e85f53bcb5a484e9cd2ffb493016`.

**Physical unplug/replug — persistence verified for the tested mapping:**

The operator unplugged only the mini keyboard and reconnected it to the same
port. Read-only sysfs inspection at **14:55:40 UTC** observed a new USB address
and sysfs generation, new HID/input instances, and the same cached USB descriptor
hash and interface layout. No device configuration was rewritten. The next
capture was pinned to this new generation rather than reusing the old identity.

The input-only capture became ready at **14:56:05 UTC**. Between
**14:56:17 and 14:56:25 UTC**, the repeated physical sequence produced exactly
the same ordered EV_KEY sequence as before reconnecting: three Play/pause
press/release pairs on interface 2, followed by six C pairs on interface 0.
All scans also matched (`0x000C00CD` and `0x00070006`). There were 36 input records,
no repeats, and every press had a release. This demonstrates that the tested
left-button assignment survived the reported physical disconnect and observed
USB re-enumeration without host-side reapplication.

After completion, the owned capture was stopped using its recorded PID/start
generation and verified input descriptors. All three grabs were released,
`FINISHED` was recorded at **14:56:45 UTC**, and both remote capture and local SSH
process exit were verified. Final post-reconnect capture-log SHA-256:
`24e1726976835a11aaa155041de2d59b4a86d1373ed63fb9642a77d93bb596fb`.

**Disposition: the tested left-button Play/pause mapping and its persistence
across one unplug/replug are verified.** The empty earlier windows are not
evidence of a broken keyboard. Do not generalize to untested slots, directions,
actions, layers, repeated power cycles or other same-VID/PID devices. The other
exercised controls retained their observed C behavior, but this is not a complete
persistent-state comparison. There is still **no configuration backup or verified
rollback**, and the layer prefix's bank/active-layer distinction is unresolved.

The one-button write approval has been consumed. Further persistent writes need
new bounded approval. The integrated programming backend, prepare/confirm/Apply
flow and authenticated media forwarding were implemented after this canary; they
were not exercised by it. This hardware result supplies a narrow integration
baseline, not an automatic enablement flag
or authorization to deploy, restart services, or program the remaining controls.

### Why all controls appeared as C

A controlled evdev capture on 2026-12-08 observed nine presses for the instructed
three-button/three-clockwise/three-counterclockwise sequence. All emitted scan
`0x00070006` and Linux `KEY_C` (46), on the keyboard interface. No distinct media
or relative-wheel events were observed. The vendor's C handler assigns HID usage
`0x06`, consistent with those events. Whether this is a factory/test profile,
previous programming or firmware fault is unknown. The application initializes
its own editor buffer to zeros, not a proved factory C profile.

Slot IDs are configuration addresses, not normal input-event identities. An
event-only mapper cannot distinguish physical controls emitting identical events.
This is why adding a generic C-to-media remap would not solve this device's
observed state. No dial-press event was established.

## Hub API and security boundary

All routes authenticate with the existing `X-Usb-Loom-Token` **before** body
processing or hardware access. Operation requests also carry a private random
`X-PortClaim-Session`; leases/proposals are bound to this session and peer address.
They are not URLs, reusable device IDs or log fields. Requests reject query
parameters, unknown routes, duplicate JSON keys, malformed/bool-as-int fields,
freeform paths/reports and oversized bodies.

| Route | Operation |
|---|---|
| `GET /v1/minikey` | Schema-2 inventory, feature flags, busy and last outcome counts; no USB/input-node access |
| `POST /v1/minikey/prepare` | Exact `{target, profile}`; standard descriptor read and expiring proposal |
| `POST /v1/minikey/apply` | Exact `{operation, profile_sha256, accept_no_backup: true}`; consumed once |
| `POST /v1/minikey/cancel` | Empty body; cancels only this session's pending proposal |
| `POST /v1/minikey/claim` | Exact `{target}`; one exclusive, random media lease |
| `GET /v1/minikey/stream` | One use of `X-PortClaim-Media-Lease`; bounded NDJSON MK/1 frames |
| `POST /v1/minikey/release` | Empty body plus `X-PortClaim-Media-Lease`; only its owner can cancel capture |

A target is `{connection_id, generation}`. Generation binds current sysfs identity,
USB bus/address, cached descriptors and connection metadata; replug requires a
fresh inspection/selection. It is not durable identity or firmware qualification.
Serials/full host paths are not exposed. Inventory never reads live reports,
opens input nodes or captures events. Its legacy `programming_allowed: false`
means inspection is not blanket write permission; schema-2 feature flags expose
separate opt-in operations. Ordinary device discovery includes an explicit MINI
media row but does not add it to generic UDP claims or bulk Connect. The normal
`GET /v1/devices` response also includes
`capabilities.minikey = {"schema": 2, "enabled": <boolean>}` independently of
presence. This is feature metadata only, not target selection or descriptor
qualification. Old hubs without this field are shown as needing an update.

Prepare and Apply allow only the exact reviewed configuration/report descriptors.
Programming acquires the selected MINI event nodes exclusively so another
consumer cannot race its events; failure to grab or a bound configuration driver
aborts before output. Only interface 1 is claimed. Preparation, active writes and
media claims exclude one another; a process-wide journal lock also fences other
hub instances. No raw report, arbitrary keycode, shell or generic remap endpoint
is exposed.

### MK/1 media stream

MK/1 uses existing control TCP/HTTP, not a new UDP port. The first frame is a
heartbeat; following frames contain monotonic `seq`, `sent_ms` and a nullable
allowlisted action. Allowlist: `previous`, `play_pause`, `next`, `mute`,
`volume_down`, `volume_up`. New key-down edges produce taps; initial held keys,
autorepeats, duplicate downs, normal typing (including C) and mouse events do not.
Every native tap pairs down/up; there is no key held across the network.

Only event nodes whose sysfs ancestors match the selected device are opened and
grabbed. Their device numbers, connection identity and monotonic event-clock
setup are checked. Initial buffers are drained with a bound. Event timestamps
are retained; events older than 500 ms cannot be re-stamped as fresh after a slow
write. Stream output has a one-second socket bound and 40-action/s cap. The client
checks strict fields, monotonic sequence/time, stale backlog, bounded framing and
partial-frame deadlines; failure closes the sink/stream rather than catching up.

Unattached leases expire after 10 seconds; attached stream activity refreshes a
three-second liveness deadline. The hub bounds each session to one hour; the
receiver stops after 55 minutes, requiring explicit restart. There is no automatic
claim/reconnection/reprogramming loop. Shutdown tracks receivers from already
closed mapper windows too and drains local sinks independently of network cleanup.
Windows submits down/up in one checked SendInput batch; partial sends trigger
release and an error, not successful delivery. Cleanup failure is reported, not
replaced with `stopped`.

The client rejects URL credentials, redirects, environment proxies and oversized
or malformed responses. Tk never performs blocking network/USB work. Closing a
window cancels work not yet started and discards late GUI results; **an Apply
already dispatched may still complete**. A prepared reservation from a closed
window may remain until its 60-second expiry; it cannot be applied by another
session. Local sink shutdown does not wait for
its HTTP release. Existing HTTP is LAN-scoped and unencrypted by default; these
controls do not make an untrusted LAN safe or replace correctly configured TLS.

### Persistent-write journal and recovery

`/var/lib/usb-loom/minikey-last-apply.json` is root-private and contains the last
operation ID, owner hash, profile hash and transfer counts/state—not a device
backup. An adjacent `.lock` file fences programming by another hub process.
A `started` record is atomically replaced and fsynced **before the first output**;
counts and final outcome are persisted. Repeated Apply with the same bound ID
returns its known state and never retransmits. A concurrent duplicate during
pre-output acquisition returns `preparing`, not a false terminal `not-sent`.

Malformed/unreadable, `started` or `uncertain` journals block another prepare even
after service restart. Read-only inventory and media observation remain available.
There is deliberately no remote reset/clear-journal endpoint. After an uncertain
write, stop retrying; preserve the journal and intended profile, inspect actual
behavior with explicit consent, and decide whether another write is acceptable.
An operator may then **archive the journal with the hub stopped and restart it**
under a separate interruption/recovery approval. Do not delete it merely to make
Apply available. Archiving does not restore any prior device settings.

## Files and validation

- `proto/minikey.py`: strict profile schema, pure candidate compiler and exact
  descriptor-pair report3 envelope; `proto/minikey_media.py`: MK/1 and event filter.
- `hub/minikey.py`: cached inventory; `hub/minikey_backend.py`: lazy libusb and
  pinned evdev access; `hub/minikey_control.py`: proposals, journal and leases.
- `hub/server.py`: authenticated routes and bounded streaming, no startup capture.
- `client/common/minikey.py`: profile storage and strict HTTP client;
  `client/common/minikey_receiver.py`: explicit receiver and shutdown barrier.
- `client/minikey_ui.py`: target selection, preview, prepare/confirm and Start/Stop.
- `client/linux/minikey.py`, `client/windows/minikey.py`: dedicated media sinks.
- `tests/common/test_minikey*.py`, `tests/hub/test_minikey*.py`: golden buffers,
  synthetic inventory, auth/ownership/expiry, partial-write journal and competing
  instances, stale frames/duplicates, platform sink mocks and Tk lifecycle mocks.
  A loopback HTTP integration test carries a fake captured tap through the real
  client parser to a fake sink. This is not native injection/hardware proof.
- Flat hub import and isolated Linux package tests verify modules ship together,
  imports open no devices and Windows adapters do not enter the Linux artifact.

```sh
PYTHONDONTWRITEBYTECODE=1 python -m unittest tests.common.test_minikey tests.common.test_minikey_hardware tests.common.test_minikey_media tests.common.test_minikey_ui tests.hub.test_minikey tests.hub.test_minikey_control tests.hub.test_minikey_backend -v
PYTHONDONTWRITEBYTECODE=1 python -m unittest discover -s tests/common -t .
PYTHONDONTWRITEBYTECODE=1 python -m unittest discover -s tests/hub -t .
PYTHONDONTWRITEBYTECODE=1 python -m unittest discover -s tests/linux -t .
```

## Deployment and remaining gates

Source shipment is not installation or new hardware-write authority. Review and
preserve active claims before an approved service interruption. A source-linked
receiver can have current files on disk while its long-running Python process
still displays old controls: Show/Hide does not reload code. Reload the receiver
and update/restart the hub under an explicit interruption approval, preserving
existing feature settings and restoring only the previously recorded routes.
Do not use bulk Connect as deployment recovery or start a MINI lease implicitly. The hub installer
copies inventory/backend/control plus flat `minikey_protocol.py` and
`minikey_media.py`. `USB_LOOM_MINIKEY_ENABLED` defaults to 0. Setting it to exactly
1 during approved installation opts in and includes Debian `libusb-1.0-0`; the
installer also restarts the hub and performs other setup, so do not run it merely
to inspect the editor. No driver detachment, new service or HID udev rule is added.
The existing hub service runs as root for its USB/input access.

Linux source packaging includes the UI, common/codec modules and Linux sink;
`evdev` and existing `/dev/uinput` access are required only for Start media. The
Windows spec explicitly includes the media sink, common receiver and codec, with
no ViGEm dependency for this feature. Build/validate Windows on Windows; Linux
mocks do not prove Windows INPUT ABI, native dispatch or frozen-module coverage.

Remaining physical/platform acceptance gates:

1. Approved installation on both ends, with backups of the exact installed files,
   config and service state; confirm disabled/startup behavior and target selection.
2. Deliver the already-programmed Play/Pause action to a real receiver, then test
   Stop/Quit, disconnect, ownership contention and reconnect (without auto-start).
3. Separately approve any further persistent programming, accepting no verified
   backup/rollback. Validate physical button/dial-direction correspondence, each
   action, dial press if used, persistence and recovery. Never infer these from
   the one-button canary or USB completion alone.
4. Rendered Tk interaction and native Linux uinput / Windows SendInput acceptance,
   plus a real Windows frozen build. Headless/mock tests are not substitutes.

Software rollback restores exact prior installed files/config/service state after
an approved interruption. Do not overwrite/erase an uncertain journal. Removing
software or deleting a desired profile does **not** restore device programming.
