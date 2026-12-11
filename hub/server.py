#!/usr/bin/env python3
"""usb-loom hub — inventory + claim routes + HID stream.

Control: HTTP :27180
Data:    UDP SB10 (HID), AU10 (mic), or TP10 (trackpad) to the claimed dest

    python3 hub/server.py --control-port 27180
    python3 client/claim.py --hub http://HUB:27180 claim ta320 --dest DEST:27182
"""

from __future__ import annotations

import hmac
import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import audio as audio_hub  # noqa: E402
import bluetooth_control as bluetooth_hub  # noqa: E402
import minikey as minikey_hub  # noqa: E402
import minikey_control  # noqa: E402
import microphone as microphone_hub  # noqa: E402
import control_surface_control as surface_control  # noqa: E402
import trackpad as trackpad_hub  # noqa: E402
import webcam as webcam_hub  # noqa: E402
from hid import (  # noqa: E402
    ADAPTERS,
    EvdevDevice,
    encode_sb10,
    iter_event_nodes,
    open_matching,
)

CLAIMABLE = set(ADAPTERS) | {"mic", "magictrackpad", "webcam"}
HID_ADAPTERS = set(ADAPTERS)

DEFAULT_TOKEN = os.environ.get("USB_LOOM_TOKEN", "").strip()


class Registry:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        # device adapter name -> {client_id, dest_host, dest_port, claimed_at}
        self.routes: dict[str, dict] = {}
        self.clients: dict[str, dict] = {}
        self.microphone = microphone_hub.Microphone(self.lock, self.routes)
        self.camera = webcam_hub.Camera(enabled=os.environ.get("USB_LOOM_CAMERA_ENABLED") == "1")

    def snapshot(self) -> dict:
        with self.lock:
            result = {"clients": dict(self.clients), "routes": dict(self.routes)}
        camera = self.camera.route()
        if camera:
            result["routes"]["webcam"] = camera
        return result

    def register(self, body: dict) -> dict:
        client_id = str(body.get("id") or "").strip()
        if not client_id:
            raise ValueError("id required")
        rec = {
            "id": client_id,
            "name": body.get("name") or client_id,
            "host": body.get("host") or "",
            "data_port": int(body.get("data_port") or 27182),
            "seen": time.time(),
        }
        with self.lock:
            self.clients[client_id] = rec
        return rec

    def claim(self, adapter: str, body: dict, peer: str = "") -> dict:
        if adapter == "webcam":
            return self.camera.claim(body, peer)
        if adapter not in CLAIMABLE:
            raise ValueError(f"unknown adapter {adapter}")
        dest = body.get("dest") or ""
        if ":" not in str(dest):
            raise ValueError("dest must be host:port")
        host, port_s = str(dest).rsplit(":", 1)
        route = {
            "adapter": adapter,
            "client_id": body.get("client_id") or host,
            "dest_host": host,
            "dest_port": int(port_s),
            "claimed_at": time.time(),
        }
        if adapter == "magictrackpad":
            native = body.get("native_touchpad", False)
            if type(native) is not bool:
                raise ValueError("native_touchpad must be a boolean")
            route["native_touchpad"] = native
        with self.lock:
            if adapter == "mic":
                self.microphone._claim(route)
            else:
                self.routes[adapter] = route
        return route

    def release(self, adapter: str, *, lease: str = "", peer: str = "") -> None:
        if adapter == "webcam":
            self.camera.release(lease, peer)
            return
        with self.lock:
            if adapter == "mic":
                self.microphone._release()
            else:
                self.routes.pop(adapter, None)

    def route(self, adapter: str) -> dict | None:
        if adapter == "webcam":
            return self.camera.route()
        with self.lock:
            rec = self.routes.get(adapter)
            return dict(rec) if rec else None


REG = Registry()
BLUETOOTH = bluetooth_hub.BluetoothService(enabled=os.environ.get("USB_LOOM_BLUETOOTH_ENABLED") == "1")
MINIKEY = minikey_control.Service(enabled=os.environ.get("USB_LOOM_MINIKEY_ENABLED") == "1")
SURFACES = surface_control.Service()  # Construction never loads SDKs or opens devices.


