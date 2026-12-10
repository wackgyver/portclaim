"""Local-only CASC icon extraction in a bounded subprocess, never in the GUI/hub.

Uses a separately provisioned, hash-pinned CascLib. No CDN flags, game writes,
asset bulk export or arbitrary library paths. Imported module remains inert.
"""
from pathlib import Path
import hashlib
import json
import os
import subprocess
import sys

REVISION = 'bb758eab13ca4decf8327551ba4021c67008b9c4'
RUNTIME = Path.home() / '.local/lib/portclaim/wow-runtime'
CACHE = Path.home() / '.cache/portclaim/wow-icons'
MAX_ICON = 4 * 1024 * 1024


def extract_icons(root, ids):
    if not isinstance(ids, (list, tuple)) or not ids or len(ids) > 1024 or any(type(i) is not int or not 0 < i < 2**32 for i in ids):
        raise ValueError('Select valid icon file IDs')
    ids = sorted(set(ids))
    if len(ids) > 64:
        raise ValueError('Select at most 64 distinct icon file IDs')
    try:
        root = Path(root).expanduser().resolve(strict=True)
        result = subprocess.run(['/usr/bin/python3', '-I', '-B', str(Path(__file__).resolve()),
                                 str(root), json.dumps(ids)], capture_output=True, timeout=45,
                                env={'PATH': '/usr/bin:/bin', 'HOME': str(Path.home()), 'LANG': 'C.UTF-8'})
    except subprocess.TimeoutExpired:
        raise ValueError('Local icon extraction timed out; no automatic retry') from None
    except OSError:
        raise ValueError('Local game/icon runtime path unavailable') from None
    if result.returncode:
        raise ValueError('Local icon extraction unavailable; check the pinned CASC/Pillow runtime')
    try:
        data = json.loads(result.stdout)
        if not isinstance(data, dict) or set(data) != {'icons', 'missing'}:
            raise ValueError
        return data
    except (ValueError, TypeError):
        raise ValueError('Invalid icon worker result') from None


def _extract(root, ids):
    import ctypes as c
    import io
    import resource
    from PIL import Image
    resource.setrlimit(resource.RLIMIT_AS, (3 * 1024**3, 3 * 1024**3))
    resource.setrlimit(resource.RLIMIT_CPU, (35, 35))
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_ICON, MAX_ICON))
    Image.MAX_IMAGE_PIXELS = 1024 * 1024
    root = Path(root).resolve(strict=True)
    if ':' in str(root) or not (root / 'Data').is_dir():
        raise ValueError('A local WoW installation is required')
    manifest = json.loads((RUNTIME / 'runtime.json').read_text())
    library = RUNTIME / 'libcasc.so'
    if (manifest.get('revision') != REVISION or library.is_symlink()
            or hashlib.sha256(library.read_bytes()).hexdigest() != manifest.get('sha256')):
        raise ValueError('CASC runtime integrity mismatch')
    build = (root / '.build.info').read_bytes()
    if len(build) > 65536:
        raise ValueError('Invalid build metadata')
    cache = CACHE / hashlib.sha256(str(root).encode() + build).hexdigest()
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    lib = c.CDLL(str(library))
    handle = c.c_void_p
    signatures = {
        'CascOpenStorage': ([c.c_char_p, c.c_uint32, c.POINTER(handle)], c.c_bool),
        'CascOpenFile': ([handle, c.c_void_p, c.c_uint32, c.c_uint32, c.POINTER(handle)], c.c_bool),
        'CascGetFileSize64': ([handle, c.POINTER(c.c_uint64)], c.c_bool),
        'CascReadFile': ([handle, c.c_void_p, c.c_uint32, c.POINTER(c.c_uint32)], c.c_bool),
        'CascCloseFile': ([handle], c.c_bool), 'CascCloseStorage': ([handle], c.c_bool),
    }
    for name, (args, ret) in signatures.items():
        fn = getattr(lib, name); fn.argtypes = args; fn.restype = ret
    storage = handle()
    # CascOpenStorage delegates to CascOpenStorageEx(..., online=false), flags=0.
    if not lib.CascOpenStorage(os.fsencode(root), 2, c.byref(storage)):
        raise ValueError('Local CASC storage could not be opened')
    result = {'icons': {}, 'missing': []}
    try:
        for ident in ids:
            file = handle()
            if not lib.CascOpenFile(storage, c.c_void_p(ident), 2, 3, c.byref(file)):
                result['missing'].append(ident); continue
            try:
                size = c.c_uint64()
                if not lib.CascGetFileSize64(file, c.byref(size)) or not 0 < size.value <= MAX_ICON:
                    raise ValueError('Icon size outside bound')
                buf = c.create_string_buffer(size.value); read = c.c_uint32()
                if not lib.CascReadFile(file, buf, size.value, c.byref(read)) or read.value != size.value:
                    raise ValueError('Incomplete local asset')
                with Image.open(io.BytesIO(buf.raw)) as image:
                    if max(image.size) > 1024 or min(image.size) < 1:
                        raise ValueError('Icon dimensions outside bound')
                    image.load()
                    thumb = image.convert('RGB').resize((64, 64), Image.Resampling.LANCZOS)
                png, jpeg = cache / f'{ident}.png', cache / f'{ident}.jpg'
                out = io.BytesIO(); thumb.save(out, format='PNG')
                png.write_bytes(out.getvalue())
                # SDK accepts prepared JPEG bytes. Protocol3 reference uses64x64,
                # clockwise90 (Pillow counter-clockwise270); GUI stays upright.
                out = io.BytesIO(); thumb.transpose(Image.Transpose.ROTATE_270).save(out, format='JPEG', quality=85)
                jpeg.write_bytes(out.getvalue())
                result['icons'][str(ident)] = {'png': str(png), 'jpeg': str(jpeg)}
            except (ValueError, OSError):
                result['missing'].append(ident)
            finally:
                lib.CascCloseFile(file)
    finally:
        lib.CascCloseStorage(storage)
    return result


if __name__ == '__main__':
    try:
        ids = json.loads(sys.argv[2])
        if type(ids) is not list or not 1 <= len(ids) <= 64 or any(type(i) is not int or not 0 < i < 2**32 for i in ids):
            raise ValueError
        print(json.dumps(_extract(sys.argv[1], ids)))
    except Exception:
        print('Local icon worker failed', file=sys.stderr)
        raise SystemExit(1)
