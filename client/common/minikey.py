"""Mini-keyboard profiles and explicit bounded hub operations. No import-time I/O."""
from __future__ import annotations

import http.client
import hashlib
import secrets
import time
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from urllib import error, request
from urllib.parse import urlsplit

from proto.minikey import MiniKeyError, validate_profile
from proto import minikey_media as wire

MAX_PROFILE = 16384
MAX_RESPONSE = 65536
INSPECT_PATH = "/v1/minikey"


def profile_path() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        if not base:
            raise MiniKeyError("LOCALAPPDATA is unset; no profile will be saved.")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    if not Path(base).is_absolute():
        raise MiniKeyError("Profile configuration directory must be absolute.")
    return Path(base) / "portclaim" / "minikey.json"


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise MiniKeyError("Duplicate JSON fields are not allowed.")
        result[key] = value
    return result


def load_profile(path: Path | None = None) -> dict:
    try:
        with (profile_path() if path is None else Path(path)).open("rb") as stream:
            raw = stream.read(MAX_PROFILE + 1)
        if len(raw) > MAX_PROFILE:
            raise MiniKeyError("Profile exceeds the 16 KiB limit.")
        return validate_profile(json.loads(raw, object_pairs_hook=_object))
    except (OSError, ValueError, RecursionError) as exc:
        if isinstance(exc, MiniKeyError):
            raise
        raise MiniKeyError("Could not load a valid local mini-keyboard profile; editor unchanged.") from None


def save_profile(value, path: Path | None = None) -> None:
    """Explicit local save; never read device state or retain compatibility approval."""
    profile = validate_profile(value)
    dest = profile_path() if path is None else Path(path)
    temporary = None
    try:
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temporary = tempfile.mkstemp(prefix=".minikey-", suffix=".tmp", dir=dest.parent)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(profile, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, dest)
    except OSError:
        raise MiniKeyError("Local profile save failed; nothing was sent to the device.") from None
    finally:
        if temporary is not None:
            try:
                Path(temporary).unlink(missing_ok=True)
            except OSError:
                pass


def hub_origin(value: str) -> str:
    try:
        if not isinstance(value, str) or any(c.isspace() or ord(c) < 32 for c in value):
            raise ValueError
        url = urlsplit(value)
        if (url.scheme not in {"http", "https"} or not url.hostname
                or url.username is not None or url.password is not None
                or url.path not in {"", "/"} or any(c in value for c in ("?", "#", "\\"))
                or url.port == 0):
            raise ValueError
        return url.scheme + "://" + url.netloc
    except (ValueError, TypeError):
        raise MiniKeyError("Hub must be an http(s) origin without credentials, path, query or fragment.") from None


def validate_snapshot(value) -> dict:
    def bad():
        raise MiniKeyError("Invalid mini-keyboard inventory response; no compatibility established.")
    if (not isinstance(value, dict) or type(value.get("schema")) is not int or value["schema"] not in (1, 2)
            or value.get("device") != "1189:8890" or value.get("programming_allowed") is not False
            or type(value.get("forwarding_available")) is not bool
            or not isinstance(value.get("devices"), list) or len(value["devices"]) > 16):
        bad()
    if value['schema'] == 1 and value['forwarding_available'] is not False:
        bad()
    if value['schema'] == 2:
        if type(value.get('apply_available')) is not bool or type(value.get('busy')) is not bool:
            bad()
        last = value.get('last_apply')
        if last is not None:
            if (not isinstance(last, dict) or last.get('state') not in ('preparing','started','uncertain','not-sent','reports-sent')
                    or type(last.get('completed')) is not int or type(last.get('total')) is not int
                    or not 0 <= last['completed'] <= last['total'] <= 18
                    or (last['state']=='reports-sent' and last['completed']!=last['total'])
                    or (last['state'] in ('preparing','not-sent') and last['completed']!=0)):
                bad()
    ids = set()
    for device in value["devices"]:
        if not isinstance(device, dict):
            bad()
        identity = device.get("connection_id")
        if (not isinstance(identity, str) or len(identity) > 128
                or re.fullmatch(r"[0-9]+-[0-9]+(?:\.[0-9]+)*", identity) is None or identity in ids):
            bad()
        ids.add(identity)
        if value['schema'] == 2 and device.get('generation') is not None:
            try:wire.secret(device['generation'])
            except ValueError:bad()
        for field in ("manufacturer", "product"):
            text = device.get(field)
            if not isinstance(text, str) or len(text) > 128 or any(not c.isprintable() for c in text):
                bad()
        digest = device.get("descriptor_sha256")
        if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            bad()
        interfaces = device.get("interfaces")
        if not isinstance(interfaces, list) or len(interfaces) > 64:
            bad()
        for interface in interfaces:
            if not isinstance(interface, dict):
                bad()
            for key in ("number", "alternate", "class", "subclass", "protocol"):
                if type(interface.get(key)) is not int or not 0 <= interface[key] <= 255:
                    bad()
            endpoints = interface.get("endpoints")
            if (not isinstance(endpoints, list) or len(endpoints) > 16
                    or any(type(e) is not int or not 0 <= e <= 255 for e in endpoints)):
                bad()
    return value


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise MiniKeyError("Hub redirect refused; the authentication token was not forwarded.")