def inventory() -> list[dict]:
    rows = []
    for path in iter_event_nodes():
        try:
            dev = EvdevDevice(path)
        except OSError:
            continue
        adapters = [name for name, adp in ADAPTERS.items() if adp.matches(dev)]
        if trackpad_hub.matches(dev):
            adapters.append("magictrackpad")
        named = [name for name in adapters if name != "generic"]
        if named:
            adapters = named
        rows.append(
            {
                "path": str(dev.path),
                "name": dev.name,
                "vid": f"{dev.id.vendor:04X}",
                "pid": f"{dev.id.product:04X}",
                "adapters": adapters,
                "kind": "hid",
            }
        )
        dev.close()
    try:
        minis = minikey_hub.snapshot()['devices']
    except (OSError, ValueError):
        minis = []
        rows.append({'kind':'media', 'name':'MINI inventory unavailable', 'adapters':[], 'available':False})
    for mini in minis:
        rows.append({'kind':'media', 'name':mini['product'] or 'MINI keyboard',
                     'vid':'1189', 'pid':'8890', 'connection_id':mini['connection_id'],
                     'adapters':['minikey'] if MINIKEY.enabled else [],
                     'requires_explicit_mapper':True})
    try:
        for surface in SURFACES.backend.snapshot():
            rows.append({'kind': 'control-surface', 'name': surface['product'],
                         'vid': surface['vid'], 'pid': surface['pid'],
                         'connection_id': surface['connection_id'], 'model': surface['model'],
                         'adapters': ['control_surface'], 'requires_explicit_mapper': True,
                         'qualified': surface['qualified']})
    except (OSError, ValueError):
        rows.append({'kind': 'control-surface', 'name': 'Surface inventory unavailable',
                     'adapters': [], 'available': False})
    rows.extend(audio_hub.inventory())
    for row in webcam_hub.inventory():
        row["camera_enabled"] = REG.camera.enabled
        if not REG.camera.enabled:
            row["adapters"] = []
        rows.append(row)
    return rows


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        if getattr(self, "path", "").startswith(("/v1/devices/webcam", "/v1/bluetooth", "/v1/minikey", "/v1/control-surfaces", "/v1/microphone")):
            # Never log sensitive URLs, session/lease headers or private payloads.
            sys.stderr.write("hub: private control request completed\n")
        else:
            sys.stderr.write("hub: " + (fmt % args) + "\n")

    def _auth(self) -> bool:
        token = self.headers.get("X-Usb-Loom-Token", "")
        return bool(DEFAULT_TOKEN) and hmac.compare_digest(token.encode(), DEFAULT_TOKEN.encode())

    def _json(self, code: int, payload: dict | list) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if self.headers.get("Transfer-Encoding") or length < 0 or length > 65536:
            raise ValueError("invalid control request length")
        if self.path.startswith('/v1/control-surfaces/') and length > (
                surface_control.wire.MAX_OUTPUT if self.path in ('/v1/control-surfaces/claim',
                                                                 '/v1/control-surfaces/output') else 4096):
            raise ValueError('Surface control request too large')
        if length == 0:
            return {}
        self.connection.settimeout(3)
        raw = self.rfile.read(length)
        if self.path.startswith(('/v1/minikey/', '/v1/control-surfaces/', '/v1/microphone')):
            if len(raw) != length:
                raise ValueError('Truncated private control request')
            def unique(pairs):
                result = {}
                for key, value in pairs:
                    if key in result:
                        raise ValueError('Duplicate private control JSON field')
                    result[key] = value
                return result
            body = json.loads(raw.decode('utf-8') or '{}', object_pairs_hook=unique)
        else:
            body = json.loads(raw.decode('utf-8') or '{}')
        if not isinstance(body, dict):
            raise ValueError("control request must be an object")
        return body

    def do_GET(self) -> None:
        if not self._auth():
            return self._json(401, {"error": "token"})
        path = urlparse(self.path).path
        if path == webcam_hub.mjpeg.STREAM_PATH:
            if self.path != path:
                return self._json(400, {"error": "camera credentials belong in headers, not URLs"})
            return self._camera_stream()
        if path == "/v1/bluetooth":
            try:
                if self.path != path:
                    raise bluetooth_hub.BluetoothError("Bluetooth parameters belong in headers/body, not URLs", 400)
                return self._json(200, BLUETOOTH.snapshot(self.headers.get(bluetooth_hub.SESSION_HEADER, "")))
            except bluetooth_hub.BluetoothError as exc:
                return self._json(exc.status, {"error": str(exc)})
        if path == "/v1/minikey/stream":
            if self.path != path:
                return self._json(400, {"error": "media credentials belong in headers, not URLs"})
            return self._minikey_stream()
        if path == "/v1/minikey":
            if self.path != path:
                return self._json(400, {"error": "mini-keyboard inspection takes no parameters"})
            try:
                return self._json(200, MINIKEY.snapshot())
            except (OSError, ValueError):
                return self._json(503, {"error": "mini-keyboard inventory unavailable"})
        if path in ('/v1/control-surfaces', '/v1/control-surfaces/stream'):
            if self.path != path:
                return self._json(400, {'error': 'Surface parameters belong in headers/body, not URLs'})
            if path.endswith('/stream'):
                return self._surface_stream()
            try:
                return self._json(200, SURFACES.snapshot())
            except (OSError, ValueError):
                return self._json(503, {'error': 'Control-surface inventory unavailable'})
        if path == "/v1/microphone":
            if self.path != path:
                return self._json(400, {"error": "microphone inspection takes no parameters"})
            return self._json(200, REG.microphone.snapshot())
        if path == "/v1/health":
            return self._json(200, {"ok": True, "role": "hub"})
        if path == "/v1/devices/magictrackpad/descriptor":
            try:
                return self._json(200, trackpad_hub.descriptor())
            except OSError as exc:
                return self._json(503, {"error": str(exc)})
        if path == "/v1/devices":
            # Feature metadata is independent of physical presence and claims.
            # This does not inspect live reports or authorize a MINI operation.
            surface_enabled = SURFACES.backend.available is True and SURFACES.failure is None
            capabilities = {"minikey": {"schema": 2, "enabled": bool(MINIKEY.enabled)},
                            "control_surface": {"schema": 1, "enabled": surface_enabled,
                                                "qualification_required": not surface_enabled,
                                                "preview": surface_enabled}}
            return self._json(200, {"devices": inventory(), "capabilities": capabilities, **REG.snapshot()})
        if path == "/v1/routes":
            return self._json(200, REG.snapshot())
        return self._json(404, {"error": "not found"})

    def _camera_stream(self) -> None:
        started = False
        dropped_frames = 0
        self.close_connection = True
        self.connection.settimeout(1)
        self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)
        try:
            camera = REG.camera
            token = self.headers.get(webcam_hub.mjpeg.LEASE_HEADER, "")
            with camera.session(token, self.client_address[0]) as (lease, capture):
                sequence = 0
                while camera.alive(lease):
                    frame = capture.read()
                    if frame is None:
                        continue
                    try:
                        webcam_hub.mjpeg.validate_jpeg(frame, lease.mode)
                    except ValueError:
                        # A malformed hardware frame is a drop, not a disconnect.
                        # Never send it, refresh the lease, or relax wire validation.
                        # Persistent bad capture still hits the existing deadlines.
                        dropped_frames += 1
                        if dropped_frames == 1:
                            sys.stderr.write("hub: camera dropping invalid MJPEG frames (payloads withheld)\n")
                        continue
                    if not camera.alive(lease):
                        break
                    if not started:
                        self.send_response(200)
                        self.send_header("Content-Type", webcam_hub.mjpeg.CONTENT_TYPE)
                        self.send_header("Cache-Control", "no-store, private")
                        self.send_header("X-Accel-Buffering", "no")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        started = True
                    sequence += 1
                    self.wfile.write(webcam_hub.mjpeg.frame_header(len(frame), sequence))
                    self.wfile.write(frame)
                    self.wfile.write(b"\r\n")
                    camera.touch(lease)
                if not started:
                    self._json(503, {"error": "camera did not produce a frame before lease expiry"})
        except (webcam_hub.CameraError, OSError, ValueError) as exc:
            if not started:
                try:
                    self._json(getattr(exc, "status", 503), {"error": "camera unavailable: " + str(exc)})
                except OSError:
                    pass  # Disconnected requester; context manager already closed capture.
        finally:
            if dropped_frames:
                sys.stderr.write(f"hub: camera stream discarded {dropped_frames} invalid MJPEG frames\n")

    def _minikey_stream(self) -> None:
        from collections import deque
        wire = minikey_control.wire
        started = False
        self.close_connection = True
        self.connection.settimeout(1)
        self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        try:
            with MINIKEY.stream(self.headers.get(wire.SESSION_HEADER, ''), self.client_address[0],
                                self.headers.get(wire.LEASE_HEADER, '')) as (lease, capture):
                self.send_response(200)
                self.send_header('Content-Type', wire.CONTENT_TYPE)
                self.send_header('Cache-Control', 'no-store, private')
                self.send_header('Connection', 'close')
                self.send_header('X-Accel-Buffering', 'no')
                self.end_headers()
                started = True
                sequence = 1
                self.wfile.write(wire.encode(sequence, int(time.monotonic()*1000)))
                MINIKEY.touch(lease)
                deadline = time.monotonic()+3600
                last_frame = time.monotonic()
                recent = deque()
                while MINIKEY.alive(lease) and time.monotonic()<deadline:
                    actions = capture.read(.25)
                    if not actions and time.monotonic()-last_frame < .25:
                        continue
                    for action, captured_at in actions or [(None, None)]:
                        if not MINIKEY.alive(lease):
                            break
                        now = time.monotonic()
                        if action is not None:
                            if not -.1 <= now-captured_at <= .5:
                                raise ValueError('Stale media batch; refusing catch-up')
                            while recent and now-recent[0]>1:
                                recent.popleft()
                            if len(recent)>=40:
                                raise ValueError('Media rate limit')
                            recent.append(now)
                        sequence += 1
                        self.wfile.write(wire.encode(sequence,int(now*1000),action))
                        last_frame = now
                        MINIKEY.touch(lease)
        except (OSError, ValueError):
            if not started:
                try:
                    self._json(503, {'error':'Mini-keyboard stream unavailable; inspect target/lease/permissions'})
                except OSError:
                    pass

    def _surface_stream(self) -> None:
        from collections import deque
        wire = surface_control.wire
        started = False
        self.close_connection = True
        self.connection.settimeout(1)
        self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        try:
            owner = surface_control.owner(self.headers.get(wire.SESSION_HEADER, ''), self.client_address[0])
            token = self.headers.get(wire.LEASE_HEADER, '')
            with SURFACES.stream(owner, token) as (model, capture):
                self.send_response(200)
                self.send_header('Content-Type', wire.CONTENT_TYPE)
                self.send_header('Cache-Control', 'no-store, private')
                self.send_header('Connection', 'close')
                self.send_header('X-Accel-Buffering', 'no')
                self.end_headers()
                started = True
                sequence = 1
                self.wfile.write(wire.encode(model, sequence, int(time.monotonic() * 1000)))
                self.wfile.flush()
                SURFACES.touch(owner, token)
                last_frame = time.monotonic()
                recent = deque()
                # The explicit connection lasts until release, peer loss or a
                # bounded liveness failure, not an arbitrary one-hour timer.
                while SURFACES.alive(owner, token):
                    events = capture.read(.25)
                    if not isinstance(events, (list, tuple)) or len(events) > 64:
                        raise ValueError('Invalid/oversized surface batch')
                    if not events and time.monotonic() - last_frame < .25:
                        continue
                    for event, captured_at in events or [(None, None)]:
                        if not SURFACES.alive(owner, token):
                            break
                        now = time.monotonic()
                        if events:
                            if (event is None or type(captured_at) not in (int, float)
                                    or not 0 <= captured_at < 2**53
                                    or not -.1 <= now - captured_at <= .5):
                                raise ValueError('Stale surface batch; refusing catch-up')
                            while recent and now - recent[0] > 1:
                                recent.popleft()
                            if len(recent) >= 120:
                                raise ValueError('Surface event rate limit')
                            recent.append(now)
                        sequence += 1
                        self.wfile.write(wire.encode(model, sequence, int(now * 1000), event))
                        self.wfile.flush()
                        last_frame = now
                        SURFACES.touch(owner, token)
        except (OSError, ValueError, RuntimeError, TypeError):
            if not started:
                try:
                    self._json(503, {'error': 'Surface stream unavailable; inspect target, lease and qualification'})
                except OSError:
                    pass

    def do_POST(self) -> None:
        if not self._auth():
            return self._json(401, {"error": "token"})
        path = urlparse(self.path).path.rstrip("/")
        try:
            body = self._read_body()
            if path == "/v1/microphone":
                if self.path != path:
                    return self._json(400, {"error": "microphone parameters belong in the body"})
                return self._json(200, REG.microphone.action(body))
            if path.startswith('/v1/control-surfaces/'):
                if self.path != path:
                    return self._json(400, {'error': 'Surface parameters belong in headers/body, not URLs'})
                owner = surface_control.owner(self.headers.get(surface_control.wire.SESSION_HEADER, ''),
                                              self.client_address[0])
                if path == '/v1/control-surfaces/claim':
                    return self._json(200, SURFACES.claim(owner, body))
                if path == '/v1/control-surfaces/output':
                    return self._json(200, SURFACES.output(owner, body))
                if path == '/v1/control-surfaces/release':
                    return self._json(200, SURFACES.release(owner, body))
                return self._json(404, {'error': 'Unknown control-surface operation'})
            if path.startswith('/v1/minikey/'):
                if self.path != path:
                    return self._json(400, {'error':'Mini-keyboard parameters belong in headers/body'})
                session = self.headers.get(minikey_control.wire.SESSION_HEADER, '')
                peer = self.client_address[0]
                action = path.rsplit('/',1)[-1]
                if path != '/v1/minikey/'+action:
                    return self._json(404, {'error':'Unknown mini-keyboard operation'})
                if action in ('prepare','apply','claim'):
                    return self._json(200, getattr(MINIKEY,action)(session,peer,body))
                if action == 'cancel' and not body:
                    return self._json(200, MINIKEY.cancel(session,peer))
                if action == 'release' and not body:
                    return self._json(200, MINIKEY.release(session,peer,self.headers.get(minikey_control.wire.LEASE_HEADER,'')))
                return self._json(404, {'error':'Unknown mini-keyboard operation'})
            if path == "/v1/bluetooth/actions":
                if self.path != path:
                    raise bluetooth_hub.BluetoothError("Bluetooth parameters belong in headers/body, not URLs", 400)
                return self._json(200, BLUETOOTH.action(self.headers.get(bluetooth_hub.SESSION_HEADER, ""), body))
            if path == "/v1/clients":
                return self._json(200, REG.register(body))
            if path.startswith("/v1/devices/") and path.endswith("/claim"):
                adapter = path.split("/")[3]
                return self._json(200, REG.claim(adapter, body, self.client_address[0]))
            if path.startswith("/v1/devices/") and path.endswith("/release"):
                adapter = path.split("/")[3]
                REG.release(adapter, lease=self.headers.get(webcam_hub.mjpeg.LEASE_HEADER, ""),
                            peer=self.client_address[0])
                return self._json(200, {"released": adapter})
        except (webcam_hub.CameraError, bluetooth_hub.BluetoothError, minikey_control.MiniKeyControlError,
                surface_control.Error, microphone_hub.Error) as exc:
            return self._json(exc.status, {"error": str(exc)})
        except OSError:
            return self._json(503, {"error": "Device operation unavailable; inspect target and permissions"})
        except (ValueError, json.JSONDecodeError, KeyError, IndexError, RecursionError) as exc:
            return self._json(400, {"error": str(exc)})
        return self._json(404, {"error": "not found"})


