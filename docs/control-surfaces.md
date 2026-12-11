# StreamDock / AJAZZ control surfaces

The receiver uses the **[OpenDeck two-way device relay](opendeck.md)**:
PortClaim has Connect/Disconnect and status; OpenDeck owns actions and mapping UI.
Legacy modules described below are retained recovery code, not widgets in the
normal receiver panel.

## AKP03E SDK-backed preview

AKP03E revision 2 (`0300:3002`, model `akp03e_v2`) can run as an **explicit preview**
when the hub has the pinned, separately installed SDK runtime. Physical controls
and desktop actions are **not comprehensively qualified**. One-unit dial
identification and user-reported control acceptance are recorded in the
[Omarchy dial guide](omarchy-dials.md), not generalized to every device or action.
Exhaustive button-by-button qualification is not a prerequisite for using the
preview and reporting problems.
Other StreamDock templates remain offline/fake-only; recognition does not enable them.

The integration reuses the MIT [community AKP03E SDK](https://github.com/tomekceszke/ajazz-akp03e/tree/5db8e47ec492c7d46bdfb8399ba6d8910f88eb68):
its transport, normal initialization, input parser and typed events. It is neither
an official AJAZZ SDK nor vendor certification. [Source hashes](ajazz-akp03e-sdk-source.json),
[license](ajazz-akp03e-sdk-LICENSE.txt) and [runtime artifacts](ajazz-akp03e-runtime.json)
retain separate provenance. No vendor Windows application or plugin server is used.

### Using it

1. Run OpenDeck normally, then open **Device controls → StreamDock / AJAZZ**.
2. Click **Connect**. That explicit action checks fresh metadata, requires exactly
   one supported AJAZZ, and verifies the exact current connection/generation again
   before capture. There is no separate Inspect, mapper or profile editor.
3. Configure actions in OpenDeck. **Disconnect** ends the relay; changing panes or
   hiding PortClaim does not. Application exit or lost liveness still disconnects.
   Root **Stop deck input** also stops MINI/control-surface sessions.

Every connection performs the SDK's normal device initialization:
**brightness 50%, clear LCD icons**, close/wait/reopen as documented upstream,
then a `CONNECT` keep-alive immediately and every 15 seconds. The retained legacy
Observe mode is **desktop-action-free**, not USB-write-free. Existing images are not read back or
backed up and cannot be promised restored by software rollback.

There is no startup/bulk Connect activation, first-matching-device selection,
automatic reconnect/retry, application launch, shell command, arbitrary key typing,
firmware/ROM/boot-logo or persistent device-programming API. The ordinary keyboard
interface is not opened or detached; existing factory keyboard behavior is untouched.

### What readiness means

A ready stream means the SDK initialization returned and the worker is responsive.
It does **not** prove buttons were pressed, events decoded correctly, or actions
reached an application. Zero events remain zero events, not a passing hardware test.
An earlier isolated SDK trial completed startup writes but produced no control
events; the preview added its documented keep-alive. A later user-guided observer
recorded the three physical dial IDs/directions, and the user reported the configured
controls working. This bounded acceptance does not qualify every button, firmware,
output or application. The stricter raw-input gate added during source shipping is
covered by synthetic native-path regressions, not a new hardware deployment.

## Runtime and native boundary

`hub/control_surface_sdk.py` loads native code **only in the owned capture child**.
The main hub, receiver, import and offline editor remain SDK-free. The optional
runtime lives beside installed hub modules at `akp03e-sdk/`, containing `vendor/`,
the private Debian HIDAPI library, licenses, and `runtime.json`:

```json
{
  "schema": 1,
  "sdk_revision": "5db8e47ec492c7d46bdfb8399ba6d8910f88eb68",
  "python": [3, 13],
  "native_library": "native/usr/lib/x86_64-linux-gnu/libhidapi-hidraw.so.0.0.0",
  "files": {"relative/file": "sha256"}
}
```

This deployment runtime is Linux x86-64 / Python 3.13 specific. The SDK is 0.1.0,
`hid` is 1.0.9, Pillow is 13.0.0, and Debian `libhidapi-hidraw0` is 0.14.0-1+b2.
The native package is **extracted privately**, not globally installed. A manifest
records actual installed bytes; deployment must first verify their upstream artifact
pins. Inventory performs local metadata/path checks, while the child verifies all
listed hashes and rejects unexpected vendor files before loading. No user-supplied
HTTP module/path or environment flag chooses a driver. Missing/incompatible runtime
means unavailable, not a fallback to another installed library.

The receiver archive and Windows freeze do not contain this native runtime. The
ordinary hub installer carries the Python bridge but does not download/provision
SDK dependencies or activate the device. Provisioning the reviewed runtime is an
explicit operator deployment step; never install world-writable hidraw permissions.

## Exact selection and lifecycle

Cached identity includes connection, bus/address, USB revision/descriptors and
inode/ctime generation. Replug invalidates the selection. The native adapter binds
only interface **0**, usage page **FFA0**, 512-byte input/1024-byte output data and
endpoints **82/03**, with reviewed cached USB/report-descriptor fingerprints.
Interface 1 is the excluded boot keyboard. The exact node and generation are checked
again around SDK opens/reads, and the native handle's descriptor is corroborated.
Ownership scans reject another hidraw/usbfs user; they are snapshots, not an atomic
exclusive OS claim.

The SDK's two startup phases each send `DIS/LIG50/CLE/STP`; optional explicitly
selected WoW thumbnails then use exact SDK announce/chunk/flush plans, followed by
keep-alive. Startup images are decoded in the isolated child before any USB open.
OpenDeck's later typed image/brightness/clear commands use bounded replacement
packet plans, serialized in the same child; each image command is fully decoded
before its first USB write. No speculative fallback sequence is sent after error. The SDK's
first-match selector is replaced with the selected path and automatic reconnect is
disabled. Close errors are not suppressed. Input is read/parsed synchronously in
the worker, rather than through the SDK's callback thread pool. Zero-based SDK
indices become one-based CS/1 controls. No input protocol is newly invented here.

`hub/control_surface_akp03e.py` supplies a pure strict source-derived decoder and
an injected-fake transport seam; neither loads the native SDK. Real preview
capture gates raw input through that decoder **before** the upstream SDK parser
in `control_surface_sdk.py`, then requires their normalized events to agree.
Reports must contain exactly 512 bytes; active codes must be recognized and press
states binary. Source-defined idle reports and uninterpreted rotation state bytes
retain their SDK semantics. Malformed input/disagreement ends capture without
retry; no new packet header, native transport or mapping engine is invented.

## Templates and display limits

| Template | Button inputs | Knobs | Image slots | Status |
|---|---:|---:|---:|---|
| N3 | 1–9 | 3 | 1–6 | Offline/fake-only |
| N1 | 1–17 | 1 | 1–18 | Offline/fake-only |
| N4 Pro | 1–4, 6–15 | 4 | 1–4, 6–15 | Offline/fake-only; touch modeled |
| AKP03E rev.2 | 1–9 | 3 | 1–6 | SDK-backed preview with installed runtime |

The original templates follow [StreamDock SDK revision fc124cb5](https://github.com/MiraboxSpace/StreamDock-Device-SDK/tree/fc124cb5bc8fe0cd6c72d3f2af80588adc7dcffb),
with separate [source hashes](streamdock-sdk-source.json) and [license](streamdock-sdk-LICENSE.txt).
N3V2's registry pair is `6602:2929`; OEM lookalikes are not aliases. Other AKP03
PIDs (`1001/1002/1003/3003`) are not enabled by the AKP03E revision-2 bridge.

The optional [WoW board](wow-deck.md) supplies six bounded static JPEG thumbnails
through the isolated SDK path. The Python SDK says 60×60; the Linux-first
[OpenDeck driver at 10d1834](https://github.com/4ndv/opendeck-akp03/tree/10d183451807cc172fdf394bdd34f41a33fb52d3)
selects protocol 3 and 64×64 for this revision. The implementation follows that
64×64 reference; geometry/orientation remain physically unverified. Live tooltip,
cooldown feedback and animations are not implemented. No persistent device image,
boot-logo, ROM or firmware programming is exposed.

## Ownership, wire and UI safeguards

The hub has one owner-bound, expiring control-surface lease. Claim is a reservation,
not capture. Release/expiry during acquisition is rechecked; cleanup uncertainty
locks new acquisition pending operator inspection. Workers never restart themselves.
Private bounded JSON/socketpair IPC supervises only the owned child; it is not an
OS security sandbox. The first heartbeat follows completed SDK startup (four-second
startup bound), not merely process creation. Active event freshness remains one second.

CS/1 strict model/schema/sequence guards reject malformed, stale or reordered frames.
The hub sends controls, never command strings or action names. Only explicit mapped
mode creates an allowlisted sink: schema-1 media taps (Linux uinput / Windows
SendInput), or schema-2 Linux WoW fixed function keys/private draft dictation.
Observation creates none. One mapped surface may start/run/drain per receiver;
uncertain sink cleanup retains its safety lock across editor close/reopen.
Mappings freeze per session; editing stops the session. Event display is bounded.
Legacy mapping sessions retain the 55-minute receiver limit. The OpenDeck relay
has no fixed session-age/idle cutoff: renewed owner liveness maintains the same
connection until an explicit stop, peer/device loss or terminal transport failure.
Neither mode reconnects automatically. One bounded output may pause the child's
heartbeat production through its fixed ACK deadline plus a short loop/IPC margin;
subsequent commands must wait for renewed input-channel liveness rather than extend
that grace indefinitely. Input/event freshness timestamps are never refreshed.
Windows native injection and live TLS are not established by Linux/fake tests.

All routes use the existing authenticated control port:

| Route | Purpose |
|---|---|
| `GET /v1/control-surfaces` | Cached inventory and runtime availability; no activation |
| `POST /v1/control-surfaces/claim` | Exact target/model reservation; optional six bounded JPEGs (49152-byte request cap) |
| `GET /v1/control-surfaces/stream` | Owned SDK startup and typed event stream |
| `POST /v1/control-surfaces/output` | Active ready AKP03E stream owner's bounded images, brightness or clear; actual child completion ACK, no raw packets |
| `POST /v1/control-surfaces/release` | Owner-only cancellation request; stream-finally completes native cleanup |

Inventory **schema 3** keeps `sdk_revisions` and adds per-device
`capture_available`, separate from `qualified`. AKP03E preview advertises
`capture_available: true, qualified: false`; no qualification is fabricated.
Legacy schemas 1/2 remain readable with their original qualified-only activation
rules. Schema 1 cannot advertise AKP03E. The legacy root capability's
qualification-required flag also becomes true on runtime failure; it is not
reliable evidence of lost qualification. The receiver labels that state connection
unavailable, and Connect obtains the authoritative surface preflight/error. Broad
catalog polling is advisory and never cancels a live owned relay.

Authentication/session/lease secrets remain in headers, never URLs or logs. No proxy,
redirect, address fallback or automatic retry. JSON operations and stream opening
have six-second software deadlines; individual stream reads remain 1.5 seconds.
Before body reads, the adopted socket's native timeout is shortened to the remaining
deadline as well: a watchdog shutdown alone need not wake a Windows readiness wait.
JSON reads consume their existing budget rather than renew it. The watchdog and
post-read deadline checks remain in place; a read failure is terminal, never a retry
of a partially consumed buffered response. These are software bounds, not real-time
scheduling guarantees or a new TLS/hardware qualification.
Native DNS cannot be cancelled; at most two bounded resolver helpers can remain
blocked, and late results cannot initiate credential-bearing connections. Standard
TLS verification exists; loopback tests are HTTP. Use a trusted LAN/VPN, not public exposure.

## Software validation and rollout

```sh
python -m unittest tests.hub.test_control_surface_native tests.hub.test_control_surface_preview \
  tests.hub.test_control_surface_worker tests.hub.test_control_surface_end_to_end \
  tests.common.test_control_surface_client tests.common.test_control_surface_ui
python -m unittest discover -s tests -t .
```

Tests use fake SDK objects/sysfs, owned fake workers, loopback servers and fake media
sinks. They must not import the real vendor runtime, inspect live USB, or inject OS
input. A rollout separately checks installed native imports, SDK startup/keep-alive,
process/lease cleanup and UI availability. User dogfooding supplies physical feedback;
these deployment checks are not called comprehensive hardware acceptance.

Back up installed hub modules, private environment/unit files and receiver source
before an approved rollout. Preserve existing routes and feature settings. Restart
only the approved services; source edits alone do not reload them. Software rollback
restores code/runtime, not cleared LCD images. No commit/push follows automatically.
