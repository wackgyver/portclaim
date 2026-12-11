#!/usr/bin/env python3
"""Install inert, source-linked PortClaim Controls assets; never launch anything.

Select an existing Python runtime with PortClaim's dependencies. No dependency,
service, receiver, provider, or OpenDeck profile changes are performed here.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import shlex

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = 'org.portclaim.controls.sdPlugin'
STATES = ('unavailable', 'off', 'live', 'starting', 'stopping', 'error', 'in_use')
ASSETS = ('manifest.json', 'icon.svg', 'property-inspector.html') + tuple(
    f'icons/{device}-{state}.svg' for device in ('microphone', 'camera') for state in STATES)


def install(source, python, destination):
    source = Path(source).resolve()
    # Preserve a venv interpreter symlink: resolving it loses the environment.
    python = Path(python).absolute()
    destination = Path(destination).absolute()
    if not python.is_file() or not os.access(python, os.X_OK):
        raise ValueError('Select an existing executable Python runtime')
    if not all((source / name).is_file() for name in
               ('client/linux/opendeck_actions.py', 'client/linux/media_ipc.py')):
        raise ValueError('Select a complete PortClaim source root')
    if destination.exists() or destination.is_symlink():
        raise ValueError('Controls destination already exists; inspect/back it up before explicit replacement')
    if any(parent.is_symlink() for parent in destination.parents):
        raise ValueError('Controls destination must not traverse symlink directories')
    assets = source / 'integrations/opendeck-actions'
    files = {}
    for name in ASSETS:
        path = assets / name
        if path.is_symlink() or not path.is_file() or assets not in path.resolve().parents:
            raise ValueError('Select complete, regular Controls assets')
        files[name] = path.read_bytes()
    launcher = ('#!/bin/sh\n'
                'unset USB_LOOM_TOKEN LD_LIBRARY_PATH LD_PRELOAD LD_AUDIT LD_DEBUG LD_DEBUG_OUTPUT PYTHONHOME\n'
                'export PYTHONDONTWRITEBYTECODE=1\n'
                + 'export PYTHONPATH=' + shlex.quote(str(source)) + '\n'
                + 'exec ' + shlex.quote(str(python)) + ' -B -m client.linux.opendeck_actions "$@"\n')
    files['run'] = launcher.encode()
    destination.mkdir(parents=True, mode=0o700)
    created = []
    directories = []
    try:
        (destination / 'icons').mkdir(mode=0o700)
        directories.append(destination / 'icons')
        for name, data in files.items():
            path = destination / name
            with path.open('xb') as handle:
                created.append(path)
                handle.write(data)
            path.chmod(0o700 if name == 'run' else 0o600)
    except BaseException:
        # Remove only our new files, never replace or traverse an old plugin.
        for path in reversed(created):
            path.unlink(missing_ok=True)
        for path in reversed(directories):
            path.rmdir()
        destination.rmdir()
        raise
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=ROOT)
    parser.add_argument('--python', type=Path, required=True)
    parser.add_argument('--destination', type=Path,
                        default=Path(os.environ.get('XDG_CONFIG_HOME', Path.home() / '.config'))
                        / 'opendeck/plugins' / PLUGIN)
    args = parser.parse_args()
    print(install(args.source, args.python, args.destination))


if __name__ == '__main__':
    main()
