"""Credential-owning, redirect-free HTTP client for the media action receiver."""
from __future__ import annotations
import json
import math
from urllib.request import Request
from client.common.control_surface import _Transport, hub_origin
from proto.control_surface import unique_object


class MediaClient:
    def __init__(self, hub, token):
        self.origin = hub_origin(hub)
        if not isinstance(token, str) or not 1 <= len(token) <= 4096 or any(ord(c) < 33 or ord(c) > 126 for c in token):
            raise ValueError('Media control credential unavailable')
        self.token = token

    def request(self, path, body=None):
        transport = _Transport()
        req = Request(self.origin + path, method='GET' if body is None else 'POST',
                      data=None if body is None else json.dumps(body).encode(),
                      headers={'X-Usb-Loom-Token': self.token, 'Content-Type': 'application/json'})
        try:
            with transport.open(req, timeout=1.5 if body is not None else .8) as response:
                if response.status != 200:
                    raise OSError('Media control rejected; inspect hub compatibility/ownership')
                if response.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                    raise ValueError('Invalid media response type')
                raw = bytearray()
                while True:
                    part = response.read1(min(4096, 32769 - len(raw)))
                    raw.extend(part)
                    if len(raw) > 32768:
                        raise ValueError('Oversized media response')
                    if not part:
                        break
                value = json.loads(raw, object_pairs_hook=unique_object)
                if not isinstance(value, dict):
                    raise ValueError('Invalid media response')
                return value
        finally:
            transport.cancel()

    def microphone(self):
        return microphone_snapshot(self.request('/v1/microphone'))

    def set_microphone(self, op, revision, client_id, dest):
        return microphone_snapshot(self.request('/v1/microphone',
            {'op': op, 'revision': revision, 'client_id': client_id, 'dest': dest}))

    def camera_route(self):
        routes = self.request('/v1/routes').get('routes')
        if not isinstance(routes, dict):
            raise ValueError('Invalid route snapshot')
        route = routes.get('webcam')
        if route is not None and not isinstance(route, dict):
            raise ValueError('Invalid camera route')
        return route


def microphone_snapshot(value):
    if (not isinstance(value, dict) or set(value) != {'schema', 'revision', 'route', 'capture'} or
            type(value.get('schema')) is not int or value['schema'] != 1 or
            type(value.get('revision')) is not int or value['revision'] < 0):
        raise ValueError('Microphone hub update required')
    capture, route = value.get('capture'), value.get('route')
    if not isinstance(capture, dict) or capture.get('state') not in {'off', 'starting', 'live', 'stopping', 'error'}:
        raise ValueError('Invalid capture state')
    age = capture.get('last_frame_age')
    if age is not None and (type(age) not in (int, float) or not math.isfinite(age) or age < 0):
        raise ValueError('Invalid capture freshness')
    if route is not None and (not isinstance(route, dict) or not isinstance(route.get('client_id'), str)
                             or not isinstance(route.get('dest_host'), str) or type(route.get('dest_port')) is not int):
        raise ValueError('Invalid microphone owner')
    return value
