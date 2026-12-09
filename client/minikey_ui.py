"""Explicit MINI profile, prepare/confirm/apply and media-claim window."""
from __future__ import annotations

import json
import os
import queue
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

from client.common.minikey import MiniKeyClient, hub_origin, load_profile, save_profile
from client.common.minikey_receiver import Receiver
from proto.minikey import ACTIONS, CONTROLS, VARIANTS, MiniKeyError, default_profile, preview, validate_profile


class MiniKeyEditor:
    """Reusable offline-first editor. Its hub origin is immutable for its lifetime."""
    def __init__(self, root, hub: str, *, window=None):
        self.window=window if window is not None else ttk.Frame(root)
        self._hub_changed=False
        self._inventory_available=True  # Standalone host has no /v1/devices gate.
        self._closed=self._busy=False
        self._events=queue.Queue(maxsize=1)
        self._cancel=threading.Event()
        self._after_id=None;self._revision=0;self._prepared=None;self._client=None
        self._media=None;self._devices={};self._capabilities={};self._uncertain=False
        self._hub=None;self._hub_error=None
        try:self._hub=hub_origin(hub)
        except MiniKeyError as exc:self._hub_error=str(exc)
        self._actions={label:key for key,label in ACTIONS.items()}
        self._bindings={key:tk.StringVar(master=self.window) for key,_,_ in CONTROLS}
        self.layer=tk.StringVar(master=self.window)
        self.variant=tk.StringVar(master=self.window)
        self.target=tk.StringVar(master=self.window,value='')
        self.status=tk.StringVar(master=self.window,value='Offline editor. No saved profile loaded or hub inspected.')
        self.inventory=tk.StringVar(master=self.window,value='Inspect, then explicitly select a current device.')
        self.media_status=tk.StringVar(master=self.window,value='Media stopped; no startup or bulk-Connect claim.')
        self._build();self._set_profile(default_profile())
        self._after_id=self.window.after(100,self._poll)

    def _build(self):
        host=ttk.Frame(self.window,padding=6);host.pack(fill='both',expand=True)
        ttk.Label(host,text='Mini keyboard — 3 buttons + dial',style='Head.TLabel').pack(anchor='w')
        ttk.Label(host,text='Profiles are desired settings, not readback or backups. Apply writes persistently. '
                  'Live: report3/layer 1 only. Only slot 1 Play/Pause was hardware-tested; verify other assignments.',
                  wraplength=660).pack(anchor='w',pady=4)
        self.origin_status=tk.StringVar(master=self.window,value='Frozen hub: '+(self._hub or 'invalid / unset — offline editing available'))
        ttk.Label(host,textvariable=self.origin_status,wraplength=660).pack(anchor='w')
        row=ttk.Frame(host);row.pack(fill='x',pady=5)
        self.inspect_btn=ttk.Button(row,text='Inspect hub (read-only)',command=self._inspect)
        self.inspect_btn.pack(side='left')
        self.target_combo=ttk.Combobox(row,textvariable=self.target,state='readonly',values=(),width=30)
        self.target_combo.pack(side='left',padx=8)
        self.target_combo.bind('<<ComboboxSelected>>',self._target_changed)
        ttk.Label(host,textvariable=self.inventory,wraplength=660).pack(anchor='w',pady=4)
        grid=ttk.Frame(host);grid.pack(fill='x',pady=4)
        for row,(key,label,slot) in enumerate(CONTROLS):
            ttk.Label(grid,text=f'{label} [slot {slot}]').grid(row=row,column=0,sticky='w',pady=2)
            combo=ttk.Combobox(grid,textvariable=self._bindings[key],state='readonly',values=tuple(ACTIONS.values()),width=28)
            combo.grid(row=row,column=1,sticky='ew',padx=12)
            combo.bind('<<ComboboxSelected>>',self._changed)
        grid.columnconfigure(1,weight=1)
        row=ttk.Frame(host);row.pack(fill='x',pady=4)
        ttk.Label(row,text='Layer (live: 1 only)').pack(side='left')
        combo=ttk.Combobox(row,textvariable=self.layer,state='readonly',values=('1','2','3'),width=4)
        combo.pack(side='left',padx=8);combo.bind('<<ComboboxSelected>>',self._changed)
        ttk.Label(row,text='Protocol (live: report3 only)').pack(side='left')
        combo=ttk.Combobox(row,textvariable=self.variant,state='readonly',values=VARIANTS,width=14)
        combo.pack(side='left',padx=8);combo.bind('<<ComboboxSelected>>',self._changed)
        ttk.Label(host,text='Leave unchanged omits a slot; it does not disable it. Dial press defaults to unchanged. '
                  'Stop media before preparing a write.',wraplength=660).pack(anchor='w',pady=4)
        row=ttk.Frame(host);row.pack(fill='x',pady=4)
        for text,command in (('Media preset',self._preset),('Load local profile',self._load),
                             ('Save local profile',self._save),('Preview packets',self._preview)):
            ttk.Button(row,text=text,command=command).pack(side='left',padx=3)
        row=ttk.Frame(host);row.pack(fill='x',pady=4)
        self.prepare_btn=ttk.Button(row,text='Prepare selected device',command=self._prepare)
        self.prepare_btn.pack(side='left',padx=3)
        self.apply_btn=ttk.Button(row,text='Confirm & apply…',command=self._apply)
        self.apply_btn.pack(side='left',padx=3)
        row=ttk.Frame(host);row.pack(fill='x',pady=4)
        self.start_btn=ttk.Button(row,text='Start media here',command=self._start_media)
        self.start_btn.pack(side='left',padx=3)
        self.stop_btn=ttk.Button(row,text='Stop media',command=self._stop_media)
        self.stop_btn.pack(side='left',padx=3)
        ttk.Label(host,textvariable=self.media_status,wraplength=660).pack(anchor='w',pady=3)
        ttk.Label(host,textvariable=self.status,wraplength=660).pack(anchor='w',pady=3)
        output=ttk.Frame(host);output.pack(fill='both',expand=True)
        self.output=tk.Text(output,height=4,width=40,wrap='word',state='disabled')
        scroll=ttk.Scrollbar(output,orient='vertical',command=self.output.yview)
        self.output.configure(yscrollcommand=scroll.set)
        self.output.pack(side='left',fill='both',expand=True);scroll.pack(side='right',fill='y')

    def set_receiver_hub(self, hub):
        """Never retarget a live editor, even temporarily during a modal dialog.

        Once the receiver origin changes, require explicit close/reopen. Stop and
        local profile editing remain usable; an already sent Apply is not undone.
        """
        if self._closed or self._hub_changed:return
        try:origin=hub_origin(hub)
        except MiniKeyError:origin=None
        if origin==self._hub:return
        self._hub_changed=True
        self._devices={};self._capabilities={};self.target.set('')
        self.target_combo.configure(values=())
        self.origin_status.set('Receiver hub changed. Editor remains frozen to '+(self._hub or 'unset')+
                               '. Close/reopen for the current hub. Stop media remains available.')
        self._invalidate()

    def set_inventory_available(self, available):
        """Main inventory can revoke live controls, never establish compatibility."""
        if self._closed or available == self._inventory_available:return
        self._inventory_available=available
        # Re-enablement is not permission to reuse a target inspected while disabled.
        self._devices={};self._capabilities={};self.target.set('')
        self.target_combo.configure(values=())
        if not available:
            self.inventory.set('Live controls unavailable in receiver inventory. Read-only inspection, offline editing and Stop remain available.')
        else:
            self.inventory.set('Receiver inventory available again. Inspect and select a target explicitly.')
        self._invalidate()

    def _set_output(self,text):
        self.output.configure(state='normal');self.output.delete('1.0','end')
        self.output.insert('1.0',text);self.output.configure(state='disabled')

    def _invalidate(self):
        self._revision+=1;self._prepared=None
        self._controls()

    def _set_profile(self,value):
        value=validate_profile(value)
        self.layer.set(str(value['layer']));self.variant.set(value['variant'])
        for key,action in value['bindings'].items():self._bindings[key].set(ACTIONS[action])
        self._invalidate();self._set_output('No current packet preview or prepared operation.')

    def _profile(self):
        try:
            profile=default_profile()
            profile.update(layer=int(self.layer.get()),variant=self.variant.get(),
                           bindings={key:self._actions[var.get()] for key,var in self._bindings.items()})
        except (KeyError,ValueError):raise MiniKeyError('Invalid editor selection.') from None
        return validate_profile(profile)

    def _selected(self):
        device=self._devices.get(self.target.get())
        if not device or not device.get('generation'):
            raise MiniKeyError('Inspect and explicitly select a supported current device.')
        return {key:device[key] for key in ('connection_id','generation')}

    def _get_client(self):
        if self._client is None:
            self._client=MiniKeyClient(self._hub,os.environ.get('USB_LOOM_TOKEN',''))
        return self._client

    def _running(self):
        return bool(self._media and self._media.thread and self._media.thread.is_alive())

    def _controls(self):
        idle=not self._busy and not self._closed and not self._hub_changed
        selected=self._inventory_available and bool(self._devices.get(self.target.get(),{}).get('generation'))
        media=self._running()
        self.inspect_btn.configure(state='normal' if idle and self._hub else 'disabled')
        self.prepare_btn.configure(state='normal' if idle and selected and not media and not self._uncertain and self._capabilities.get('apply_available') else 'disabled')
        ready=self._inventory_available and self._prepared and self._prepared['until']>time.monotonic()
        self.apply_btn.configure(state='normal' if idle and ready and not media else 'disabled')
        self.start_btn.configure(state='normal' if idle and selected and not media and self._capabilities.get('forwarding_available') else 'disabled')
        self.stop_btn.configure(state='normal' if media else 'disabled')

    def _changed(self,_event=None):
        self._invalidate();self._set_output('Editor changed — previous preview and prepared operation invalidated.')
        self.status.set('Unsaved edits. Nothing was sent or saved.')

    def _target_changed(self,_event=None):
        self._invalidate();self.status.set('Target changed. Prepare again before applying.')

    def _preset(self):
        self._set_profile(default_profile());self.status.set('Preset in editor only; select report3 explicitly for live programming.')

    def _load(self):
        try:
            self._set_profile(load_profile());self.status.set('Local desired profile loaded, not device configuration.')
        except MiniKeyError as exc:self.status.set(str(exc))

    def _save(self):
        try:
            save_profile(self._profile());self.status.set('Local profile saved; device and claims unchanged.')
        except MiniKeyError as exc:self.status.set(str(exc))

    def _preview(self):
        try:
            self._set_output('OFFLINE CANDIDATE — not a write approval\nReport ID is separate from each data prefix.\n\n'+json.dumps(preview(self._profile()),indent=2))
            self.status.set('Offline preview only. Prepare and confirm are separate operations.')
        except MiniKeyError as exc:
            self._set_output('No valid preview.');self.status.set(str(exc))

    def _run(self,kind,fn,*args,**kwargs):
        if self._closed or self._busy:return
        self._busy=True;self._controls()
        events,cancel,revision=self._events,self._cancel,self._revision
        started=time.monotonic()
        # This closure owns only plain data/client methods; never self or Tk.
        def work():
            result=None;error=None
            try:
                if cancel.is_set():return
                result=fn(*args,**kwargs)
            except MiniKeyError as exc:error=str(exc)
            except Exception:error='Operation failed. If Apply was sent, outcome may be unknown; inspect before any new write.'
            events.put_nowait((kind,revision,started,result,error))
        try:threading.Thread(target=work,name='minikey-'+kind,daemon=True).start()
        except RuntimeError:
            self._busy=False;self._controls();self.status.set('Could not start operation; nothing sent.')

    def _inspect(self):
        if self._closed or self._busy or self._hub_changed:return
        if not self._hub:
            self.inventory.set(self._hub_error or 'Hub unset.');return
        try:
            client=self._get_client()
            self._devices={};self._capabilities={};self.target.set('')
            self.target_combo.configure(values=())
            self._invalidate()
            self.inventory.set('Inspecting cached descriptors and operation status…')
            self._run('inspect',client.snapshot)
        except MiniKeyError as exc:self.inventory.set(str(exc))

    def _prepare(self):
        if self._closed or self._busy or self._hub_changed or not self._inventory_available or self._running() or self._uncertain:return
        try:
            target=self._selected();profile=self._profile()
            if profile['variant']!='report3' or profile['layer']!=1:
                raise MiniKeyError('Select report3 and layer 1 for live programming.')
            self._invalidate()
            self.status.set('Preparing: reads configuration descriptor; no mapping writes yet.')
            self._run('prepare',self._get_client().prepare,target,profile)
        except MiniKeyError as exc:self.status.set(str(exc))

    def _apply(self):
        if self._closed or self._busy or self._hub_changed or not self._inventory_available or self._running() or not self._prepared:return
        try:
            prepared=self._prepared
            if (time.monotonic()>=prepared['until'] or self._profile()!=prepared['profile']
                    or self._selected()!=prepared['target']):
                raise MiniKeyError('Proposal changed/expired. Prepare again.')
            changes='\n'.join(f'{label}: {ACTIONS[prepared["profile"]["bindings"][key]]}'
                              for key,label,_ in CONTROLS if prepared['profile']['bindings'][key]!='unchanged')
            text=(f'USB {prepared["target"]["connection_id"]}, layer 1\n\n{changes}\n\n'
                  'This writes persistently. There is NO configuration backup or verified rollback. '
                  'Other assignments are not hardware-qualified; partial saves are possible. '
                  'Closing this window cannot retract an Apply already received by the hub.\n\nApply these exact changes?')
            if not messagebox.askyesno('Confirm persistent MINI programming',text,parent=self.window):return
            if self._closed or self._hub_changed:return
            if (self._prepared is not prepared or time.monotonic()>=prepared['until']
                    or self._profile()!=prepared['profile'] or self._selected()!=prepared['target']):
                raise MiniKeyError('Proposal changed/expired during confirmation. Prepare again.')
            self._prepared=None;self._controls()
            self.status.set('Applying once. Do not disconnect the keyboard; no automatic retry.')
            self._run('apply',self._get_client().apply,prepared['operation'],prepared['profile_sha256'],accept_no_backup=True)
        except MiniKeyError as exc:
            self._prepared=None;self._controls();self.status.set(str(exc))

    def _start_media(self):
        if self._closed or self._busy or self._hub_changed or not self._inventory_available or self._running():return
        try:
            target=self._selected();client=self._get_client()
            self._invalidate();self._media=Receiver(client,target);self._media.start();self._controls()
        except (MiniKeyError,ValueError,RuntimeError) as exc:self.media_status.set(str(exc))

    def _stop_media(self):
        if self._media:self._media.stop()
        self.media_status.set('Stopping media; no automatic reconnect.')

    def _poll(self):
        if self._closed:return
        try:kind,revision,started,result,error=self._events.get_nowait()
        except queue.Empty:pass
        else:
            self._busy=False
            if error:
                if kind=='apply':self._uncertain=True
                (self.inventory if kind=='inspect' else self.status).set(error)
            elif kind=='inspect' and not self._hub_changed and revision==self._revision:
                self._capabilities=result
                self._devices={d['connection_id']:d for d in result['devices']}
                self.target_combo.configure(values=tuple(self._devices))
                self.target.set('')  # Never pick the first/only match automatically.
                last=result.get('last_apply')
                self._uncertain=bool(last and last['state'] in ('preparing','started','uncertain'))
                self.inventory.set(('No MINI found.' if not self._devices else
                    f'{len(self._devices)} MINI device(s). Select a connection explicitly. ')+
                    ('Hub update required for live operations.' if result['schema'] < 2 else
                     'Hub operations disabled; inspection does not enable them.' if not result.get('apply_available') else
                     'Hub operations available; descriptor matching is not a configuration backup.')+
                    (f' Last write: {last["state"]} ({last["completed"]}/{last["total"]} reports).' if last else ''))
            elif kind=='inspect':
                self.inventory.set('Inspection discarded after editor/inventory change. Inspect again when available.')
            elif kind=='prepare' and revision==self._revision:
                self._prepared={**result,'until':started+result['expires_in']}
                self._set_output(json.dumps(result,indent=2))
                self.status.set('Prepared for 60 seconds. Review and explicitly Confirm & apply; no writes yet.')
            elif kind=='apply':
                self._uncertain=result['state'] in ('preparing','started','uncertain')
                self._set_output(json.dumps(result,indent=2))
                self.status.set(f'{result["state"]}: {result["completed"]}/{result["total"]} reports. '
                                'Verify physical behavior; no readback/rollback. Never retry an uncertain result.')
        if self._media:
            state,count=self._media.status();self.media_status.set(f'Media: {state}; {count} taps injected here.')
        self._controls()
        self._after_id=self.window.after(100,self._poll)

    def close(self):
        if self._closed:return
        self._closed=True;self._cancel.set()
        if self._media:self._media.stop()
        if self._after_id is not None:
            try:self.window.after_cancel(self._after_id)
            except tk.TclError:pass
            self._after_id=None
        try:self.window.destroy()
        except tk.TclError:pass


class MiniKeyWindow(MiniKeyEditor):
    """Standalone host for the same editor and guarded lifecycle."""
    def __init__(self, root, hub: str):
        window=tk.Toplevel(root)
        window.title('PortClaim — Mini keyboard mapper')
        window.geometry('940x860');window.minsize(780,760)
        super().__init__(root,hub,window=window)
        window.protocol('WM_DELETE_WINDOW',self.close)