class MiniKeyClient:
    """No redirects, environment proxies, URL credentials or automatic retries."""
    def __init__(self, hub: str, token: str, *, session=None):
        self.origin = hub_origin(hub)
        if (not isinstance(token, str) or not 1 <= len(token) <= 4096
                or any(ord(c) < 33 or ord(c) > 126 for c in token)):
            raise MiniKeyError("Set USB_LOOM_TOKEN to use the hub.")
        self._token = token
        self.session = wire.secret(session) if session is not None else secrets.token_hex(32)
        self._opener = request.build_opener(request.ProxyHandler({}), _NoRedirect())

    def _request(self, path, body=None, *, lease=None):
        headers = {'X-Usb-Loom-Token':self._token, wire.SESSION_HEADER:self.session,
                   'Accept':'application/json', 'Content-Type':'application/json'}
        if lease is not None:
            headers[wire.LEASE_HEADER] = wire.secret(lease)
        return request.Request(self.origin+path, method='GET' if body is None else 'POST',
                               data=None if body is None else json.dumps(body).encode(), headers=headers)

    def _open(self, req, timeout=5):
        try:
            response = self._opener.open(req, timeout=timeout)
            if response.status != 200:
                response.close()
                raise MiniKeyError('Hub rejected the mini-keyboard operation.')
            return response
        except error.HTTPError as exc:
            code=exc.code;exc.close()
            message = {404:'This hub needs a mini-keyboard update.',
                       401:'Hub authorization failed; check USB_LOOM_TOKEN.',
                       403:'Hub authorization failed; check USB_LOOM_TOKEN.',
                       409:'Device busy, proposal expired, or prior write uncertain. Stop media/inspect; do not retry a write blindly.',
                       400:'Invalid mini-keyboard request; check target, report3 and layer 1.',
                       503:'Mini-keyboard operation disabled or unavailable on this hub.'}.get(code,'Hub request failed.')
            raise MiniKeyError(message) from None
        except (OSError,http.client.HTTPException,ValueError):
            raise MiniKeyError('Hub request failed. A write outcome may be unknown; inspect before any new operation.') from None

    def _json(self, path, body=None, *, lease=None, timeout=5):
        try:
            with self._open(self._request(path,body,lease=lease),timeout) as response:
                raw=bytearray();deadline=time.monotonic()+10
                while True:
                    chunk=response.read1(min(4096,MAX_RESPONSE-len(raw)))
                    raw.extend(chunk)
                    if len(raw)>=MAX_RESPONSE or time.monotonic()>deadline:
                        raise MiniKeyError('Hub response exceeded its size/time limit.')
                    if not chunk:break
                return json.loads(raw,object_pairs_hook=_object)
        except MiniKeyError:
            raise
        except (OSError,http.client.HTTPException,ValueError,RecursionError):
            raise MiniKeyError('Invalid/incomplete hub response. Do not retry a potentially completed write.') from None

    def snapshot(self):
        return validate_snapshot(self._json(INSPECT_PATH))

    def prepare(self, target, profile):
        target=wire.target(target);profile=validate_profile(profile)
        result=self._json(INSPECT_PATH+'/prepare',{'target':target,'profile':profile})
        try:
            expected=hashlib.sha256(json.dumps(profile,sort_keys=True,separators=(',',':')).encode()).hexdigest()
            if (not isinstance(result,dict) or result.get('target')!=target or result.get('profile')!=profile
                    or result.get('profile_sha256')!=expected or type(result.get('total')) is not int
                    or result['total']!=3*sum(a!='unchanged' for a in profile['bindings'].values())
                    or type(result.get('expires_in')) is not int or not 1<=result['expires_in']<=60):
                raise ValueError
            wire.secret(result['operation'])
        except (ValueError,KeyError,TypeError):
            raise MiniKeyError('Invalid prepared operation; nothing will be applied.') from None
        return result

    def apply(self, operation, profile_sha256, *, accept_no_backup=False):
        if accept_no_backup is not True:
            raise MiniKeyError('Explicit persistent-write/no-backup confirmation is required.')
        result=self._json(INSPECT_PATH+'/apply',{'operation':wire.secret(operation),
                          'profile_sha256':wire.secret(profile_sha256),'accept_no_backup':True},timeout=30)
        if (not isinstance(result,dict) or result.get('operation')!=operation
                or result.get('profile_sha256')!=profile_sha256
                or result.get('state') not in ('preparing','started','uncertain','not-sent','reports-sent')
                or type(result.get('completed')) is not int or type(result.get('total')) is not int
                or not 0<=result['completed']<=result['total']<=18
                or (result['state']=='reports-sent' and result['completed']!=result['total'])
                or (result['state'] in ('preparing','not-sent') and result['completed']!=0)):
            raise MiniKeyError('Invalid write result. Outcome unknown; inspect, do not retry.')
        return result

    def cancel(self):
        return self._json(INSPECT_PATH+'/cancel',{})

    def claim(self, target):
        result=self._json(INSPECT_PATH+'/claim',{'target':wire.target(target)})
        try:return wire.secret(result['lease'])
        except (ValueError,KeyError,TypeError):
            raise MiniKeyError('Invalid media lease; nothing will be injected.') from None

    def release(self, lease):
        return self._json(INSPECT_PATH+'/release',{},lease=lease)

    def stream(self, lease):
        response=self._open(self._request(INSPECT_PATH+'/stream',lease=lease),1.5)
        if response.headers.get('Content-Type')!=wire.CONTENT_TYPE:
            response.close()
            raise MiniKeyError('Invalid media stream type.')
        return response
