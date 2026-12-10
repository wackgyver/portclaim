"""Offline-first embeddable SDK-template editor; never starts hardware on open."""
from __future__ import annotations

from collections import deque
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, ttk, messagebox

from client.common.control_surface import (
    SurfaceClient, SurfaceError, hub_origin, load_profile, save_profile, validate_snapshot, verify_target,
)
from client.common.control_surface_receiver import Receiver, mapped_action_block_reason
from client.common.opendeck import RelayReceiver, desktop_environment
from proto import control_surface as wire


class SurfaceEditor:
    def __init__(self, parent, hub):
        self.window = ttk.Frame(parent)
        self._hub_input = hub
        self._hub_changed = self._closed = self._busy = False
        self._inventory_available = True
        self._hub = None
        try:
            self._hub = hub_origin(hub)
        except SurfaceError:
            pass  # Invalid/private environment values never appear in the UI.
        self._client = self._receiver = None
        self._devices, self._capabilities, self._bindings = {}, {}, {}
        self._revision = 0
        self._events = queue.Queue(maxsize=1)
        self._cancel = threading.Event()
        self._after_id = None
        self._lines = deque(maxlen=100)
        self._show_events = False
        self._actions = {label: action for action, label in {**wire.ACTIONS, **wire.WOW_ACTIONS}.items()}
        self.wow_board = None
        self.model = tk.StringVar(master=self.window, value='n3')
        self.target = tk.StringVar(master=self.window, value='')
        self.status = tk.StringVar(master=self.window, value='Offline editor. Nothing loaded, inspected or started.')
        self.inventory = tk.StringVar(master=self.window, value='Inspect, then explicitly select an exact connection.')
        self.receiver_status = tk.StringVar(master=self.window, value='Stopped; observer mode creates no input sink.')
        self.action_gate_status = tk.StringVar(master=self.window)
        self._build()
        self._set_profile(wire.default_profile())
        self._after_id = self.window.after(100, self._poll)

    def _build(self):
        host = ttk.Frame(self.window, padding=6)
        host.pack(fill='both', expand=True)
        ttk.Label(host, text='Control surfaces — device relay', style='Head.TLabel').pack(anchor='w')
        ttk.Label(host, text='OpenDeck owns mapping and actions. Open it, inspect/select the AJAZZ, then connect. '
                  'Opening either app never captures a device automatically.', wraplength=550).pack(anchor='w', pady=3)
        row = ttk.Frame(host)
        row.pack(fill='x', pady=4)
        self.open_deck_btn = ttk.Button(row, text='Open OpenDeck', command=self._open_opendeck)
        self.open_deck_btn.pack(side='left', padx=3)
        self.deck_btn = ttk.Button(row, text='Connect to OpenDeck', command=self._start_opendeck)
        self.deck_btn.pack(side='left', padx=3)
        ttk.Label(host, text='AKP03E preview: controls are not locally verified. Starting Observe or mapped actions '
                  'sets brightness to 50% and clears LCD icons. Profiles are receiver intent, not device backups.',
                  wraplength=550).pack(anchor='w', pady=4)
        self.description = tk.StringVar(master=self.window)
        ttk.Label(host, textvariable=self.description, wraplength=550).pack(anchor='w')
        row = ttk.Frame(host)
        row.pack(fill='x', pady=4)
        ttk.Label(row, text='Legacy fallback template').pack(side='left')
        combo = ttk.Combobox(row, textvariable=self.model, values=tuple(wire.MODELS), state='readonly', width=14)
        combo.pack(side='left', padx=5)
        combo.bind('<<ComboboxSelected>>', self._template_changed)
        ttk.Button(row, text='Import profile…', command=self._load).pack(side='left', padx=3)
        ttk.Button(row, text='Export profile…', command=self._save).pack(side='left', padx=3)
        row = ttk.Frame(host)
        row.pack(fill='x', pady=4)
        self.inspect_btn = ttk.Button(row, text='Inspect hub', command=self._inspect)
        self.inspect_btn.pack(side='left')
        self.target_combo = ttk.Combobox(row, textvariable=self.target, values=(), state='readonly', width=28)
        self.target_combo.pack(side='left', padx=6)
        self.target_combo.bind('<<ComboboxSelected>>', self._changed)
        ttk.Button(row, text='WoW board', command=self._wow_mode).pack(side='left', padx=3)
        ttk.Label(host, textvariable=self.inventory, wraplength=550).pack(anchor='w')
        # Activation and Stop are outside both mapping and event scrolling areas.
        row = ttk.Frame(host)
        row.pack(fill='x', pady=5)
        self.observe_btn = ttk.Button(row, text='Observe', command=lambda: self._start(True))
        self.observe_btn.pack(side='left', padx=3)
        self.start_btn = ttk.Button(row, text='Start mapped actions', command=lambda: self._start(False))
        self.start_btn.pack(side='left', padx=3)
        self.stop_btn = ttk.Button(row, text='Stop', command=self.stop)
        self.stop_btn.pack(side='left', padx=3)
        ttk.Label(host, textvariable=self.receiver_status, wraplength=550).pack(anchor='w')
        ttk.Label(host, textvariable=self.action_gate_status, wraplength=550).pack(anchor='w')
        area = ttk.Frame(host)
        area.pack(fill='x', pady=4)
        self.canvas = tk.Canvas(area, width=530, height=220, highlightthickness=0, bg='#181a1e')
        scroll = ttk.Scrollbar(area, orient='vertical', command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=scroll.set)
        self.mapping = ttk.Frame(self.canvas)
        self.canvas.create_window((0, 0), window=self.mapping, anchor='nw')
        self.mapping.bind('<Configure>', lambda _event: self.canvas.configure(scrollregion=self.canvas.bbox('all')))
        self.canvas.pack(side='left', fill='x', expand=True)
        scroll.pack(side='right', fill='y')
        ttk.Label(host, textvariable=self.status, wraplength=550).pack(anchor='w', pady=3)
        self.output = tk.Text(host, width=58, height=4, wrap='word', state='disabled',
                              bg='#1c1e24', fg='#e6e6e6', insertbackground='#e6e6e6')
        self.output.pack(fill='x')

    def _open_opendeck(self):
        if sys.platform != 'linux':
            self.status.set('This OpenDeck bridge currently targets Linux.')
            return
        try:
            subprocess.Popen([shutil.which('opendeck') or '/usr/bin/opendeck'], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             close_fds=True, start_new_session=True, env=desktop_environment())
            self.status.set('OpenDeck opened; no device captured. Inspect/select, then Connect to OpenDeck.')
        except OSError:
            self.status.set('OpenDeck is not installed or could not start; install the native package first.')

    def _deck_ready(self):
        if (sys.platform != 'linux' or self._closed or self._busy or self._hub_changed
                or not self._inventory_available or self._running() or not self._hub
                or mapped_action_block_reason()):
            return False
        try:
            verify_target(self._capabilities, self._selected(), 'akp03e_v2')
            return self._capabilities.get('output', {}).get('akp03e_v2') == ['images', 'brightness', 'clear']
        except ValueError:
            return False

    def _start_opendeck(self):
        if not self._deck_ready():
            self.status.set('OpenDeck relay unavailable: inspect/select an idle AKP03E Preview on a two-way-capable hub.')
            return
        try:
            self._receiver = RelayReceiver(self._hub, os.environ.get('USB_LOOM_TOKEN', ''), self._selected())
            self._clear_event_view()
            self._receiver.start()
            self.status.set('Explicit device relay to OpenDeck. Legacy mappings are not active; Stop disconnects the deck.')
        except (ValueError, RuntimeError):
            self.status.set('Could not start OpenDeck relay; inspect before another explicit attempt.')
        self._controls()

    def _wow_mode(self):
        if self.wow_board is None:
            self._set_profile(wire.default_wow_profile())

    def _set_profile(self, value):
        profile = wire.validate_profile(value)
        self.stop()
        self.model.set(profile['model'])
        if self.wow_board is not None:
            self.wow_board.close()
            self.wow_board = None
        for widget in self.mapping.winfo_children():
            widget.destroy()
        self._bindings = {}
        if profile['schema'] == 2:
            from client.wow_ui import WowBoard
            labels = {**wire.ACTIONS, **wire.WOW_ACTIONS}
            self._bindings = {slot: tk.StringVar(master=self.window, value=labels[action])
                              for slot, action in profile['bindings'].items()}
            self.wow_board = WowBoard(self.mapping, profile, self._bindings, self._changed)
            self.canvas.configure(height=430)
            self.description.set('WoW deck: six macro screens, three chat buttons, optional dial dictation. Icons apply on explicit Start/Observe.')
            self.canvas.yview_moveto(0)
            self._changed()
            return
        self.canvas.configure(height=220)
        for index, (slot, label) in enumerate(wire.binding_slots(profile['model']).items()):
            cell = ttk.Frame(self.mapping, padding=(4, 2))
            cell.grid(row=index // 2, column=index % 2, sticky='w', padx=(0, 12))
            ttk.Label(cell, text=label, wraplength=235).pack(anchor='w')
            var = tk.StringVar(master=self.window, value=wire.ACTIONS[profile['bindings'][slot]])
            self._bindings[slot] = var
            combo = ttk.Combobox(cell, textvariable=var, values=tuple(wire.ACTIONS.values()), state='readonly', width=23)
            combo.pack(anchor='w')
            combo.bind('<<ComboboxSelected>>', self._changed)
        spec = wire.model_spec(profile['model'])
        self.description.set(f"{spec['title']}: {len(spec['buttons'])} input keys, {spec['knobs']} knobs; "
                             f"{len(spec['images'])} separate image slots. OpenDeck controls live LCD images/brightness. "
                             'All mappings default to Unassigned; compact logical layout only.')
        self.canvas.yview_moveto(0)
        self._changed()

    def _profile(self):
        try:
            if self.wow_board is not None:
                return self.wow_board.profile({slot: self._actions[var.get()] for slot, var in self._bindings.items()})
            return wire.validate_profile({'schema': 1, 'model': self.model.get(),
                                          'bindings': {slot: self._actions[var.get()]
                                                       for slot, var in self._bindings.items()}})
        except (ValueError, KeyError):
            raise SurfaceError('Invalid local mapping selection.') from None

    def _template_changed(self, _event=None):
        self._set_profile(wire.default_profile(self.model.get()))

    def _changed(self, _event=None):
        self._revision += 1
        self.stop()
        self._clear_event_view()
        row = self._devices.get(self.target.get())
        if row is not None:
            mismatch = ' Template does not match this candidate.' if row['model'] != self.model.get() else ''
            self.inventory.set(f"Selected {row['connection_id']}: {row['product']} — SDK {row['model']}, "
                               f"USB {row['vid']}:{row['pid']} rev {row['usb_revision']}. "
                               + ('Qualified by hub. ' if row['qualified'] else
                                  'Preview enabled; controls unverified. ' if row.get('capture_available') else
                                  'Capture not enabled. ')
                               + self._capabilities.get('reason', '') + mismatch)
        self.status.set('Local intent only. Editing stops the session; Start freezes a copy. Nothing saved or sent.')
        self._controls()

    def _clear_event_view(self):
        self._show_events = False
        self._lines.clear()
        self.output.configure(state='normal')
        self.output.delete('1.0', 'end')
        self.output.configure(state='disabled')

    def _running(self):
        return bool(self._receiver and self._receiver.thread and self._receiver.thread.is_alive())

    def _selected(self):
        row = self._devices.get(self.target.get())
        if row is None:
            raise SurfaceError('Inspect and explicitly select an exact current connection.')
        return wire.target({key: row[key] for key in ('connection_id', 'generation')})

    def _ready(self):
        if (self._closed or self._busy or self._hub_changed or not self._inventory_available
                or self._running() or not self._hub):
            return False
        try:
            verify_target(self._capabilities, self._selected(), self._profile()['model'])
            return True
        except ValueError:
            return False

    def _mapped_reason(self):
        reason = mapped_action_block_reason()
        if not reason and getattr(self, 'wow_board', None) is not None:
            if sys.platform != 'linux':
                return 'WoW mapped actions currently target Linux/XWayland only.'
            from client.linux.wow_input import mapping_block_reason
            return mapping_block_reason()
        return reason

    def _controls(self):
        inspect = not (self._closed or self._busy or self._hub_changed) and bool(self._hub)
        self.inspect_btn.configure(state='normal' if inspect else 'disabled')
        state = 'normal' if self._ready() else 'disabled'
        self.observe_btn.configure(state=state)
        self.deck_btn.configure(state='normal' if self._deck_ready() else 'disabled')
        self.open_deck_btn.configure(state='normal' if sys.platform == 'linux' else 'disabled')
        reason = self._mapped_reason()
        self.action_gate_status.set(reason)
        self.start_btn.configure(state='disabled' if reason else state)
        self.stop_btn.configure(state='normal')

    def _clear_inventory(self):
        self._devices, self._capabilities = {}, {}
        self.target.set('')
        self.target_combo.configure(values=())
        self._revision += 1

    def set_receiver_hub(self, hub):
        if self._closed or self._hub_changed or hub == self._hub_input:
            return
        self._hub_changed = True  # Never retarget or revive this editor, even on change back.
        self.stop()
        self._cancel_client()
        self._clear_inventory()
        self.inventory.set('Receiver hub changed. This editor is frozen; close/reopen to inspect the new hub. Offline editing and Stop remain available.')
        self._controls()

    def set_inventory_available(self, available):
        available = available is True
        if self._closed or available == self._inventory_available:
            return
        self._inventory_available = available
        self.stop()
        self._clear_inventory()
        self.inventory.set('Activation gate changed. Inspect/select again; offline editing, inspection and Stop remain available.')
        self._controls()

    def _get_client(self):
        if self._client is None:
            self._client = SurfaceClient(self._hub, os.environ.get('USB_LOOM_TOKEN', ''))
        return self._client

    def _inspect(self):
        if self._closed or self._busy or self._hub_changed:
            return
        try:
            client = self._get_client()
        except SurfaceError as exc:
            self.inventory.set(str(exc))
            return
        self._clear_inventory()
        self._busy = True
        self._controls()
        self.inventory.set('Inspecting hub metadata asynchronously; no device initialization…')
        events, cancel, revision = self._events, self._cancel, self._revision

        def work():
            result, failure = None, None
            try:
                if cancel.is_set():
                    return
                result = validate_snapshot(client.snapshot())
            except Exception:
                failure = 'Inspection failed; check hub/token. No target selected or enabled.'
            if not cancel.is_set():
                try:
                    events.put_nowait((revision, result, failure))
                except queue.Full:
                    pass  # Only one inspection may run; an orphan cannot touch Tk.
        try:
            threading.Thread(target=work, name='surface-inspect', daemon=True).start()
        except RuntimeError:
            self._busy = False
            self.inventory.set('Could not start inspection; nothing sent.')
            self._controls()

    def _start(self, observe_only):
        reason = self._mapped_reason() if not observe_only else ''
        if reason:
            self.status.set(reason)
            self._controls()
            return
        if not self._ready():
            self.status.set('Activation unavailable: inspect/select a current target with matching model and capture enabled.')
            return
        try:
            profile = self._profile()
            if profile['schema'] == 2 and not observe_only:
                if self.wow_board is not None and self.wow_board.busy:
                    self.status.set('Wait for catalog/Apply to finish before starting mapped actions.')
                    return
                if not messagebox.askyesno('WoW reload confirmation',
                        'Have you applied these bindings and run /reload in WoW on the intended character?\n\n'
                        'File checks cannot prove what the game has loaded. F13–F21 must be free.\n'
                        'Macros follow normal WoW name semantics in combat. Dictation returns a draft only.\n'
                        'Start mapped actions?', parent=self.window):
                    self.status.set('Mapped actions not started; reload/verify the intended WoW character first.')
                    return
            receiver = Receiver(self._get_client(), self._selected(), profile, observe_only=observe_only)
            self._receiver = receiver
            self._clear_event_view()
            receiver.start()
            self._show_events = True
            self.status.set('Observe only; no desktop actions. SDK startup and keep-alive active.' if observe_only else
                            'Explicit mapped actions. WoW actions require game focus; no auto-send or persistent device programming.')
        except (ValueError, RuntimeError):
            self.status.set('Could not start receiver; inspect before another explicit attempt.')
        self._controls()

    def stop(self):
        if self._receiver is not None:
            self._receiver.stop()

    def _cancel_client(self):
        cancel = getattr(self._client, 'cancel', None)
        if callable(cancel):
            cancel()

    def _load(self):
        path = filedialog.askopenfilename(parent=self.window, title='Import local receiver profile',
                                          filetypes=[('JSON profiles', '*.json')])
        if not path or self._closed:
            return
        try:
            self._set_profile(load_profile(path))
            self.status.set('Imported local receiver intent, not device configuration or qualification.')
        except ValueError:
            self.status.set('Invalid local profile; editor unchanged.')

    def _save(self):
        path = filedialog.asksaveasfilename(parent=self.window, title='Export local receiver profile',
                                            defaultextension='.json', filetypes=[('JSON profiles', '*.json')])
        if not path or self._closed:
            return
        try:
            save_profile(self._profile(), path)
            self.status.set('Exported local receiver intent only; device unchanged.')
        except ValueError:
            self.status.set('Profile export failed; device unchanged.')

    def _poll(self):
        if self._closed:
            return
        try:
            revision, result, failure = self._events.get_nowait()
        except queue.Empty:
            pass
        else:
            self._busy = False
            if self._hub_changed or revision != self._revision:
                self.inventory.set('Stale inspection discarded; inspect again in a current editor.')
            elif failure:
                self.inventory.set(failure)
            else:
                self._capabilities = result
                self._devices = {row['connection_id']: row for row in result['devices']}
                self.target_combo.configure(values=tuple(self._devices))
                self.target.set('')  # Never auto-select even the sole device.
                self.inventory.set(f"{len(self._devices)} candidate(s). Select a connection explicitly. "
                                   + ('Hub unavailable. ' if not result['available'] else '')
                                   + result['reason'])
        if self._receiver:
            state, count = self._receiver.status()
            if self.wow_board is not None:
                self.wow_board.voice_update(self._receiver.voice_snapshot())
            self.receiver_status.set(f'{state}; {count} input events.')
            events = self._receiver.drain()
            if events and self._show_events:
                if self.wow_board is not None:
                    for event in events:
                        self.wow_board.highlight(event)
                self._lines.extend(json.dumps(event, sort_keys=True) for event in events)
                self.output.configure(state='normal')
                self.output.delete('1.0', 'end')
                self.output.insert('1.0', '\n'.join(self._lines))
                self.output.configure(state='disabled')
        self._controls()
        self._after_id = self.window.after(100, self._poll)

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self.wow_board is not None:
            self.wow_board.close()
        self._cancel.set()
        self.stop()
        self._cancel_client()
        if self._after_id is not None:
            try:
                self.window.after_cancel(self._after_id)
            except tk.TclError:
                pass
            self._after_id = None
        try:
            self.window.destroy()
        except tk.TclError:
            pass
