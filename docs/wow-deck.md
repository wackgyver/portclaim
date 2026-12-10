# WoW Forever / AKP03E deck — Preview (legacy recovery)

This documents the retained legacy implementation, **not the current receiver UI**.
The normal AJAZZ panel now contains only Connect/Disconnect and status; configure
actions in [OpenDeck](opendeck.md). Legacy source/private assets and the device-only
keyboard rule are retained for recovery, not automatically launched or migrated.

**Software prerequisite:** mapped Start requires the approved **PortClaim-only
virtual-keyboard map and device rule**, below. Raw Linux function-key codes are
unsafe on stock XKB: some are launch functions; F20 is microphone mute and F21 is
touchpad toggle. Missing/changed configuration fails closed, not back to those
symbols. Offline editing/observation remain separate.

Optional Linux/Hyprland/XWayland integration, separate from the four ordinary PortClaim
routes, MINI programming, and desktop dictation. Physical AKP03E controls and LCD
orientation are **not hardware-qualified**. Software availability does not impose
another scripted hardware acceptance gate.

## Device-only keyboard prerequisite (operator-approved)

Back up `~/.config/hypr/input.lua`. Copy the shipped
`integrations/omarchy/portclaim-wow.xkb` to
`~/.config/hypr/portclaim-wow.xkb` as an owned regular file. Symlinks are refused.
Append this exact block LAST in `input.lua`, without another rule for this name:

```lua
-- BEGIN PortClaim WoW keyboard v1
-- Only the owned virtual keyboard: never remap the physical keyboard globally.
hl.device({
  name = "portclaim-wow-deck",
  kb_file = os.getenv("HOME") .. "/.config/hypr/portclaim-wow.xkb",
  resolve_binds_by_sym = true,
  keybinds = false,
})
-- END PortClaim WoW keyboard v1
```

Use the exact running user's instance from `hyprctl instances -j`, then
`hyprctl -i <signature> reload config-only`; inspect `configerrors`. Do not set a
global `kb_file`, replace physical layouts, or edit desktop shortcuts. Hyprland's
default bind resolver uses a global translation state even with a private map;
these two DEVICE-ONLY options bypass shortcuts for the owned keyboard and select
its symbols. Other keyboards and the separate media sink remain unchanged.

Mapped Start prepares one neutral keyboard **before the hub claim**, checks the
pinned files, compositor PID/start identity, clean configuration, bind conflicts,
unique device/address and compositor-reported `PortClaim WoW F13-F21 v1` layout.
A two-second read-only enumeration wait never recreates the device. Checks repeat
before taps; configuration/process/identity changes are terminal. Observe has no
keyboard. Preparation and closing an unused sink emit **zero** key events.

This is operational evidence from trusted configuration and compositor metadata,
not byte attestation of compositor memory, a defense against same-user runtime
configuration manipulation, or end-to-end game input qualification. The operator
can compile/inspect all nine one-level keysyms without sending any key. Restore the
backed-up input file only if no intervening edits, remove only the owned map, and
reload to roll back; mapped Start then remains blocked.

## Set up in the receiver

1. Open **Device controls → StreamDock / AJAZZ → WoW board**. This opens an inert
   mapper, not a USB claim or recorder. Choose the WoW root containing `.build.info`,
   `Data/` and `_forever_/`.
2. **Refresh macros / icons** reads saved `VER 3` macro caches. Select a character
   to include that character's macros alongside its account macros. Empty character
   selection lists account-wide caches only. Refresh/editing stops an active mapped
   session; neither automatically restarts it.
3. Click one of the six screen rectangles. Type to filter the dropdown, open its
   list and choose a result. Search text alone never changes a binding. Scope and
   character/account labels disambiguate choices. Missing/changed references stay
   unresolved; they never fall back to another macro of the same name.
4. Choose the **large dial press** explicitly (logical D1/D2/D3). No physical dial
   identity is guessed. The drawing is a provisional SDK layout, not a measured
   silhouette. Observation/raw events may help identify a control, but are not a
   required hardware qualification exercise.
5. **Apply WoW bindings** installs/updates only
   `_forever_/Interface/AddOns/PortClaimDeck/`. It refuses an unknown or modified
   installation. Previously owned versions receive a private backup. Your macros
   and game binding cache are not rewritten.
