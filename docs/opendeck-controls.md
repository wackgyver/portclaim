# PortClaim Controls for OpenDeck — Preview

Two optional, **drag-and-drop actions** for Linux OpenDeck:

- **PortClaim Microphone** — cut/start the PortClaim microphone stream.
- **PortClaim Camera** — stop/start the existing PortClaim virtual-camera controller.

Each action offers **Toggle stream** (default), **Start stream**, or **Stop stream**
in its property inspector. Put a toggle on one LCD key, or separate Start and Stop
on two keys. Drag them wherever you want; the installer never edits a profile.
AJAZZ AKP03E rev.2 has six LCD keys (OpenDeck positions 0–5). Its other three
buttons have no screen. Dials and multi-actions are not supported by these actions.

This is a **separate action plugin**, `org.portclaim.controls.sdPlugin`. The existing
`org.portclaim.device.sdPlugin` remains transport-only. OpenDeck still owns all
mappings, profiles and images. Neither plugin replaces the other.

## What the screen means

| Display | Meaning |
| --- | --- |
| Green **LIVE** | Fresh microphone capture/forwarding **and** local PCM injection; or fresh decoded video written to the owned virtual camera. Silence is still a live microphone stream. |
| **OFF** | Microphone route absent, hub capture reaped, and local player quiescent; or local camera stopped cleanly and no hub camera route observed. |
| Amber **START / STOP** | Starting or stopping. A request acknowledgement alone is not Live or Off. |
| **NO LINK** | Receiver/status unavailable or stale. This does **not** mean Off. |
| **ERROR** | Operation/cleanup failed or its outcome is uncertain. No automatic mutation retry. |
| **IN USE** | Another route/owner is observed. Actions do not steal or release it. |

Icons contain text and a device/status glyph, not colour alone. OpenDeck's automatic
button-state cycling is disabled; displays follow receiver observations. Multiple
visible instances reflect the same receiver state, including changes through its
normal camera controls and legacy input-route buttons.

The plugin polls local state on a nominal **200 ms** cadence and paints only changes.
The receiver polls hub state while an action client is present. Network, scheduling,
OpenDeck rendering and USB output add latency; **physical toggle-to-audio and
LCD latency are not yet qualified**. This is not a hard real-time guarantee.

**This is software feedback, not a physical privacy lamp.** If the action plugin,
OpenDeck, the provider or the physical connection fails, the LCD can freeze on its
last image. NO LINK can be displayed while the control channel is operating; a
process that has died cannot redraw the device. Do not rely on a frozen LCD as proof
of privacy. No system can retract frames/samples already consumed by another app.

## Microphone: stream cut, not desktop mute

Stop immediately closes this receiver's injection gate, drops incoming/in-flight
AU10 packets and aborts its owned `paplay` process instead of draining queued PCM.
It also requests a revision-checked stop of the matching hub microphone route.
Stop also cancels a pending Start and prevents an in-flight completion from
reopening injection; its remote stop waits for a fresh ownership/revision check.
Toggling during Starting requests Stop, never queues a second Start. The hub
stops/reaps its owned capture process before reporting Off. The local
**virtual microphone stays available**; desktop default devices and app routing
are not changed. Dictation and every app using that PortClaim input go silent.
Other physical microphones, speaker mute and conference-app mute buttons are not
controlled here.

Start is gated until the hub confirms the matching route. Fresh packets then open
a new local PCM player; the virtual sink/source is not recreated. If the start
response is lost, injection stays blocked and the action reports Error, even if a
remote route might have been created. A later explicit Stop can resolve that
route from a fresh observation; the failed Start is never replayed automatically.
A changed hub/destination or receiver shutdown invalidates an in-flight completion
before it can reopen the gate.

A managed Start requires the receiver's **Dest to be a numeric IPv4 address**.
There is no device/IP fallback. This avoids native DNS/NSS delays in the managed
capture path. Legacy hostname routes retain their existing resolution behavior;
a pending legacy lookup can delay a confirmed Stop, but does not open capture
after its route has been cut. The configured microphone USB pin and identity
checks remain mandatory where previously required. No webcam microphone fallback.

Existing explicit GUI Claim / Toggle input routes remain available, including on
older hubs. They coordinate the local gate so an explicit legacy claim can resume
audio after a managed Stop. Their historical claim/replace semantics are unchanged;
the new action API itself never uses an unconditional legacy release.

## Camera

The action uses the running receiver's configured hub and currently selected
camera resolution (30 fps), sharing the **same controller** as GUI Start/Stop.
There is no second camera sink or private plugin camera configuration. FFmpeg,
explicit hub camera opt-in, microphone pin and a separately provisioned exclusive-
caps **PortClaim Camera** loopback remain prerequisites; see [Webcam](webcam.md).

Camera Stop signals the owned local controller immediately, independent of slow
hub status reads or another media operation. It cancels an unsent camera Start.
The display stays Stopping until cleanup completes, and Error if release/cleanup
cannot be confirmed. A later **explicit Start** (GUI or Start-mode action) can retry
a preflight failure or a stream failure whose cleanup was confirmed; it cannot
retry uncertain acquisition/cleanup, and error states never auto-toggle to On.
Hiding the receiver preserves a deliberately started camera;
Quit retains its existing camera cleanup. Opening a profile, settings, plugin or
receiver never starts a camera.

## Installation (explicit operator step)

First update the **hub and Linux receiver together**. The microphone actions require
the new `/v1/microphone` capability; an old hub means microphone NO LINK, not a
fallback to unsafe generic claims. Plan service interruption separately: restarting
the hub can affect all active routes. Back up the deployed versions/private state;
do not restart a working setup merely to inspect this plugin.

