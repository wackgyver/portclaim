"""Explicit CS/1 HTTP operations and local receiver profiles. No startup I/O."""
from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import tempfile
import threading
import time
from urllib import error, request
from urllib.parse import urlsplit

from client.common.minikey import hub_origin as _hub_origin
from proto import control_surface as wire

MAX_PROFILE = wire.MAX_PROFILE
MAX_RESPONSE = 65536
INSPECT_PATH = '/v1/control-surfaces'
JSON_DEADLINE = 6.0  # Includes resolution, connection, response headers and body.
STREAM_OPEN_DEADLINE = 6.0  # Includes bounded native SDK startup; reads remain short.
STREAM_READ_DEADLINE = 1.5
# Native getaddrinfo cannot be interrupted. At most two such helpers process-wide;
# a stuck resolver consumes a slot until it returns, never an unbounded backlog.
_RESOLVERS = threading.BoundedSemaphore(2)


class SurfaceError(ValueError):
    """Safe, fixed user-facing error; never include server bodies or credentials."""


def hub_origin(value):
    try:
        if not isinstance(value, str) or any(not c.isprintable() for c in value):
            raise ValueError
        return _hub_origin(value)
    except ValueError:
        raise SurfaceError('Hub must be an http(s) origin without credentials, path, query or fragment.') from None


def load_profile(path):
    """Explicit import only; profiles are receiver intent, never device backups."""
    try:
        with Path(path).open('rb') as stream:
            raw = stream.read(MAX_PROFILE + 1)
        if len(raw) > MAX_PROFILE:
            raise ValueError
        return wire.validate_profile(json.loads(raw, object_pairs_hook=wire.unique_object))
    except (OSError, ValueError, TypeError, RecursionError):
        raise SurfaceError('Could not import a valid bounded local profile; editor unchanged.') from None


def save_profile(value, path):
    profile = wire.validate_profile(value)
    raw = (json.dumps(profile, indent=2, sort_keys=True) + '\n').encode('utf-8')
    if len(raw) > MAX_PROFILE:
        raise SurfaceError('Profile exceeds its size limit.')
    temporary = None
    try:
        dest = Path(path)
        fd, temporary = tempfile.mkstemp(prefix='.surface-', suffix='.tmp', dir=dest.parent)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, dest)
    except (OSError, ValueError, TypeError):
        raise SurfaceError('Local profile export failed; nothing was sent to a device.') from None
    finally:
        if temporary is not None:
            try:
                Path(temporary).unlink(missing_ok=True)
            except OSError:
                pass


def _text(value, limit):
    return isinstance(value, str) and len(value) <= limit and all(c.isprintable() for c in value)


def validate_snapshot(value):
    try:
        if not isinstance(value, dict) or type(value.get('schema')) is not int:
            raise ValueError
        schema = value['schema']
        common = {'schema', 'available', 'reason', 'busy', 'devices'}
        if schema == 1:
            # Legacy peers can describe only their original StreamDock templates.
            if set(value) != common | {'sdk_revision'} or value['sdk_revision'] != wire.SDK_REVISION:
                raise ValueError
        elif schema in (2, 3):
            if (set(value) not in (common | {'sdk_revisions'}, common | {'sdk_revisions', 'output'})
                    or value['sdk_revisions'] != wire.SDK_REVISIONS
                    or ('output' in value and value['output'] != wire.OUTPUT_CAPABILITIES)):
                raise ValueError
        else:
            raise ValueError
        if (type(value['available']) is not bool or type(value['busy']) is not bool
                or not _text(value['reason'], 512)
                or not isinstance(value['devices'], list) or len(value['devices']) > 64):
            raise ValueError
        devices, ids = [], set()
        for row in value['devices']:
            fields = {'connection_id', 'generation', 'model', 'vid', 'pid',
                      'usb_revision', 'product', 'qualified'}
            if schema == 3:
                fields.add('capture_available')
            if not isinstance(row, dict) or set(row) != fields:
                raise ValueError
            wire.target({key: row[key] for key in ('connection_id', 'generation')})
            spec = wire.model_spec(row['model'])
            if schema == 1 and spec['sdk'] != 'streamdock':
                raise ValueError
            if schema == 3 and (type(row['capture_available']) is not bool
                                or (row['capture_available'] and not row['qualified']
                                    and row['model'] != 'akp03e_v2')):
                raise ValueError
            if (row['connection_id'] in ids or type(row['qualified']) is not bool
                    or not _text(row['product'], 128)
                    or any(not isinstance(row[key], str) or re.fullmatch(r'[0-9a-fA-F]{4}', row[key]) is None
                           for key in ('vid', 'pid', 'usb_revision'))
                    or wire.model_for_usb(int(row['vid'], 16), int(row['pid'], 16)) != row['model']):
                raise ValueError
            ids.add(row['connection_id'])
            devices.append(dict(row))
        return {**value, 'devices': devices}
    except (ValueError, KeyError, TypeError, RecursionError):
        raise SurfaceError('Invalid control-surface inventory; no target enabled.') from None


