#!/bin/sh
# Headless usb-loom hub on Debian 12/13 or a privileged LXC.
# usb-loom is the engine; PortClaim is the product display name.
set -eu

TOKEN="${USB_LOOM_TOKEN:-}"
CONTROL="${USB_LOOM_CONTROL_PORT:-27180}"
BLUETOOTH=0
MINIKEY=0
if [ "${USB_LOOM_MINIKEY_ENABLED:-}" = "1" ]; then MINIKEY=1; fi
if [ "${USB_LOOM_BLUETOOTH_ENABLED:-}" = "1" ]; then BLUETOOTH=1; fi

while [ $# -gt 0 ]; do
  case "$1" in
    --host) shift 2 ;; # kept for Deploy-Hub.ps1 compatibility; claims pick dest
    --port) shift 2 ;;
    --adapter) shift 2 ;;
    --token) TOKEN="$2"; shift 2 ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

if [ -z "$TOKEN" ]; then
  echo "USB_LOOM_TOKEN or --token is required" >&2
  exit 2
fi

if [ "$(id -u)" -ne 0 ]; then
  echo "run as root" >&2
  exit 1
fi

HERE="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
ROOT="$(CDPATH= cd -- "$HERE/.." && pwd)"

export DEBIAN_FRONTEND=noninteractive
# Only install what is missing. Do not list systemd/openssh — a reinstall
# of those pulls security bumps and can bounce the only console.
need=""
packages="python3 alsa-utils"
if [ "$MINIKEY" = "1" ]; then packages="$packages libusb-1.0-0"; fi
# Opt-in only; the receiver never installs or runs a local Bluetooth backend.
if [ "$BLUETOOTH" = "1" ]; then packages="$packages bluez python3-dbus-next"; fi
for pkg in $packages; do
  if ! dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null | grep -q 'install ok installed'; then
    need="$need $pkg"
  fi
done
if [ -n "$need" ]; then
  apt-get update
  # shellcheck disable=SC2086
  apt-get install -y --no-install-recommends $need
fi

# Lid closed on the Ultrabase must not S3 the hub.
sh "$HERE/always-on.sh"
# PVE kernel defaults to performance; this appliance parks ondemand.
# Fan curve is thinkfan. Neither script restarts usb-loom-hub.
sh "$HERE/cpu-quiet.sh"
sh "$HERE/fan-quiet.sh"

install -d /usr/local/lib/usb-loom
install -m 0755 "$ROOT/hub/hid.py" "$ROOT/hub/server.py" "$ROOT/hub/audio.py" "$ROOT/hub/microphone.py" "$ROOT/hub/trackpad.py" "$ROOT/hub/webcam.py" "$ROOT/hub/v4l2_capture.py" "$ROOT/hub/storage.py" "$ROOT/hub/storage_unmount.py" /usr/local/lib/usb-loom/
install -m 0644 "$ROOT/hub/bluetooth_control.py" "$ROOT/hub/bluetooth_bluez.py" /usr/local/lib/usb-loom/
# MINI operations remain opt-in and explicit; installing modules performs no USB I/O.
install -m 0644 "$ROOT/hub/minikey.py" "$ROOT/hub/minikey_backend.py" "$ROOT/hub/minikey_control.py" /usr/local/lib/usb-loom/
install -m 0644 "$ROOT/proto/minikey.py" /usr/local/lib/usb-loom/minikey_protocol.py
install -m 0644 "$ROOT/proto/minikey_media.py" /usr/local/lib/usb-loom/minikey_media.py
# SDK bridge only. The pinned akp03e-sdk runtime is separately provisioned;
# module installation never imports it or activates a device.
install -m 0644 "$ROOT/hub/control_surface.py" "$ROOT/hub/control_surface_control.py" "$ROOT/hub/control_surface_worker.py" "$ROOT/hub/control_surface_akp03e.py" "$ROOT/hub/control_surface_sdk.py" /usr/local/lib/usb-loom/
install -m 0644 "$ROOT/proto/control_surface.py" /usr/local/lib/usb-loom/control_surface_protocol.py
install -m 0644 "$ROOT/docs/streamdock-sdk-LICENSE.txt" "$ROOT/docs/ajazz-akp03e-sdk-LICENSE.txt" /usr/local/lib/usb-loom/
install -m 0644 "$ROOT/proto/sb10.py" /usr/local/lib/usb-loom/sb10.py
install -m 0644 "$ROOT/proto/au10.py" /usr/local/lib/usb-loom/au10.py
install -m 0644 "$ROOT/proto/tp10.py" /usr/local/lib/usb-loom/tp10.py
install -m 0644 "$ROOT/proto/tp_native.py" /usr/local/lib/usb-loom/tp_native.py
install -m 0644 "$ROOT/proto/mjpeg.py" /usr/local/lib/usb-loom/mjpeg.py
# Inert without separately approved read-only mounts/policy and restricted SSH key.
install -m 0644 "$ROOT/proto/storage_wire.py" /usr/local/lib/usb-loom/storage_wire.py
# Still inert: does not authorize a key, create a lock/policy, or unmount anything.
install -m 0755 "$HERE/storage-unmount-command" /usr/local/lib/usb-loom/storage-unmount-command
cat > /usr/local/sbin/usb-loom-hub <<'EOF'
#!/bin/sh
exec /usr/bin/python3 /usr/local/lib/usb-loom/server.py "$@"
EOF
chmod 0755 /usr/local/sbin/usb-loom-hub

cat > /etc/usb-loom.env <<EOF
USB_LOOM_TOKEN=$TOKEN
USB_LOOM_CONTROL_PORT=$CONTROL
USB_LOOM_BIND=0.0.0.0
USB_LOOM_BLUETOOTH_ENABLED=$BLUETOOTH
USB_LOOM_MINIKEY_ENABLED=$MINIKEY
EOF
chmod 0640 /etc/usb-loom.env

install -m 0644 "$HERE/usb-loom-hub.service" /etc/systemd/system/usb-loom-hub.service
install -m 0644 "$HERE/99-usb-loom.rules" /etc/udev/rules.d/99-usb-loom.rules
sh "$HERE/dock-usb.sh"
udevadm control --reload-rules || true
udevadm trigger --subsystem-match=usb || true

systemctl daemon-reload
udevadm control --reload-rules || true
systemctl enable usb-loom-hub.service
# enable --now will not reload an already-running unit; always bounce.
systemctl restart usb-loom-hub.service

echo
echo "usb-loom hub on :$CONTROL  (token is set, not printed)"
echo "From a client:  python client/claim.py --hub http://HUB:$CONTROL devices"