With an existing OpenDeck-compatible Python runtime (the provider runtime and
`integrations/opendeck/requirements.txt` suffice):

```sh
python3 tools/install_opendeck_actions.py \
  --source /absolute/path/to/portclaim \
  --python /absolute/path/to/opendeck-runtime/bin/python
```

This creates `~/.config/opendeck/plugins/org.portclaim.controls.sdPlugin` (or the
corresponding `$XDG_CONFIG_HOME` path). It copies public assets and installs a
source-linked launcher. It does **not** install dependencies, restart anything,
open media, connect AJAZZ, assign buttons, or change existing mappings/dials.
An existing destination is refused; inspect/back it up before explicit replacement.
The launcher removes the hub token and inherited loader overrides. The action
plugin never reads the receiver's environment file, URLs or credentials.

Once deliberately installed in OpenDeck, look for the **PortClaim Controls**
category. OpenDeck 2.14.3 caches its sidebar: a first-time installation followed by
CLI `--reload-plugin` can register the plugin without making its new actions visible.
The GUI installer refreshes that list; otherwise a separately approved, controlled
OpenDeck restart may be needed. Confirm the actual sidebar entries, not just a
registration log. Disconnect AJAZZ cleanly before an application restart, preserve
profiles, and reconnect explicitly afterward; do not restart the hub or receiver
for this sidebar issue.

Drag Microphone/Camera onto LCD keys yourself, select Toggle/Start/Stop, and keep
the PortClaim receiver running. Installing the action plugin does not require
changing the AJAZZ provider or replacing its profile. A reload of the already-known
Controls plugin can refresh its implementation without restarting those components.

Rollback: remove only this optional action plugin while OpenDeck is stopped,
restore any deliberately changed mappings from your own backup, and restore
matching hub/receiver source versions under the normal deployment procedure.
Do not roll back source under active processes or blindly replay a failed command.

## Control boundaries

- Linux abstract UNIX socket `portclaim-media-<uid>`, same-UID peer checks on both
  ends, bounded messages/deadlines and one request per connection. Existing
  listeners are not evicted. Other software under the **same UID is trusted**;
  this is not a sandbox against same-user malware.
- IPC exposes status and typed microphone/camera actions only. No URL, token,
  destination, shell command, resolution or arbitrary device comes from OpenDeck.
- A receiver-instance UUID and state revision reject stale actions. Bounded
  duplicate-request history plus fresh revisions prevent duplicate toggles.
- Key **down** only, one action per press; key up merely clears the held latch.
  Provider-generated releases on disconnect cannot turn media on. Appearance,
  property changes, reconnection and startup are observational.
- At most one activation gesture is admitted; no backlog of delayed toggles.
  Expired or disappeared/remapped contexts cannot dispatch an unsent activation.
  Lost mutation replies are followed only by read-only status observations.
- `GET /v1/microphone` returns schema 1, route revision, route, and capture state/
  frame age. Authenticated `POST` accepts exactly `op` (`start`/`stop`), `revision`,
  `client_id`, and `dest`. The registry checks revision and owner/destination and
  changes only the mic route **under the same lock**. Legacy mic mutations advance
  that revision too. Even an already-Off Stop advances the revision, fencing a
  dispatched but delayed Start. Final nonblocking UDP sends share the lock with
  the route cut.
- Hub pipe reads use 50 ms slices with a two-second frame deadline; owned capture
  reap is bounded. Cleanup uncertainty blocks a second capture. New managed
  starts fail terminally rather than automatically reopening/reclaiming hardware.
  Legacy capture retries are retained only for legacy claims.
- AU10 is the existing unauthenticated UDP PCM transport. This feature does not
  upgrade its LAN trust model or authenticate a conferencing app's consumption.

## Source map and tests

`client/linux/opendeck_actions.py` is the OpenDeck adapter;
`integrations/opendeck-actions/` contains public assets/inspector;
`client/linux/media_ipc.py` and `media_controls.py` own local commands/state;
`client/common/media_control.py` owns bounded authenticated hub HTTP;
`client/linux/audio_gate.py` and `audio.py` own injection cut/abort;
`hub/microphone.py` and `hub/audio.py` own route CAS and capture lifecycle.

The action protocol was inspected against OpenDeck **v2.14.3**, commit
`010bee1affb28e02ba5bdb961a1785fd680391f8` (keypad/appearance/settings outbound,
state/image/title inbound, manifest/shared structures). OpenDeck sends
`titleParametersDidChange` after `willAppear`; its non-keypad payload must not
invalidate a visible action. Regression tests cover that sequence, title feedback
during painting, and unrelated inspector notifications without authorizing media
commands. Static source agreement is not installed-binary or hardware qualification.

```sh
PYTHONDONTWRITEBYTECODE=1 python -B -m unittest \
  tests.hub.test_microphone tests.hub.test_audio_pin \
  tests.linux.test_media_controls tests.linux.test_media_ipc \
  tests.linux.test_media_end_to_end tests.linux.test_audio_gate \
  tests.linux.test_opendeck_actions tests.linux.test_opendeck_actions_install
```

Tests use fake players/capture/camera/WebSocket/DOM, disposable owned pipes and
loopback HTTP/abstract sockets. They do not run the installed receiver, manipulate
profiles, capture actual audio/video or press hardware. Native audio cut/start,
actual LCD rendering and physical button acceptance remain a separate explicit
live-validation step. Windows actions are not implemented.