6. Enable the addon and run **`/reload` in WoW, out of combat**. F13–F21 must be
   unbound; conflicts are reported, never overwritten. Export is not proof of what
   the game loaded. Every mapped Start asks you to confirm the reload/character.
7. **Export profile** saves a schema-2 receiver profile; **Import profile** restores
   it later. Saving/importing never starts a device. Profiles contain scoped opaque
   macro references, not macro bodies; treat character/root paths as private.
8. Inspect the hub, select the exact AKP03E connection, then choose **Observe** or
   **Start mapped actions**. The normal SDK startup sets 50% brightness and clears
   LCDs, then applies the selected thumbnails. Observe creates no input/audio sink.
   **Stop / Stop deck input** releases the mapped session and cancels owned voice
   work. There is no automatic reconnect, retry, reacquisition or worker restart.

## Actions and game-side safeguards

| Control | One press |
|---|---|
| Screens 1–6 | F13–F18 → the corresponding selected existing WoW macro |
| Lower 1 | F19 → joined public **General**, or explicitly selected Say |
| Lower 2 | F20 → **Party**, only while in a non-raid party; no Say fallback |
| Lower 3 | F21 → selected open WoW **Whisper** conversation |
| Explicitly assigned dial press | Start/finish private WoW Voxtype recording |

One held button is not repeat automation. Macro bodies stay in WoW; the companion
never creates/edits macros, evaluates exported Lua strings, sends chat, or performs
timed/repeated gameplay actions. Fixed function keys are delivered only while a
verified local WoW process is foreground. The pinned Hyprland instance supplies
the active XWayland PID/address, rather than stale `_NET_ACTIVE_WINDOW` state. This
sampling is not an atomic compositor-level focus guarantee or chat-box attestation.

Whisper uses the selected open conversation, or the sole open conversation. Several
unselected conversations require an in-game chooser; none means no action. Closed
pooled windows are not reused. There is no guessed recipient, `/r`, or Battle.net
whisper fallback. All channel buttons refuse to redirect a nonempty existing draft.
**You review the destination and press Enter yourself.**

Macro keys combine account/character scope, saved opaque identity and a content
revision. Refresh cannot see unsaved in-memory edits. At configuration time the
addon independently requires matching scope/body and a globally unique name across
account and character macros. Numeric-looking names are refused. Secure actions
use the unique name, not a saved numeric slot that could renumber.

**Combat limitation:** macros retain ordinary WoW macro-by-name semantics, not a
frozen body guarantee. Same-name replacements or newly introduced duplicates cannot
be immediately body-revalidated/disabled from insecure code during combat. Rechecks
are deferred, reported and applied when combat ends. The client security/API and
actual in-game behavior still require normal live use; fake Lua tests do not certify
Forever compatibility. Loading the companion during combat requires an out-of-combat
reload. The addon supports both legacy globals and newer chat UI namespaces.

## Dictation: private draft, not automatic WoW insertion

The large dial starts recording **only after explicit mapped activation and while
WoW is foreground**. Press it again to finish. Remain in WoW during transcription;
optional payload-free desktop notifications report recording, transcription, and
draft-ready state. Open the mapper's lower dictation section after completion,
click **Copy dictation draft**, then paste into the intended WoW chat box and review
before pressing Enter. Copying is explicit; no transcript is automatically put on
the clipboard, typed, pasted, submitted or sent to a service. Explicit Copy
normalizes whitespace to a single line; still check the game's destination and
length limit after pasting.

Direct automatic insertion is deliberately **not implemented**: the external
receiver cannot prove which live chat editor/draft the game has open. File receipts
and foreground-window checks cannot provide that proof. This is a visible delivery
limitation, not a claim that the original seamless insertion goal is complete.

The dedicated path uses the exact Pulse source `portclaim_mic.monitor`; missing or
muted source fails, with no local-microphone fallback. It does not start a global
Voxtype daemon or replace Superwhisper, desktop shortcuts, services, or configuration.
Only an explicitly started private recorder/transcriber process belongs to a job.
Focus loss, Stop, or 60 seconds of recording cancels/discards; a deadline never
silently starts transcription. Transcription is bounded to 120 seconds. Extra
presses while transcribing do not queue work. Cleanup uncertainty holds the mapped
safety lock. PCM/WAV/output files are private and removed after the job. Stop clears
the receiver/UI's copy of the draft too. Native output is checked against 64 KiB and
drafts against 4096 characters. No audio/transcript is logged.

