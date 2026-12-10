#!/usr/bin/env python3
"""Install the inert local OpenDeck provider. Does not install dependencies or open a device."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import shlex
import sys

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = 'org.portclaim.device.sdPlugin'


def install(source, python, destination):
    source, python, destination = Path(source).resolve(), Path(python).absolute(), Path(destination)
    # Do not resolve a venv interpreter symlink: that would discard its environment.
    if not python.is_file() or not os.access(python, os.X_OK):
        raise ValueError('Select an existing executable Python runtime')
    if not all((source / p).is_file() for p in ('client/linux/opendeck_provider.py', 'proto/control_surface.py')):
        raise ValueError('Select a complete PortClaim source root')
    assets = ROOT / 'integrations/opendeck'
    launcher = ('#!/bin/sh\nunset LD_LIBRARY_PATH LD_PRELOAD PYTHONHOME\nexport PYTHONDONTWRITEBYTECODE=1\n'
                + 'export PYTHONPATH=' + shlex.quote(str(source)) + '\n'
                + 'exec ' + shlex.quote(str(python)) + ' -B -m client.linux.opendeck_provider "$@"\n')
    files = {'manifest.json': (assets / 'manifest.json').read_bytes(),
             'icon.svg': (assets / 'icon.svg').read_bytes(), 'run': launcher.encode()}
    if destination.exists() or destination.is_symlink():
        raise ValueError('Provider destination already exists; inspect/back it up before explicit replacement')
    destination.mkdir(parents=True, mode=0o700)
    try:
        for name, data in files.items():
            path = destination / name
            with path.open('xb') as handle:
                handle.write(data)
            path.chmod(0o700 if name == 'run' else 0o600)
    except BaseException:
        # Only remove files created in this invocation, never an existing plugin.
        for name in files:
            (destination / name).unlink(missing_ok=True)
        destination.rmdir()
        raise
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=ROOT)
    parser.add_argument('--python', type=Path, required=True)
    parser.add_argument('--destination', type=Path, default=Path(os.environ.get('XDG_CONFIG_HOME', Path.home() / '.config')) / 'opendeck/plugins' / PLUGIN)
    args = parser.parse_args()
    print(install(args.source, args.python, args.destination))


if __name__ == '__main__':
    main()