def verify_target(snapshot, target, model):
    """Require fresh exact identity and explicit capture availability, not a test claim."""
    snapshot, target = validate_snapshot(snapshot), wire.target(target)
    wire.model_spec(model)
    row = next((row for row in snapshot['devices']
                if all(row[key] == value for key, value in target.items())), None)
    if (snapshot['available'] is not True or snapshot['busy'] or row is None
            or not (row['qualified'] is True or row.get('capture_available') is True)
            or row['model'] != model):
        raise SurfaceError('Exact target/model unavailable or not enabled; inspect and select again.')
    return row


class _Operation:
    """Own the socket before connect; watchdog shutdown interrupts buffered reads."""
    def __init__(self, timeout):
        self.lock = threading.Lock()
        self.cancelled = threading.Event()
        self.sock = self.timer = None
        self.deadline = None
        self.arm(timeout)

    def arm(self, timeout):
        with self.lock:
            if self.timer is not None:
                self.timer.cancel()
            self.deadline = None if timeout is None else time.monotonic() + timeout
            if self.cancelled.is_set():
                raise SurfaceError('Surface operation cancelled or deadline exceeded.')
            if timeout is not None:
                deadline = self.deadline
                self.timer = threading.Timer(timeout, self._expire, (deadline,))
                self.timer.daemon = True
                try:
                    self.timer.start()
                except RuntimeError:
                    self._cancel_locked()
                    raise SurfaceError('Could not start transport deadline guard; operation refused.') from None

    def _expire(self, deadline):
        with self.lock:
            if self.deadline != deadline:
                return
            self._cancel_locked()

    def check(self):
        with self.lock:
            if self.deadline is not None and time.monotonic() >= self.deadline:
                self._cancel_locked()
            if self.cancelled.is_set():
                raise SurfaceError('Surface operation cancelled or deadline exceeded; outcome may be unknown.')

    def prepare_read(self):
        """Give native I/O the remaining budget, independent of watchdog wakeup."""
        with self.lock:
            remaining = None if self.deadline is None else self.deadline - time.monotonic()
            if self.cancelled.is_set() or remaining is None or remaining <= 0 or self.sock is None:
                self._cancel_locked()
                raise SurfaceError('Surface read cancelled or deadline exceeded.')
            try:
                # Use the adopted socket (including TLS), not connection.sock:
                # HTTPConnection relinquishes close-delimited response sockets.
                # Cross-thread shutdown need not wake a Windows readiness wait.
                self.sock.settimeout(remaining)
            except (OSError, ValueError):
                self._cancel_locked()
                raise SurfaceError('Could not bound surface read; operation refused.') from None

    def adopt(self, sock):
        with self.lock:
            if self.cancelled.is_set():
                sock.close()
                raise SurfaceError('Surface operation cancelled or deadline exceeded.')
            self.sock = sock

    def _cancel_locked(self):
        self.cancelled.set()
        if self.timer is not None:
            self.timer.cancel()
        if self.sock is not None:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self.sock.close()
            except OSError:
                pass

    def cancel(self):
        with self.lock:
            self._cancel_locked()