Runtime requirements, provisioned separately by the operator:

- Existing `/usr/lib/voxtype/voxtype-vulkan` **1.1.1** and the reviewed native receipt
  `~/.local/share/portclaim/wow-voice/native.json`. Its executable SHA-256 is checked
  before capture; package changes require review, not silent contract migration.
- Public source revision `014c56105b2f071bb3457c51a95c38be380e5124`:
  `https://github.com/peteonrails/voxtype`. The reviewed standalone `transcribe WAV`
  command prints diagnostics/text and bypasses typing/output hooks.
- `ggml-large-v3-turbo-q8_0.bin` under the same private `wow-voice` directory,
  **874188075 bytes**, SHA-256
  `317eb69c11673c9de1e1f0d459b253999804ec71ac4c23c17ecf5fbe24e259a1`, from
  `ggerganov/whisper.cpp` revision `5359861c739e955e79d9a303bcbc70fb988958b1`.
- `pactl`, `parec`, a private `XDG_RUNTIME_DIR`, and the already configured PortClaim
  microphone route. Energy VAD is local and needs no additional model. Model
  verification is memoized only while file identity remains unchanged.

## Local icons and display transport

Only requested local file-data IDs are extracted; no game assets are uploaded or
included in the repository/source artifact. Icons cache by installation/build/ID
under `~/.cache/portclaim/wow-icons/`. Images are static selections, not live
`#showtooltip`, cooldown or inventory state.

CascLib revision `bb758eab13ca4decf8327551ba4021c67008b9c4` (MIT,
`https://github.com/ladislav-zezula/CascLib`) is privately installed under
`~/.local/lib/portclaim/wow-runtime/` with `libcasc.so`, `runtime.json` containing
`revision`/`sha256`, and its license. No native CASC library is imported by the GUI
or hub. A separate `/usr/bin/python3 -I` worker uses system Pillow, offline-only
CASC open, 45-second timeout, resource limits, at most 64 IDs, 4 MiB per asset and
1024×1024 maximum input dimensions. This is isolation/lifecycle containment, not
an OS security sandbox. Runtime/model acquisition is never automatic.

GUI previews are upright 64×64 PNG. LCD payloads are prepared 64×64 clockwise-90°
JPEG, at most six slots and 4096 bytes each. This follows the revision-2 Linux
protocol reference; the Python SDK's 60×60 documentation disagrees. Actual LCD
size/orientation remains unverified. No boot logos, firmware, ROM or persistent
programming is exposed. Old LCD contents cannot be restored by a code rollback.

Claim's optional `images` field carries only slot/base64 data, never local paths,
account names or macro bodies. Only that endpoint has a 49152-byte body bound.
Pure header/dimension checks reject common invalid payloads before reservation;
the isolated SDK child fully decodes **all** JPEGs before opening USB. Native write
plans admit only startup, these exact image packets, flush and keep-alive. Short or
uncertain writes are terminal and never retried. Deeper decoder/startup failures
retain the conservative operator-inspection failure latch; they do not silently
retry corrected data.

## Packaging, validation and rollback

Public `.toc`/`.lua` companion files travel in Linux installed source snapshots and
Windows frozen data. The public `.xkb` map travels in the Linux source archive;
installation does not automatically modify desktop configuration. Generated `Data.lua`, game assets, private receipts, models
and native libraries do not. Windows mapped WoW input/voice is not implemented;
ordinary media profiles and other adapters remain unchanged.

Offline tests exercise cache scope/identity, export ownership/backups, Lua escaping,
macro uniqueness/combat deferral, chat ambiguity/draft preservation, packet/image
bounds, no-focus behavior, single taps, owned voice cancellation and cleanup. Native
synthetic-WAV tests can establish executable/config/parser compatibility **without
recording a microphone**; they do not establish speech quality or physical controls.

Before updating a live site, back up its prior dirty source/deployed hub and route
state, stage/hash-check matched hub/receiver code, and explicitly restart only those
services. Preserve the four original routes/native-touchpad mode. Do not silently
activate the deck or record as a deployment check. Rollback restores the prior
code and separately restores/inspects routes. Companion rollback is explicit from
its owned backup (then `/reload`); removing only this owned addon is also possible.
Private model/CASC/cache directories are separate optional dependencies, not global
Voxtype configuration. Do not overwrite intervening user changes during rollback.
