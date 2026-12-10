"""Fixed OpenDeck dial helpers; no HID access, profiles, reconnect or input injection.
Volume/mute and idle use native Omarchy commands. Dimming owns only its screen
shader and is constrained to the single SUNSHINE output. 25% floor; reset removes
only our shader. No persistent Hyprland configuration is edited.
"""
from __future__ import annotations
import argparse
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time

STATE = Path.home() / '.local/state/opendeck-dial-control'
ALLOWED_ENV = {'HOME','USER','LOGNAME','PATH','LANG','LANGUAGE','TZ','DISPLAY',
               'WAYLAND_DISPLAY','XAUTHORITY','XDG_RUNTIME_DIR','XDG_CONFIG_HOME',
               'XDG_DATA_HOME','XDG_DATA_DIRS','XDG_CURRENT_DESKTOP','XDG_SESSION_TYPE',
               'DBUS_SESSION_BUS_ADDRESS','PULSE_SERVER','HYPRLAND_INSTANCE_SIGNATURE'}
EMPTY = ('', '[[EMPTY]]')


def shader(level):
    if type(level) is not int or not 25 <= level <= 100:
        raise ValueError('Dimming must remain between 25% and 100%.')
    return ('precision mediump float;\nvarying vec2 v_texcoord;\nuniform sampler2D tex;\n'
            'void main() {\n    vec4 pixel = texture2D(tex, v_texcoord);\n'
            f'    gl_FragColor = vec4(pixel.rgb * {level / 100:.2f}, pixel.a);\n}}\n')


def checked_ticks(value):
    if not re.fullmatch(r'-?[0-9]{1,2}', value):
        raise ValueError('Expected a bounded signed integer tick count.')
    ticks = int(value)
    if not -16 <= ticks <= 16:
        raise ValueError('Too many ticks in one action.')
    return ticks


def private_directory(root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = root.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ValueError('Dimming state directory must be private, owned and not a symlink.')


@contextlib.contextmanager
def locked(root, timeout=1):
    private_directory(root)
    fd = os.open(root / 'control.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1 or st.st_mode & 0o077:
            raise ValueError('Unexpected dial-control lock file.')
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ValueError('Dial control is busy; no change made.')
                time.sleep(.01)
        yield
    finally:
        os.close(fd)


class Controls:
    def __init__(self, root=STATE, runner=None):
        self.root = Path(root)
        self.env = {k:v for k,v in os.environ.items() if k in ALLOWED_ENV or k.startswith('LC_')}
        self.runner = runner or self._run
        self.base = None

    def _run(self, argv):
        return subprocess.run(argv, env=self.env, check=True, timeout=3,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True).stdout

    def desktop(self):
        if self.base is not None:
            return
        manager = dict(v.split('=',1) for v in self.runner(
            ['/usr/bin/systemctl','--user','show-environment']).splitlines() if '=' in v)
        for k,v in manager.items():
            if k in ALLOWED_ENV or k.startswith('LC_'):
                self.env[k] = v
        signature = self.env.get('HYPRLAND_INSTANCE_SIGNATURE')
        if not signature or not re.fullmatch(r'[A-Za-z0-9_.-]{1,200}', signature):
            raise ValueError('No current compositor identity; no change made.')
        self.base = ['/usr/bin/hyprctl','-i',signature]

    def current_shader(self):
        self.desktop()
        return json.loads(self.runner(self.base + ['-j','getoption','decoration:screen_shader']))['str']

    def current_level(self, path):
        if path in EMPTY:
            return 100
        p = Path(path)
        match = re.fullmatch(r'dim-([0-9]{2,3})\.frag', p.name)
        if p.parent != self.root or not match or p.is_symlink() or not p.is_file():
            raise ValueError('Another screen shader is active; it will not be replaced.')
        level = int(match[1])
        if p.read_text() != shader(level):
            raise ValueError('Our shader file changed; no overwrite or guess.')
        return level

    def set_shader(self, path):
        self.runner(self.base + ['eval','hl.config({decoration={screen_shader=' + json.dumps(path) + '}})'])
        if self.current_shader() not in (EMPTY if not path else (path,)):
            raise ValueError('Shader change not confirmed; no command retry.')

    def dim(self, ticks):
        self.desktop()
        monitors = json.loads(self.runner(self.base + ['-j','monitors']))
        if len(monitors) != 1 or monitors[0]['name'] != 'SUNSHINE' or monitors[0].get('colorManagementPreset') != 'srgb':
            raise ValueError('Dimming is validated only for the single SDR SUNSHINE output.')
        before = self.current_shader()
        level = max(25, min(100, self.current_level(before) + ticks * 5))
        if level == 100:
            path = ''
        else:
            p = self.root / f'dim-{level}.frag'
            data = shader(level)
            try:
                with open(p, 'x') as f:
                    os.fchmod(f.fileno(), 0o600)
                    f.write(data)
            except FileExistsError:
                if p.is_symlink() or not p.is_file() or p.read_text() != data:
                    raise ValueError('Unexpected existing shader file; left untouched.')
            path = str(p)
        if before not in (EMPTY if not path else (path,)):
            try:
                self.set_shader(path)
            except Exception:
                # A positively owned new shader may be rolled back, never a foreign one.
                if path and self.current_shader() == path:
                    self.set_shader('' if before in EMPTY else before)
                raise
        self.runner(['/usr/bin/omarchy','osd','-i','brightness','-p',str(level)])
        return level

    def reset(self):
        current = self.current_shader()
        self.current_level(current)  # Refuse a foreign shader, even during reset.
        if current not in EMPTY:
            self.set_shader('')

    def action(self, name, ticks=0):
        if type(ticks) is not int or not -16 <= ticks <= 16:
            raise ValueError('Invalid tick count.')
        self.desktop()
        with locked(self.root):
            if name == 'dim':
                return self.dim(ticks)
            if name == 'reset':
                return self.reset()
            if name == 'volume' and ticks:
                return self.runner(['/usr/bin/omarchy','audio','output','volume',f'{ticks*2:+d}'])
            if name == 'mute':
                return self.runner(['/usr/bin/omarchy','audio','output','volume','mute-toggle'])
            if name == 'idle-toggle':
                return self.runner(['/usr/bin/omarchy','toggle','idle'])
            if name != 'volume':
                raise ValueError('Unknown dial action.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('volume','mute','dim','idle-toggle','reset'))
    parser.add_argument('ticks', nargs='?')
    args = parser.parse_args()
    if (args.action in ('volume','dim')) != (args.ticks is not None):
        parser.error('volume/dim require ticks; other actions take no ticks')
    try:
        Controls().action(args.action, checked_ticks(args.ticks) if args.ticks is not None else 0)
    except (ValueError, OSError, subprocess.SubprocessError, KeyError) as exc:
        text = str(exc) if isinstance(exc, ValueError) else 'Required desktop command failed; no automatic retry.'
        print(text, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
