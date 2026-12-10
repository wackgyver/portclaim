#!/usr/bin/env python3
"""Install optional Omarchy dial commands; no profiles, actions, devices or services."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import shlex

ROOT = Path(__file__).resolve().parents[1]


def install(home=None, *, source=ROOT, dry_run=False):
    home = Path.home() if home is None else Path(home)
    if not home.is_absolute():
        raise ValueError('Select an absolute home directory')
    source = Path(source) / 'integrations/omarchy/opendeck_dial_control.py'
    if source.is_symlink() or not source.is_file():
        raise ValueError('Select a complete reviewed source tree with the Omarchy helper')
    library = home / '.local/lib/opendeck/dial-controls'
    control = library / 'control.py'
    launcher = home / '.local/bin/opendeck-dial-control'
    if any(p.exists() or p.is_symlink() for p in (library, launcher)):
        raise ValueError('Dial helper destination exists; inspect/back it up before explicit replacement')
    script = ('#!/bin/sh\n'
              '# OpenDeck Run Command helper; do not inherit bundled loader/Python paths.\n'
              'unset LD_LIBRARY_PATH LD_PRELOAD PYTHONHOME PYTHONPATH\n'
              'exec /usr/bin/python3 -I -B ' + shlex.quote(str(control)) + ' "$@"\n').encode()
    files = ((control, source.read_bytes(), 0o600), (launcher, script, 0o700))
    if dry_run:
        return tuple(path for path, _, _ in files)
    # Exclusive creation only. No settings/profile directories are accessed.
    library.mkdir(parents=True, mode=0o700)
    owned = []
    try:
        launcher.parent.mkdir(parents=True, exist_ok=True)
        for path, data, mode in files:
            with path.open('xb') as handle:
                owned.append((path, os.fstat(handle.fileno()).st_ino))
                os.fchmod(handle.fileno(), mode)
                handle.write(data)
    except BaseException:
        # Never delete a conflicting preexisting or concurrently replaced file.
        for path, inode in reversed(owned):
            if path.exists() and not path.is_symlink() and path.stat().st_ino == inode:
                path.unlink()
        try:
            library.rmdir()
        except OSError:
            pass
        raise
    return tuple(path for path, _, _ in files)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home', type=Path, default=Path.home())
    parser.add_argument('--source', type=Path, default=ROOT)
    parser.add_argument('--dry-run', action='store_true', help='validate and list paths without writing')
    args = parser.parse_args()
    for path in install(args.home, source=args.source, dry_run=args.dry_run):
        print(path)


if __name__ == '__main__':
    main()