def stream_loop(adapter_name: str, hz: int, grab: bool) -> None:
    adapter = ADAPTERS[adapter_name]
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    period = 1.0 / max(30, hz)
    seq = 0
    while True:
        route = REG.route(adapter_name)
        if route is None:
            time.sleep(0.2)
            continue
        dev = open_matching(adapter.matches)
        if dev is None:
            time.sleep(0.5)
            continue
        print(f"stream {adapter_name} {dev.path} -> {route['dest_host']}:{route['dest_port']}")
        if adapter_name == "xboxelite":
            # xpad finishes GIP init after the node appears; reopen so we do not grab a dead fd.
            time.sleep(1.0)
            path = dev.path
            dev.close()
            dev = open_matching(adapter.matches)
            if dev is None:
                time.sleep(0.3)
                continue
            if dev.path != path:
                print(f"xboxelite reopened {dev.path} (was {path})")
        # Skip exclusive grab on xboxelite: Ultrabase TT resets made EVIOCGRAB return ENODEV.
        if grab and adapter_name != "xboxelite":
            dev.grab(True)
        last = 0.0
        try:
            while REG.route(adapter_name):
                try:
                    dev.pump()
                except OSError:
                    print(f"lost {dev.path}")
                    break
                now = time.monotonic()
                if now - last < period:
                    time.sleep(max(0.0, period - (now - last)))
                    continue
                last = now
                seq = (seq + 1) & 0xFFFFFFFF
                current = REG.route(adapter_name)
                if current is None:
                    break
                sock.sendto(
                    encode_sb10(seq, adapter.to_state(dev)),
                    (current["dest_host"], current["dest_port"]),
                )
        finally:
            dev.close()
        time.sleep(0.3)


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="usb-loom hub")
    parser.add_argument("--control-port", type=int, default=int(os.environ.get("USB_LOOM_CONTROL_PORT", 27180)))
    parser.add_argument("--bind", default=os.environ.get("USB_LOOM_BIND", "0.0.0.0"))
    parser.add_argument("--adapter", action="append", default=None, help="stream adapters (default: all)")
    parser.add_argument("--hz", type=int, default=125)
    parser.add_argument("--no-grab", action="store_true")
    args = parser.parse_args(argv)

    if not DEFAULT_TOKEN:
        print("USB_LOOM_TOKEN is required", file=sys.stderr)
        return 2
    adapters = args.adapter or (list(ADAPTERS) + ["mic", "magictrackpad"])
    REG.microphone.available = "mic" in adapters
    if args.adapter is not None and "webcam" not in args.adapter:
        REG.camera.enabled = False
    httpd = ThreadingHTTPServer((args.bind, args.control_port), Handler)
    print(f"usb-loom hub control http://{args.bind}:{args.control_port}  (token is set)")
    for name in adapters:
        if name == "webcam":
            continue  # HTTP pull only; no idle stream/capture thread.
        if name == "mic":
            threading.Thread(
                target=audio_hub.stream_mic,
                args=(REG.microphone,),
                name="stream-mic",
                daemon=True,
            ).start()
            continue
        if name == "magictrackpad":
            threading.Thread(
                target=trackpad_hub.stream_trackpad,
                args=(REG.route, "magictrackpad", args.hz, not args.no_grab),
                name="stream-magictrackpad",
                daemon=True,
            ).start()
            continue
        if name not in HID_ADAPTERS:
            print(f"skip unknown adapter {name}", file=sys.stderr)
            continue
        threading.Thread(
            target=stream_loop,
            args=(name, args.hz, not args.no_grab),
            name=f"stream-{name}",
            daemon=True,
        ).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
