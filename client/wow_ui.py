"""Visual AKP03E macro mapper. GUI selection never sends a key or opens USB."""
from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from proto import control_surface as wire


def _work(kind, root, character, keys, general, events, revision):
    try:
        from client.common import wow
        catalog = wow.scan_macros(root, character)
        icons = {'icons': {}, 'missing': []}
        warning = ''
        if kind == 'apply':
            records = wow.resolve_macros(catalog, keys)
            wow.export_addon(root, records, character=character, general=general)
        else:
            ids = [m['icon'] for m in catalog['macros'] if m['icon'] > 0]
            if ids:
                try:
                    from client.common.wow_icons import extract_icons
                    icons = extract_icons(root, ids)
                except ValueError as exc:
                    warning = str(exc)
        result = (revision, kind, catalog, icons, warning, None)
    except Exception as exc:
        result = (revision, kind, None, None, '', str(exc)[:220])
    try:
        events.put_nowait(result)
    except queue.Full:
        pass


class WowBoard:
    def __init__(self, parent, profile, bindings, changed):
        self.frame = ttk.Frame(parent)
        self.frame.pack(fill='both', expand=True)
        self.changed, self.bindings = changed, bindings
        w = profile['wow']
        self.keys = list(w['macros'])
        self.root = tk.StringVar(master=self.frame, value=w['install_root'] or str(Path.home() / 'Games/Blizzard/games/World of Warcraft'))
        self.character = tk.StringVar(master=self.frame, value=w['character'])
        self.general = tk.StringVar(master=self.frame, value=w['general'])
        self.dial = tk.StringVar(master=self.frame, value=next((str(n) for n in (1, 2, 3)
                          if profile['bindings'][f'knob_{n}.press'] == 'wow.dictate'), 'Unassigned'))
        self.selection = tk.StringVar(master=self.frame, value='Screen 1 — select a macro below')
        self.choice = tk.StringVar(master=self.frame, value='Unassigned')
        self.info = tk.StringVar(master=self.frame, value='Refresh reads saved macros/icons and stops mapped actions. It never starts capture.')
        self.catalog = None
        self.icons, self.photos, self.labels = {}, {}, {'Unassigned': None}
        self.selected = 0
        self.busy = self.closed = False
        self.revision = 0
        self.events = queue.Queue(maxsize=1)
        self.board = tk.Canvas(self.frame, width=520, height=254, background='#20242b', highlightthickness=0)
        self.board.pack(fill='x')
        self.board.bind('<Button-1>', self._click)
        ttk.Label(self.frame, textvariable=self.selection).pack(anchor='w', padx=5)
        self.macros = ttk.Combobox(self.frame, state='normal', textvariable=self.choice, width=57, values=('Unassigned',))
        self.macros.pack(fill='x', padx=5, pady=3)
        self.macros.bind('<<ComboboxSelected>>', self._assign)
        self.macros.bind('<KeyRelease>', self._search)
        self.macros.bind('<Return>', self._assign)
        row = ttk.Frame(self.frame); row.pack(fill='x', pady=3)
        ttk.Entry(row, textvariable=self.root, width=48).pack(side='left', fill='x', expand=True)
        ttk.Button(row, text='WoW folder…', command=self._browse).pack(side='left')
        row = ttk.Frame(self.frame); row.pack(fill='x', pady=3)
        ttk.Label(row, text='Character').pack(side='left')
        self.characters = ttk.Combobox(row, state='readonly', textvariable=self.character, values=('',), width=37)
        self.characters.pack(side='left', padx=5)
        self.characters.bind('<<ComboboxSelected>>', lambda _e: self._run('refresh'))
        row = ttk.Frame(self.frame); row.pack(fill='x', pady=3)
        ttk.Label(row, text='Large dial press').pack(side='left')
        dial = ttk.Combobox(row, state='readonly', textvariable=self.dial, values=('Unassigned', '1', '2', '3'), width=11)
        dial.pack(side='left', padx=5); dial.bind('<<ComboboxSelected>>', self._dial)
        ttk.Label(row, text='Public chat').pack(side='left')
        general = ttk.Combobox(row, state='readonly', textvariable=self.general, values=('general', 'say'), width=10)
        general.pack(side='left', padx=5); general.bind('<<ComboboxSelected>>', self._edited)
        row = ttk.Frame(self.frame); row.pack(fill='x', pady=4)
        self.refresh = ttk.Button(row, text='Refresh macros / icons', command=lambda: self._run('refresh'))
        self.refresh.pack(side='left', padx=3)
        self.apply = ttk.Button(row, text='Apply WoW bindings…', command=self._apply)
        self.apply.pack(side='left', padx=3)
        ttk.Label(self.frame, textvariable=self.info, wraplength=500).pack(anchor='w', padx=5, pady=3)
        ttk.Label(self.frame, text='SDK-layout preview; select the large dial explicitly. Bottom row: General / Party / open Whisper.\n'
                  'Clicking this drawing only selects. Start is explicit; Enter sends chat manually.', wraplength=500).pack(anchor='w', padx=5)
        self.voice_state = tk.StringVar(master=self.frame, value='WoW dictation: idle; draft-only, never automatic typing or sending.')
        ttk.Label(self.frame, textvariable=self.voice_state, wraplength=500).pack(anchor='w', padx=5)
        self.draft = tk.Text(self.frame, height=2, width=55, state='disabled', wrap='word')
        self.draft.pack(fill='x', padx=5)
        ttk.Button(self.frame, text='Copy dictation draft (paste manually into WoW)', command=self._copy_draft).pack(anchor='w', padx=5, pady=3)
        self._voice_value = ('idle', '')
        self._draw()
        self.after = self.frame.after(120, self._poll)
        self.root.trace_add('write', lambda *_: self._edited())

    def _edited(self, _event=None):
        self.revision += 1
        self.changed()

    def _browse(self):
        path = filedialog.askdirectory(parent=self.frame, title='WoW root containing Data and _forever_')
        if path:
            self.root.set(path); self._edited(); self._run('refresh')

    def _dial(self, _event=None):
        for n in (1, 2, 3):
            key = f'knob_{n}.press'
            if self.bindings[key].get() == wire.WOW_ACTIONS['wow.dictate']:
                self.bindings[key].set(wire.ACTIONS['none'])
        if self.dial.get() in ('1', '2', '3'):
            self.bindings[f'knob_{self.dial.get()}.press'].set(wire.WOW_ACTIONS['wow.dictate'])
        self._edited(); self._draw()

    def _search(self, event):
        if event.keysym not in ('Up', 'Down', 'Return', 'Escape', 'Tab'):
            term = self.choice.get().casefold()
            self.macros.configure(values=tuple(label for label in self.labels if term in label.casefold()))
            self.info.set('Type to filter, then open the dropdown and choose a result. Search text alone does not change the assignment.')

    def _assign(self, _event=None):
        if self.choice.get() not in self.labels:
            return
        self.keys[self.selected] = self.labels[self.choice.get()]
        self.macros.configure(values=tuple(self.labels))
        self._edited(); self._draw()

    def _click(self, event):
        tags = self.board.gettags('current')
        for tag in tags:
            if tag.startswith('screen:'):
                self.selected = int(tag.split(':')[1]); self._select(); self._draw(); return

    def _select(self):
        self.selection.set(f'Screen {self.selected + 1} — row {self.selected // 3 + 1}, column {self.selected % 3 + 1}')
        key = self.keys[self.selected]
        self.choice.set(next((label for label, value in self.labels.items() if value == key), 'Missing — refresh/reselect'))

    def _draw(self, active=None):
        c = self.board; c.delete('all')
        c.create_rectangle(5, 4, 514, 249, fill='#101318', outline='#687586', width=2)
        bykey = {m['key']: m for m in (self.catalog or {}).get('macros', [])}
        for n in range(3):
            x = 100 + n * 160
            c.create_oval(x - 21, 12, x + 21, 54, fill='#586271', outline='#c0cad5', width=2)
            c.create_text(x, 33, text=f'D{n + 1}', fill='white')
        for n in range(6):
            x, y = 58 + (n % 3) * 160, 62 + (n // 3) * 76
            tag = (f'screen:{n}',)
            color = '#71d5ab' if active == n else '#a9cce9' if n == self.selected else '#5b6675'
            c.create_rectangle(x, y, x + 85, y + 70, fill='#272e38', outline=color, width=3, tags=tag)
            record = bykey.get(self.keys[n]); photo = self.photos.get(str(record['icon'])) if record else None
            if photo:
                c.create_image(x + 42, y + 34, image=photo, tags=tag)
            else:
                label = 'Unassigned' if self.keys[n] is None else record['name'] if record else 'Missing macro'
                c.create_text(x + 42, y + 30, text=label[:24], width=78, fill='white', tags=tag)
            c.create_text(x - 10, y + 6, text=str(n + 1), fill='#dde7f0', tags=tag)
        for n, text in enumerate(('General', 'Party', 'Whisper')):
            x = 58 + n * 160
            c.create_rectangle(x, 219, x + 85, 242, fill='#3a4658', outline='#9eafc4')
            c.create_text(x + 42, 230, text=text, fill='white')

    def highlight(self, event):
        control = event.get('control', '')
        if event.get('kind') == 'button' and event.get('state') == 1 and control in tuple(f'button_{n}' for n in range(1, 7)):
            self._draw(int(control.split('_')[1]) - 1)

    def voice_update(self, value):
        if value == self._voice_value:
            return
        self._voice_value = value
        state, text = value
        self.voice_state.set('WoW dictation: ' + state + '. No automatic typing/sending.')
        self.draft.configure(state='normal')
        self.draft.delete('1.0', 'end')
        self.draft.insert('1.0', text[:4096])
        self.draft.configure(state='disabled')

    def _copy_draft(self):
        text = ' '.join(self._voice_value[1].split())  # WoW chat is single-line; never copy CR/LF as implicit submits.
        if text:
            self.frame.clipboard_clear()
            self.frame.clipboard_append(text)
            self.info.set('Single-line draft copied. Paste into the intended WoW chat box; check destination/length before Enter.')

    def profile(self, bindings):
        return wire.validate_profile({'schema': 2, 'model': 'akp03e_v2', 'bindings': bindings,
               'wow': {'install_root': self.root.get(), 'character': self.character.get(),
                       'macros': list(self.keys), 'general': self.general.get()}})

    def _apply(self):
        if messagebox.askokcancel('Apply WoW deck bindings', 'Install/update only the PortClaimDeck addon. Your existing macros are not edited.\n'
                                  'F13–F21 must be free. WoW must reload its UI after Apply.\nContinue?', parent=self.frame):
            self._run('apply')

    def _run(self, kind):
        if self.busy or self.closed:
            return
        self._edited()
        self.busy = True
        self.refresh.configure(state='disabled'); self.apply.configure(state='disabled')
        self.info.set('Reading local macro catalog…' if kind == 'refresh' else 'Applying owned companion files…')
        args = (kind, self.root.get(), self.character.get(), list(self.keys), self.general.get(), self.events, self.revision)
        threading.Thread(target=_work, args=args, daemon=True, name='wow-catalog').start()

    def _poll(self):
        if self.closed:
            return
        try:
            revision, kind, catalog, icons, warning, failure = self.events.get_nowait()
        except queue.Empty:
            pass
        else:
            self.busy = False
            self.refresh.configure(state='normal'); self.apply.configure(state='normal')
            if failure:
                self.info.set(failure)
            elif revision != self.revision:
                self.info.set('Settings changed during work; refresh again. No automatic activation.')
            else:
                self.catalog = catalog
                self.characters.configure(values=('', *catalog['characters']))
                self.labels = {'Unassigned': None}
                for m in catalog['macros']:
                    label = f"{m['name']} — {m['scope']} · {m['character'] or m['account']}"
                    if label in self.labels:
                        label += ' · ' + m['saved_id']
                    self.labels[label] = m['key']
                self.macros.configure(values=tuple(self.labels))
                if kind == 'refresh':
                    self.icons = icons['icons']; self.photos = {}
                    for ident, paths in self.icons.items():
                        try:
                            self.photos[ident] = tk.PhotoImage(master=self.frame, file=paths['png'])
                        except (tk.TclError, OSError):
                            pass
                self.info.set('Applied. Reload WoW UI (/reload) before using these bindings. File export is not proof of game loading.' if kind == 'apply' else
                              f"{len(catalog['macros'])} saved macros; {len(self.photos)} icons. " + (warning or 'Select screens, then Apply WoW bindings.'))
                self._select(); self._draw()
        self.after = self.frame.after(120, self._poll)

    def close(self):
        self.closed = True
        try:
            self.frame.after_cancel(self.after)
        except tk.TclError:
            pass
