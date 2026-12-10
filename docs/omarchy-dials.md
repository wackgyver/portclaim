# Optional OpenDeck dial controls for Omarchy

OpenDeck remains the mapper. PortClaim only transports input and display output.
This optional helper provides ordinary local commands for OpenDeck's bundled
**Run Command** action; it has no HID access, capture owner, daemon or reconnect
logic. Nothing is installed or bound by the normal receiver installer.

## Install explicitly

From a reviewed PortClaim checkout or unpacked Linux source artifact:

```sh
python3 tools/install_opendeck_dials.py --dry-run
python3 tools/install_opendeck_dials.py
```

This copies `integrations/omarchy/opendeck_dial_control.py` to
`~/.local/lib/opendeck/dial-controls/control.py` and creates
`~/.local/bin/opendeck-dial-control`. Requires Linux system Python 3 and the
native Omarchy CLI; it does not install dependencies, touch profiles, create
state, apply a shader, change volume/idle policy, launch OpenDeck or restart any
service. Existing destinations, including dangling symlinks, are refused. Back
up and review an existing helper before an explicit replacement; there is no
silent overwrite/upgrade mode. The wrapper clears bundled loader/Python paths
before starting system Python, and native children use a desktop-environment
allowlist rather than inheriting hub/harness credentials.

## Identify physical dials before mapping

OpenDeck shows nine square button slots and **three separate encoder circles**.
It does not reproduce the physical large/small dial arrangement. The bridge maps
`knob_N` to zero-based `Encoder.(N-1)`; that is not a guarantee of physical order.

On one AKP03E rev.2, a user-operated input-only identification pass observed the
large upper dial as `knob_2`, the small dial chosen for screen dimming as `knob_3`,
and the remaining small dial as `knob_1`. Each produced three clockwise `+1`
events. Treat this as one-unit evidence, not an automatic assignment for others.

Back up the selected OpenDeck profile privately and preserve all nine button
slots. An empty encoder does not emit the UI press highlight. A non-hardware
alternative for identifying circles is to temporarily assign **Run Command** to
just the three encoders, leave down/up/file fields empty, set their rotation
commands to `printf 'Encoder 1'`, `printf 'Encoder 2'`, and `printf 'Encoder 3'`,
and enable command output as the title. Rotate one physical dial at a time and
observe which circle's title changes. These commands do not inject keys or
change brightness. Replace these temporary actions/settings with the intended
bindings afterward. Do not test by double-clicking a live UI slot: that can
trigger a virtual press and execute its action.

If instead using a separate input-only CS/1 observer, explicitly disconnect the
OpenDeck owner first and require confirmed hub idle/availability. Never open a
second capture or steal a lease. SDK initialization clears LCD images and sets
brightness to 50%; rolling software back cannot recover arbitrary erased images.

## Fixed actions

Use absolute helper paths in OpenDeck if your plugin environment lacks
`~/.local/bin` in PATH. The examples use `$HOME` to avoid publishing a site path.
For each Run Command action, leave **down** and **file** empty and **show command
output** disabled. `%d` is OpenDeck's signed integer rotation-tick placeholder.

| Function | Rotation command | Dial up (press/release) command |
|---|---|---|
| System volume | `"$HOME/.local/bin/opendeck-dial-control" volume %d` | `"$HOME/.local/bin/opendeck-dial-control" mute` |
| Streamed-picture dimming | `"$HOME/.local/bin/opendeck-dial-control" dim %d` | `"$HOME/.local/bin/opendeck-dial-control" idle-toggle` |

Volume changes by **2 percentage points per tick** through `omarchy audio output
volume`; its native increase path stops at 100%. This does not constrain other
applications' volume controls. Rotation follows native Omarchy behavior and
unmutes the sink. Mute uses the native toggle and debounce. Idle uses
`omarchy toggle idle`, the same Stay Awake / Allow Idle Lock & Screensaver policy
as the Omarchy UI—not mouse right-click injection. Commands have bounded
execution/locking and do not retry failures automatically.

For the remaining dial use bundled **Device Brightness**. Rotation adjusts
OpenDeck brightness by **1 percentage point per tick**, clamped to 0–100%.
To blank on release, the existing action needs these settings:

```json
{"action":"set","value":0}
```

OpenDeck 2.14.3 hides its brightness inspector fields for encoders, but its
backend honors these settings on dial-up. For an already-created action, the
supported CLI route is:

```sh
opendeck --process-message '{"event":"setSettings","context":"DEVICE.PROFILE.Encoder.INDEX.0","payload":{"action":"set","value":0}}'
```

Replace the context with the **exact existing** device/profile/zero-based encoder
index; do not run that placeholder or guess a first matching device. This replaces
the instance's settings and cannot create/change its action type. Dispatch is
fire-and-forget: an exit status is not an application receipt. Verify the exact
saved action after OpenDeck's normal profile flush or clean exit, then test with
the user. Do not edit cached live profile files: they are periodically rewritten.
An offline edit requires a private backup and confirmed deregistration/cache
eviction or a clean application exit, plus preservation of unrelated mappings.

Brightness zero is **not** a clear-screen command and does not erase images. It
is not a previous-level toggle: clockwise rotation raises brightness from zero.
OpenDeck's built-in device brightness is **global across its connected devices**.
Use this binding only when that scope is intended; revisit it if another deck is
added. The observed installation had only the AJAZZ provider enabled and local
Elgato capture disabled.

## Software dimming boundary and recovery

The helper is deliberately scoped to **one SDR/sRGB Hyprland output named
`SUNSHINE`**. It does not control a physical backlight or the Moonlight client's
screen. It uses the current compositor identity from the desktop environment,
changes an owned screen shader in 5-point steps, and refuses another owner's
shader, modified helper shaders or additional/non-sRGB outputs.

- Range is **25–100%** so a dial cannot black out the remote desktop.
- No persistent Hyprland config is edited. A compositor config reload clears the
  override; the next dial turn reconciles from the actual empty/owned shader.
- Private generated shader files and a bounded lock live under
  `~/.local/state/opendeck-dial-control/`; there is no background process.
- Manual recovery: `~/.local/bin/opendeck-dial-control reset`. It only removes
  this helper's shader and refuses a foreign one. It can reset an owned shader
  even if the output topology changed.
- Before uninstalling, reset owned dimming and remove the corresponding OpenDeck
  actions. Then remove only the installed helper/launcher and inactive owned
  state after checking for local edits/running commands. No original compositor
  config needs restoration.

Captured-pixel checks on Hyprland 0.56.2 with Sunshine's `wlr` capture path measured
an owned white patch as RGB 255 → 166 → 255 for 65% dimming, and 255 → 242 → 255
for the installed helper's 95% setting/reset, without compositor errors. The user
subsequently reported the configured dial controls working. This is bounded
one-setup acceptance, not universal hardware/action-plugin qualification; the
AJAZZ integration remains Preview. Verify other compositor/capture versions and
client presentation separately. Gamma/backlight controls are not assumed to
modify captured pixels.

## Offline validation

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest \
  tests.linux.test_opendeck_dials tests.linux.test_opendeck_dials_install
```

Tests use fake desktop/audio operations and temporary homes. Optional GLSL
validation runs only when `glslangValidator` exists. The installed Omarchy-volume
script can be checked with fake sink/audio/OSD commands; that test is skipped on
non-Omarchy hosts. These tests never operate real volume, idle policy, displays,
profiles, services or USB hardware.
