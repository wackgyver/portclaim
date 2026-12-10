"""Fresh local WoW selection checks before any hub claim or keyboard sink."""
import base64
from pathlib import Path
import sys

from client.common import wow
from client.common.control_surface import SurfaceError
from proto import control_surface as wire


def prepare(profile, observe_only):
    p = wire.validate_profile(profile)
    w = p['wow']
    try:
        catalog = wow.scan_macros(w['install_root'], w['character'])
        records = wow.resolve_macros(catalog, w['macros'])
        if not observe_only:
            if sys.platform != 'linux':
                raise ValueError('WoW mapped actions currently support Linux/XWayland only')
            wow.verify_addon(w['install_root'], records, character=w['character'], general=w['general'])
            from client.linux.wow_input import require_function_keys
            require_function_keys()
        images = {}
        ids = [r['icon'] for r in records if r is not None and r['icon'] > 0]
        if ids:
            from client.common.wow_icons import extract_icons
            result = extract_icons(w['install_root'], ids)
            for n, record in enumerate(records, 1):
                info = result['icons'].get(str(record['icon'])) if record else None
                if info:
                    with Path(info['jpeg']).open('rb') as f:
                        raw = f.read(4097)
                    images[str(n)] = base64.b64encode(raw).decode('ascii')
        return records, wire.validate_images(images)
    except ValueError as exc:
        raise SurfaceError(str(exc)) from None


def sink_factory(records):
    enabled = tuple(n for n, record in enumerate(records, 1) if record is not None)
    def create():
        from client.linux.wow_input import Sink
        return Sink(enabled)
    return create