def _resolve(host, port, operation):
    capacity = _RESOLVERS
    if not capacity.acquire(blocking=False):
        raise SurfaceError('Resolver capacity unavailable; no request sent. No automatic retry.')
    done, result = threading.Event(), []

    def resolve():
        try:
            result.append(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
        except Exception:
            # Resolver/IDNA failures must not print private host data in a daemon traceback.
            result.append(None)
        finally:
            capacity.release()
            done.set()
    try:
        threading.Thread(target=resolve, name='surface-resolver', daemon=True).start()
    except RuntimeError:
        capacity.release()
        raise SurfaceError('Could not start bounded resolver; no request sent.') from None
    while not done.wait(.02):
        operation.check()
    operation.check()  # A late DNS result must never cause a connect/request.
    if not result or not result[0]:
        raise SurfaceError('Hub resolution failed; no request sent.')
    return result[0]


class _Connection(http.client.HTTPConnection):
    def __init__(self, host, port, operation, timeout, secure):
        super().__init__(host, port, timeout=timeout)
        self.operation, self.secure = operation, secure

    def connect(self):
        addresses = _resolve(self.host, self.port, self.operation)
        # One address/one attempt: no uncertain reconnect or background request.
        family, kind, proto, _, address = addresses[0]
        self.operation.check()
        sock = socket.socket(family, kind, proto)
        self.operation.adopt(sock)
        sock.settimeout(max(.001, self.operation.deadline - time.monotonic()))
        self.operation.check()
        sock.connect(address)
        self.operation.check()
        if self.secure:
            context = ssl.create_default_context()
            sock = context.wrap_socket(sock, server_hostname=self.host, do_handshake_on_connect=False)
            self.operation.adopt(sock)
            sock.settimeout(max(.001, self.operation.deadline - time.monotonic()))
            sock.do_handshake()
            self.operation.check()
        self.sock = sock

    def send(self, data):
        self.operation.check()
        if self.sock is None:
            self.connect()
        self.operation.check()
        # Cancellation shuts this exact socket down; it cannot be replaced or
        # reconnected by HTTPConnection after this check, including a late DNS.
        self.sock.sendall(data)


class _Response:
    def __init__(self, response, connection, operation, transport):
        self._response, self._connection = response, connection
        self._operation, self._transport = operation, transport
        self.headers, self.status = response.headers, response.status
        self._stream = False

    def stream_mode(self):
        self._operation.arm(None)
        self._stream = True

    def _read(self, method, amount):
        if self._stream:
            self._operation.arm(STREAM_READ_DEADLINE)
        try:
            self._operation.check()
            # A fully consumed Content-Length response closes its file/socket;
            # its next read is an inert EOF, not native I/O to reconfigure.
            if not self._response.isclosed():
                self._operation.prepare_read()
            result = method(amount)
            self._operation.check()
            return result
        except BaseException:
            # A native timeout may beat the watchdog. Never disarm that failure
            # or reuse a partially consumed/timed-out buffered HTTP reader.
            self._operation.cancel()
            raise
        finally:
            if self._stream and not self._operation.cancelled.is_set():
                self._operation.arm(None)

    def read1(self, amount=wire.MAX_LINE):
        return self._read(self._response.read1, min(amount, MAX_RESPONSE + 1))

    def read(self, amount=MAX_RESPONSE + 1):
        return self._read(self._response.read, min(amount, MAX_RESPONSE + 1))

    def close(self):
        self._operation.cancel()
        try:
            self._response.close()
            self._connection.close()
        finally:
            self._transport.finished(self._operation)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class _Transport:
    """Direct HTTP(S), no proxies/redirect handlers; one owned operation per client.

    All header/body reads are socket-cancellable. Only native DNS runs in a
    bounded helper; it never receives credentials or owns request transmission.
    """
    def __init__(self):
        self.lock = threading.Lock()
        self.active = None
        self.cancelled = False

    def cancel(self):
        with self.lock:
            self.cancelled = True
            active = self.active
        if active is not None:
            active.cancel()

    def finished(self, operation):
        with self.lock:
            if self.active is operation:
                self.active = None

    def open(self, req, timeout=3):
        url = urlsplit(req.full_url)
        with self.lock:
            # Stop is terminal for activation/inspection, but lease cleanup is
            # still permitted, as a separate bounded operation with no retries.
            if self.active is not None or (self.cancelled and url.path != INSPECT_PATH + '/release'):
                raise SurfaceError('Surface client stopped or already has an active operation.')
            operation = self.active = _Operation(timeout)
        connection = response = None
        try:
            connection = _Connection(url.hostname, url.port or (443 if url.scheme == 'https' else 80),
                                     operation, timeout, url.scheme == 'https')
            connection.request(req.get_method(), url.path, body=req.data,
                               headers=dict(req.header_items()))
            response = connection.getresponse()
            operation.check()
            if response.headers.get_all('Transfer-Encoding'):
                raise SurfaceError('Unexpected transfer encoding; surface response refused.')
            if len(response.headers.get_all('Content-Length', [])) > 1:
                raise SurfaceError('Ambiguous response length; surface response refused.')
            return _Response(response, connection, operation, self)
        except Exception:
            operation.cancel()
            if response is not None:
                response.close()
            if connection is not None:
                connection.close()
            self.finished(operation)
            raise


def _http_error(code):
    if 300 <= code < 400:
        return SurfaceError('Hub redirect refused; credentials were not forwarded.')
    message = {401: 'Hub authorization failed; check USB_LOOM_TOKEN.',
               403: 'Hub authorization failed; check USB_LOOM_TOKEN.',
               404: 'This hub needs a control-surface update.',
               409: 'Surface busy or lease uncertain; stop and inspect before any new session.',
               503: 'Control surfaces unavailable or not enabled on this hub.'}
    return SurfaceError(message.get(code, 'Hub request rejected; no automatic retry.'))


class SurfaceClient:
    """Inert constructor; no proxies, redirects, credential URLs or retry logic."""
    def __init__(self, hub, token, *, session=None):
        self.origin = hub_origin(hub)
        if (not isinstance(token, str) or not 1 <= len(token) <= 4096
                or any(ord(c) < 33 or ord(c) > 126 for c in token)):
            raise SurfaceError('Set USB_LOOM_TOKEN to use the hub.')
        self._token = token
        self.session = secrets.token_hex(32) if session is None else wire.secret(session)
        self._opener = _Transport()

    def fork(self):
        """Receiver owns its opener but retains the editor's owner/session."""
        return SurfaceClient(self.origin, self._token, session=self.session)

    def cancel(self):
        """Nonblocking socket cancellation; only explicit lease release remains allowed."""
        self._opener.cancel()

    def _request(self, path, body=None, *, lease=None):
        headers = {'X-Usb-Loom-Token': self._token, wire.SESSION_HEADER: self.session,
                   'Accept': wire.CONTENT_TYPE if lease is not None else 'application/json',
                   'Content-Type': 'application/json'}
        if lease is not None:
            headers[wire.LEASE_HEADER] = wire.secret(lease)
        return request.Request(self.origin + path, method='GET' if body is None else 'POST',
                               data=None if body is None else json.dumps(body).encode('ascii'), headers=headers)

    def _open(self, req, timeout=3):
        try:
            response = self._opener.open(req, timeout=timeout)
            if response.status != 200:
                code = response.status
                response.close()
                raise _http_error(code)
            return response
        except error.HTTPError as exc:
            code = exc.code
            exc.close()
            raise _http_error(code) from None
        except SurfaceError:
            raise
        except (OSError, http.client.HTTPException, ValueError):
            raise SurfaceError('Hub request failed; claim/release outcome may be unknown. No automatic retry.') from None

    def _json(self, path, body=None):
        try:
            with self._open(self._request(path, body), JSON_DEADLINE) as response:
                if response.headers.get('Content-Type', '').split(';')[0].strip() != 'application/json':
                    raise ValueError
                if (response.headers.get('Content-Encoding', 'identity') != 'identity'
                        or response.headers.get('Transfer-Encoding') is not None):
                    raise ValueError
                length = response.headers.get('Content-Length')
                if length is not None:
                    if not re.fullmatch(r'[0-9]{1,8}', length) or int(length) > MAX_RESPONSE:
                        raise ValueError
                    length = int(length)
                raw, deadline = bytearray(), time.monotonic() + 6
                while True:
                    chunk = response.read1(min(4096, MAX_RESPONSE + 1 - len(raw)))
                    raw.extend(chunk)
                    if len(raw) > MAX_RESPONSE or time.monotonic() > deadline:
                        raise ValueError
                    if not chunk:
                        break
                if length is not None and len(raw) != length:
                    raise ValueError
                return json.loads(raw, object_pairs_hook=wire.unique_object)
        except SurfaceError:
            raise
        except (OSError, http.client.HTTPException, ValueError, TypeError, RecursionError):
            raise SurfaceError('Invalid/incomplete hub response; claim/release outcome may be unknown. Do not retry.') from None

    def snapshot(self):
        return validate_snapshot(self._json(INSPECT_PATH))

    def claim(self, target, model, *, images=None):
        wire.model_spec(model)
        body = {'target': wire.target(target), 'model': model}
        if images:
            body['images'] = wire.validate_images(images)
        result = self._json(INSPECT_PATH + '/claim', body)
        try:
            if (not isinstance(result, dict) or set(result) != {'lease', 'expires_in', 'model'}
                    or result['model'] != model or type(result['expires_in']) is not int
                    or result['expires_in'] != 10):
                raise ValueError
            return wire.secret(result['lease'])
        except (ValueError, KeyError, TypeError):
            raise SurfaceError('Invalid lease response; claim outcome unknown. Do not reclaim automatically.') from None

    def release(self, lease):
        result = self._json(INSPECT_PATH + '/release', {'lease': wire.secret(lease)})
        if (not isinstance(result, dict) or set(result) != {'released'}
                or type(result['released']) is not bool):
            raise SurfaceError('Invalid release response; hub release is unconfirmed.')
        return result

    def output(self, lease, command):
        """Use a separate client/fork with the SAME session while stream is active.

        Applied means child native calls completed, not physical display verification.
        Failure is uncertain and must never be retried automatically.
        """
        body = {'lease': wire.secret(lease), 'command': wire.validate_output(command)}
        try:
            result = self._json(INSPECT_PATH + '/output', body)
            if not isinstance(result, dict) or set(result) != {'applied'} or result['applied'] is not True:
                raise SurfaceError('Surface output unconfirmed; stop and inspect. Do not retry.')
            return result
        except Exception:
            # Do not let this output client send later commands after uncertainty.
            # Explicit release remains allowed; the separately owned stream must
            # also be stopped by its owner if the HTTP response was lost.
            self.cancel()
            raise

    def stream(self, lease):
        response = self._open(self._request(INSPECT_PATH + '/stream', lease=lease), STREAM_OPEN_DEADLINE)
        if (response.headers.get('Content-Type') != wire.CONTENT_TYPE
                or response.headers.get('Content-Encoding', 'identity') != 'identity'
                or response.headers.get('Transfer-Encoding') is not None):
            response.close()
            raise SurfaceError('Invalid control-surface stream type.')
        if isinstance(response, _Response):
            try:
                response.stream_mode()
            except Exception:
                response.close()
                raise
        return response
