"""Connect-only AJAZZ transport panel. No mapper, startup claim or reconnect loop."""
from __future__ import annotations

import os
import queue
import sys
import threading
import tkinter as tk
from tkinter import ttk

from client.common.control_surface import SurfaceClient, SurfaceError, hub_origin, verify_target
from client.common.control_surface_receiver import mapped_action_block_reason
from client.common.opendeck import MODEL, STATES, RelayReceiver


# Fixed messages only: do not render server bodies, credentials or plugin settings.
STATUS = {
    'connecting': 'Connecting…',
    'active': 'Connected to OpenDeck.',
    'stopped': 'Disconnected.',
    'error': 'Connection failed. Check OpenDeck and the hub before connecting again.',
    'uncertain': 'Disconnected — hub cleanup unconfirmed. Hub recovery is required before reconnecting.',
    'busy': 'AJAZZ is already in use. Disconnect its current owner first.',
    'unavailable': 'OpenDeck or its PortClaim provider is unavailable. Open OpenDeck, then Connect.',
}


def connection_target(snapshot):
    """One explicit Connect resolves ONE AJAZZ, never an arbitrary first device."""
    if not snapshot['available']:
        reason = snapshot['reason']
        if reason.startswith('Surface output unconfirmed'):
            raise SurfaceError('Display update failed. The hub needs recovery before reconnecting.')
        if reason.startswith(('Surface cleanup failed', 'Surface acquisition failed')):
            raise SurfaceError('Hub device cleanup is unconfirmed. Hub recovery is required.')
        raise SurfaceError('AJAZZ capture is unavailable on the hub. Check its runtime and device connection.')
    if snapshot['busy']:
        raise SurfaceError(STATUS['busy'])
    rows = [row for row in snapshot['devices'] if row['model'] == MODEL]
    if not rows:
        raise SurfaceError('No supported AJAZZ AKP03E rev.2 is connected to this hub.')
    if len(rows) != 1:
        raise SurfaceError('More than one AJAZZ is present. Leave only the intended device connected, then Connect.')
    target = {key: rows[0][key] for key in ('connection_id', 'generation')}
    verify_target(snapshot, target, MODEL)  # Exact identity, availability and model; provider rechecks before claim.
    if snapshot.get('output', {}).get(MODEL) != ['images', 'brightness', 'clear']:
        raise SurfaceError('The hub needs the two-way OpenDeck transport update.')
    return target


class SurfaceConnection:
    def __init__(self, parent, hub):
        self.window = ttk.Frame(parent, padding=8)
        self._hub_input, self._hub = hub, None
        self._closed = self._hub_changed = self._busy = self._stopping = False
        self._receiver = self._client = None
        self._cancel = threading.Event()
        self._events = queue.Queue(maxsize=1)
        try:
            self._hub = hub_origin(hub)
        except SurfaceError:
            pass
        self.status = tk.StringVar(master=self.window, value='Disconnected.')
        ttk.Label(self.window, text='AJAZZ connection', style='Head.TLabel').pack(anchor='w')
        ttk.Label(self.window, text='Buttons, dials and displays are managed in OpenDeck.',
                  wraplength=540).pack(anchor='w', pady=(4, 12))
        self.connect_btn = ttk.Button(self.window, text='Connect', command=self.toggle)
        self.connect_btn.pack(anchor='w')
        ttk.Label(self.window, textvariable=self.status, wraplength=540).pack(anchor='w', pady=10)
        ttk.Label(self.window, text='Preview · Connecting clears existing LCD images; startup brightness is 50%.',
                  style='Muted.TLabel', wraplength=540).pack(anchor='w')
        self._controls()
        self._after_id = self.window.after(100, self._poll)

    def _running(self):
        return bool(self._receiver and self._receiver.thread and self._receiver.thread.is_alive())

    def _controls(self):
        pending = self._busy or self._running()
        self.connect_btn.configure(text='Disconnect' if pending else 'Connect',
                                   state='normal' if (pending and not self._stopping) or
                                   (not pending and not self._hub_changed and self._hub and sys.platform == 'linux')
                                   else 'disabled')

    def toggle(self):
        if self._closed:
            return
        if self._busy or self._running():
            self.stop()
            return
        if self._hub_changed or not self._hub or sys.platform != 'linux':
            return
        if mapped_action_block_reason():
            self.status.set('Previous deck input cleanup is unconfirmed. Resolve it before connecting.')
            return
        self._receiver = None
        self._cancel = threading.Event()
        try:
            self._client = SurfaceClient(self._hub, os.environ.get('USB_LOOM_TOKEN', ''))
        except SurfaceError:
            self.status.set('Hub settings are incomplete. Check the PortClaim configuration.')
            return
        client, cancel, events = self._client, self._cancel, self._events
        self._busy, self._stopping = True, False
        self.status.set('Connecting…')
        self._controls()

        def discover():
            target, failure = None, None
            try:
                if not cancel.is_set():
                    target = connection_target(client.snapshot())
            except SurfaceError as exc:
                failure = str(exc)  # SurfaceError is the fixed/sanitized transport contract.
            except Exception:
                failure = 'Could not check the hub. Nothing connected.'
            try:
                events.put_nowait((target, failure))
            except queue.Full:
                pass
        try:
            threading.Thread(target=discover, name='surface-connect', daemon=True).start()
        except RuntimeError:
            self._busy = False
            self.status.set('Could not start connection check. Nothing connected.')
            self._controls()

    def stop(self):
        if self._closed:
            return
        pending = self._busy or self._running()
        self._cancel.set()
        if self._client is not None:
            self._client.cancel()
        if self._receiver is not None:
            self._receiver.stop()
        self._stopping = pending
        if pending:
            self.status.set('Disconnecting…')
        self._controls()

    def set_receiver_hub(self, hub):
        if self._closed or self._hub_changed or hub == self._hub_input:
            return
        self._hub_changed = True  # A running owner is never retargeted to another hub.
        self.stop()
        self.status.set('Hub address changed. Reopen PortClaim before connecting to the new hub.')
        self._controls()

    def _poll(self):
        if self._closed:
            return
        try:
            target, failure = self._events.get_nowait()
        except queue.Empty:
            pass
        else:
            self._busy = False
            if self._cancel.is_set() or self._hub_changed:
                self.status.set('Disconnected.')
            elif failure:
                self.status.set(failure)
            elif target is not None:
                try:
                    self._receiver = RelayReceiver(self._hub, os.environ.get('USB_LOOM_TOKEN', ''), target)
                    self._receiver.start()
                except (ValueError, RuntimeError):
                    self.status.set('Could not start the connection. Check OpenDeck and the hub.')
        if self._receiver is not None:
            state, _count = self._receiver.status()
            text = next((STATUS[key] for key, value in STATES.items() if value == state), STATUS['error'])
            self.status.set('Disconnecting…' if self._stopping and self._running() else text)
        if self._hub_changed:
            self.status.set('Hub address changed. Reopen PortClaim before connecting to the new hub.')
        if not self._busy and not self._running():
            self._stopping = False
        self._controls()
        self._after_id = self.window.after(100, self._poll)

    def close(self):
        if self._closed:
            return
        self.stop()
        self._closed = True
        try:
            self.window.after_cancel(self._after_id)
            self.window.destroy()
        except tk.TclError:
            pass
