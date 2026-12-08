"""Explicit, nonblocking hub Bluetooth controls. No I/O until Refresh/Search.

Only Tk's thread accesses widgets. A single bounded worker result queue and a
single in-flight request serialize control and polling. Closing never joins a
worker; server operation expiry remains the fallback for in-flight requests.
"""
from __future__ import annotations

import os
import queue
import secrets
import threading
import time
import tkinter as tk
from tkinter import ttk
import unicodedata

from client.common.bluetooth import (
    BluetoothClient, BluetoothError, hub_origin, validate_answer,
    validate_operation, validate_snapshot,
)

POLL_MS = 75
SNAPSHOT_INTERVAL = 1.0
AUDIO_NOTICE = "Pairing/control only; headset audio from this workstation is not forwarded to the hub yet."
UNKNOWN = ("Command outcome unknown. Refresh before another action; never repeat automatically. "
           "Closing/cancelling does not undo a completed pairing, trust change or removal.")


def _display(value, limit=2048):
    return "".join(c if not unicodedata.category(c).startswith("C") else " " for c in str(value)[:limit])


class BluetoothWindow:
    def __init__(self, root, hub: str):
        self.window = tk.Toplevel(root)
        self.window.title("PortClaim — Hub Bluetooth")
        self.window.geometry("1060x780")
        self.window.minsize(800, 650)
        self._closed = False
        self._session = secrets.token_hex(16)
        self._client = None
        self._hub = None
        self._setup_error = None
        try:
            self._hub = hub_origin(hub)
        except BluetoothError as exc:
            self._setup_error = str(exc)
        self._thread = None
        self._events = queue.Queue(maxsize=1)
        self._completion = None
        self._generation = 0
        self._request_kind = None
        self._snapshot = None
        self._adapters = {}
        self._devices = {}
        self._adapter = None
        self._device = None
        self._operation = None
        self._target = None
        self._confirmation = None
        self._prompt_key = None
        self._answered_prompt = None
        self._ready = False
        self._unknown = False
        self._polling = False
        self._next_snapshot = 0.0
        self._after_id = None
        self.status_var = tk.StringVar(master=self.window, value=self._setup_error or
                                      "Refresh to read hub state. Search explicitly starts a bounded 20-second scan.")
        self.prompt_var = tk.StringVar(master=self.window, value="")
        self.input_var = tk.StringVar(master=self.window, value="")
        self.target_var = tk.StringVar(master=self.window, value="No operation selected.")
        self._build()
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self._controls()
        self._after_id = self.window.after(POLL_MS, self._poll)

    def _build(self):
        host = ttk.Frame(self.window, padding=12)
        host.pack(fill="both", expand=True)
        ttk.Label(host, text="Hub Bluetooth", style="Head.TLabel").pack(anchor="w")
        ttk.Label(host, text="Target (frozen for this window): " + (self._hub or "Invalid Hub origin"),
                  wraplength=980).pack(anchor="w")
        ttk.Label(host, text=AUDIO_NOTICE, wraplength=980).pack(anchor="w", pady=6)
        ttk.Label(host, text="Saved means paired with a verified persistent bond; trust is shown separately. No startup pairing or connection. "
                  "Adapters must be powered on at the hub; this window never toggles power.", wraplength=980).pack(anchor="w")
        bar = ttk.Frame(host)
        bar.pack(fill="x", pady=6)
        self.refresh_btn = ttk.Button(bar, text="Refresh", command=self._refresh)
        self.refresh_btn.pack(side="left")
        self.scan_btn = ttk.Button(bar, text="Search (20s)", command=lambda: self._action("scan"))
        self.scan_btn.pack(side="left", padx=6)
        self.adapters_tree = self._tree(host, ("name", "address", "power", "scan"),
                                         ("Adapter", "Address", "Power", "Discovery"), 3)
        self.adapters_tree.bind("<<TreeviewSelect>>", self._select_adapter)
        self.devices_tree = self._tree(host, ("name", "address", "saved", "trust", "connection", "signal", "battery"),
                                        ("Device", "Address", "Saved (persistent bond)", "Trusted", "Connected", "RSSI", "Battery"), 9)
        self.devices_tree.bind("<<TreeviewSelect>>", self._select_device)
        actions = ttk.Frame(host)
        actions.pack(fill="x", pady=6)
        self.action_buttons = {}
        for action, label in (("pair", "Pair & save"), ("connect", "Connect"),
                              ("disconnect", "Disconnect…"), ("forget", "Forget…")):
            button = ttk.Button(actions, text=label, command=lambda a=action: self._action(a))
            button.pack(side="left", padx=3)
            self.action_buttons[action] = button
        self.cancel_btn = ttk.Button(actions, text="Cancel operation", command=self._cancel)
        self.cancel_btn.pack(side="right")
        ttk.Label(host, textvariable=self.target_var, wraplength=980).pack(anchor="w")
        ttk.Label(host, textvariable=self.status_var, wraplength=980).pack(anchor="w", pady=6)
        ttk.Label(host, textvariable=self.prompt_var, wraplength=980).pack(anchor="w", pady=6)
        answer = ttk.Frame(host)
        answer.pack(fill="x")
        self.input_entry = ttk.Entry(answer, textvariable=self.input_var, width=24, show="*")
        self.input_entry.pack(side="left")
        self.submit_btn = ttk.Button(answer, text="Submit PIN / passkey", command=self._answer)
        self.submit_btn.pack(side="left", padx=6)
        self.yes_btn = ttk.Button(answer, text="Yes", command=lambda: self._respond("yes"))
        self.yes_btn.pack(side="left", padx=6)
        self.no_btn = ttk.Button(answer, text="No", command=lambda: self._respond("no"))
        self.no_btn.pack(side="left")
        ttk.Label(host, text="Pair & save verifies a persistent bond before trust, then attempts connection (up to 90s). "
                  "For paired devices it retries verification/trust without re-pairing. "
                  "Other device actions expire after 20s. Cancel/close cannot reverse completed persistent effects.",
                  wraplength=980).pack(anchor="w", pady=8)

    def _tree(self, parent, columns, headings, height):
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True, pady=4)
        tree = ttk.Treeview(frame, columns=columns, show="headings", selectmode="browse", height=height)
        for column, heading in zip(columns, headings):
            tree.heading(column, text=heading)
            tree.column(column, width=220 if column == "saved" else 180 if column in {"name", "address"} else 90)
        vertical = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        horizontal = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        tree.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        return tree

    def _running(self):
        return self._operation is not None and self._operation["state"] == "running"

    def _locked(self):
        return bool(self._thread or self._running() or self._confirmation or self._unknown)

    def _mutation_allowed(self, action):
        if (self._closed or self._thread or self._confirmation or self._unknown or not self._ready
                or self._running() or not self._snapshot or self._snapshot["busy"]):
            return False
        adapter = self._adapters.get(self._adapter)
        if not adapter or not adapter["powered"]:
            return False
        if action == "scan":
            return True
        device = self._devices.get(self._device)
        if not device or device["adapter"] != self._adapter:
            return False
        return {"pair": not device["paired"] or not device["trusted"], "connect": device["paired"],
                "disconnect": device["connected"], "forget": device["paired"]}.get(action, False)

    def _prompt(self):
        if not self._running():
            return None
        return self._operation["prompt"]

    def _can_answer(self):
        prompt = self._prompt()
        return bool(prompt and not self._thread and not self._unknown and
                    self._answered_prompt != (self._operation["id"], prompt["id"]))

    def _controls(self):
        if self._closed:
            return
        prompt = self._prompt()
        confirm = bool(self._confirmation or (self._can_answer() and prompt["kind"] == "confirm"))
        entry = self._can_answer() and prompt["kind"] in {"pin", "passkey"}
        settings = [(self.refresh_btn, not self._thread and not self._confirmation and self._hub),
                    (self.scan_btn, self._mutation_allowed("scan")),
                    (self.cancel_btn, self._running() and not self._thread and not self._unknown),
                    (self.input_entry, entry), (self.submit_btn, entry),
                    (self.yes_btn, confirm), (self.no_btn, confirm)]
        settings.extend((button, self._mutation_allowed(action)) for action, button in self.action_buttons.items())
        for widget, enabled in settings:
            widget.configure(state="normal" if enabled else "disabled")

    def _select_adapter(self, _event=None):
        if self._closed:
            return
        selected = self.adapters_tree.selection()
        path = selected[0] if selected else None
        if path == self._adapter:
            return
        if self._locked():
            self.adapters_tree.selection_set((self._adapter,) if self._adapter in self._adapters else ())
            return
        self._adapter = path if path in self._adapters else None
        self._device = None
        self._render_devices()
        self._controls()

    def _select_device(self, _event=None):
        if self._closed:
            return
        selected = self.devices_tree.selection()
        path = selected[0] if selected else None
        if path == self._device:
            return
        if self._locked():
            self.devices_tree.selection_set((self._device,) if self._device in self.devices_tree.get_children() else ())
            return
        device = self._devices.get(path)
        self._device = path if device and device["adapter"] == self._adapter else None
        self._controls()

    def _render_devices(self):
        self.devices_tree.delete(*self.devices_tree.get_children())
        for path, device in self._devices.items():
            if device["adapter"] != self._adapter:
                continue
            saved = ("Yes" if device.get("bonded") is True else "Paired; not verified saved") if device["paired"] else "No"
            self.devices_tree.insert("", "end", iid=path, values=(
                _display(device["name"], 512), _display(device["address"], 128),
                saved, "Yes" if device["trusted"] else "No",
                "Yes" if device["connected"] else "No", device["rssi"] if device["rssi"] is not None else "—",
                str(device["battery"]) + "%" if device["battery"] is not None else "—"))
        self.devices_tree.selection_set((self._device,) if self._device in self.devices_tree.get_children() else ())

    def _apply_snapshot(self, snapshot):
        validate_snapshot(snapshot)
        initial = self._snapshot is None
        previous = self._adapters.get(self._adapter)
        adapters = {row["id"]: row for row in snapshot["adapters"]}
        identity_changed = previous is not None and (self._adapter not in adapters or
                           adapters[self._adapter]["address"] != previous["address"])
        if identity_changed:
            self._adapter = self._device = None
        elif initial and len(adapters) == 1:
            self._adapter = next(iter(adapters))
        self._snapshot = snapshot
        self._adapters = adapters
        self._devices = {row["id"]: row for row in snapshot["devices"]}
        if self._device not in self._devices or self._devices[self._device]["adapter"] != self._adapter:
            self._device = None
        self.adapters_tree.delete(*self.adapters_tree.get_children())
        for path, adapter in adapters.items():
            self.adapters_tree.insert("", "end", iid=path, values=(
                _display(adapter["name"], 512), _display(adapter["address"], 128),
                "On" if adapter["powered"] else "Off — enable at hub",
                "Searching" if adapter["discovering"] else "Idle"))
        self.adapters_tree.selection_set((self._adapter,) if self._adapter in adapters else ())
        self._render_devices()
        self._ready = True
        if self._unknown:
            # An explicit Refresh may reconcile an unanswered prompt after a lost
            # POST response. Permit a new *explicit* answer, never resend it here.
            self._answered_prompt = None
        self._unknown = False
        self._set_operation(snapshot["operation"])
        if identity_changed:
            self.status_var.set("Adapter identity changed or disappeared. Select an adapter again; no action was repeated.")
        elif not self._operation:
            self.status_var.set("Hub is busy with another session. Refresh remains available." if snapshot["busy"] else
                                "Select an adapter/device. No scan, pairing or connection starts automatically.")
        if self._adapter in adapters and not adapters[self._adapter]["powered"]:
            self.status_var.set("Selected adapter is powered off. Enable Bluetooth at the hub, then Refresh.")

    def _set_operation(self, operation):
        if operation is not None:
            validate_operation(operation)
        self._operation = operation
        prompt = self._prompt()
        key = (operation["id"], prompt["id"]) if prompt else None
        if key != self._prompt_key:
            self.input_var.set("")
            self._answered_prompt = None
        self._prompt_key = key
        if prompt:
            text = _display(prompt["message"])
            if prompt["kind"] == "display":
                text += "  Code: " + _display(prompt["value"], 256) + " (informational; no answer required)"
            elif prompt["kind"] == "confirm" and "value" in prompt:
                text += "  Confirm code / service: " + _display(prompt["value"], 256)
            elif prompt["kind"] == "pin":
                text += "  Enter 1–16 printable ASCII characters."
            elif prompt["kind"] == "passkey":
                text += "  Enter 1–6 decimal digits."
            self.prompt_var.set(text)
        elif not self._confirmation:
            self.prompt_var.set("")
        if operation:
            self.status_var.set(operation["action"] + " — " + operation["state"] + ": " + _display(operation["message"]))
        if not self._running():
            self._target = None

    def _ensure_client(self):
        if self._client is None:
            if self._hub is None:
                raise BluetoothError(self._setup_error)
            self._client = BluetoothClient(self._hub, os.environ.get("USB_LOOM_TOKEN", "").strip(), self._session)
        return self._client

    def _refresh(self):
        if self._closed or self._thread or self._confirmation:
            return
        try:
            client = self._ensure_client()
        except BluetoothError as exc:
            self.status_var.set(str(exc))
            return
        self._start("snapshot", client.snapshot)

    def _action(self, action):
        if not self._mutation_allowed(action):
            return
        adapter = self._adapters[self._adapter]
        body = {"adapter": self._adapter, "adapter_address": adapter["address"]}
        device = None
        if action != "scan":
            body["device"] = self._device
            device = self._devices[self._device]
        label = _display(adapter["name"], 512) + " [" + _display(adapter["address"], 128) + "]"
        if device:
            label += " / " + _display(device["name"], 512) + " [" + _display(device["address"], 128) + "]"
        self._target = (self._adapter, self._device if device else None)
        self.target_var.set("Operation target: " + label)
        if action in {"disconnect", "forget"}:
            self._confirmation = (action, body)
            self.prompt_var.set(("Forget this paired device? Pairing keys/trust will be removed. " if action == "forget" else
                                 "Disconnect this device? ") + label +
                                ". Hub input may be interrupted. This cannot be undone by Cancel. Choose Yes or No.")
            self._controls()
        else:
            self._send_action(action, body)

    def _respond(self, response):
        if self._closed or self._thread:
            return
        if self._confirmation:
            action, body = self._confirmation
            self._confirmation = None
            self.prompt_var.set("")
            if response == "yes":
                # Target fields were pinned from the displayed row before confirmation.
                self._send_action(action, body)
            else:
                self._target = None
                self.status_var.set("No action sent.")
                self._controls()
        else:
            self._answer(response)

    def _answer(self, response=None):
        if self._closed or not self._can_answer():
            return
        prompt = self._prompt()
        response = self.input_var.get() if response is None else response
        if not validate_answer(prompt["kind"], response):
            self.status_var.set("Invalid answer. Confirm uses Yes/No; PIN is 1–16 printable ASCII characters; passkey is 1–6 digits.")
            return
        self._answered_prompt = (self._operation["id"], prompt["id"])
        self.input_var.set("")
        self._send_action("answer", {"operation": self._operation["id"], "prompt": prompt["id"], "response": response})

    def _cancel(self):
        if self._closed or self._thread or self._unknown or not self._running():
            return
        self._send_action("cancel", {"operation": self._operation["id"]})

    def _send_action(self, action, body):
        client = self._client
        if self._closed or self._thread or client is None:
            return
        self._ready = False
        self._start("action", lambda: client.action(action, **body))

    def _start(self, kind, work):
        if self._closed or self._thread:
            return False
        self._generation += 1
        generation, events = self._generation, self._events
        self._request_kind = kind
        self._completion = None
        self.status_var.set("Refreshing hub Bluetooth…" if kind == "snapshot" else "Sending explicit Bluetooth action…")

        def run():
            try:
                result = (generation, True, work())
            except Exception as exc:
                # No raw urllib, OS or unexpected exception text reaches Tk/logs.
                message = str(exc) if isinstance(exc, BluetoothError) else "Bluetooth request failed. Check the hub and Refresh."
                result = (generation, False, message)
            try:
                events.put_nowait(result)
            except queue.Full:
                pass  # At most one worker; stale injected/late completions cannot block shutdown.

        self._thread = threading.Thread(target=run, name="bluetooth-ui", daemon=True)
        try:
            self._thread.start()
        except RuntimeError:
            self._thread = None
            self._request_kind = None
            self._ready = False
            self._polling = False
            self.status_var.set("Could not start Bluetooth worker. No request sent; Refresh before retrying.")
            self._controls()
            return False
        self._controls()
        return True

    def _poll(self):
        self._after_id = None
        if self._closed:
            return
        try:
            result = self._events.get_nowait()
        except queue.Empty:
            result = None
        if result is not None and result[0] == self._generation:
            self._completion = result
        # A delivered result alone does not establish worker exit.
        if self._completion is not None and self._thread is not None and not self._thread.is_alive():
            _, success, value = self._completion
            kind = self._request_kind
            self._completion = self._thread = self._request_kind = None
            if success:
                try:
                    if kind == "snapshot":
                        self._apply_snapshot(value)
                    else:
                        self._set_operation(validate_operation(value))
                    self._polling = True
                    self._next_snapshot = time.monotonic() + SNAPSHOT_INTERVAL
                except (BluetoothError, ValueError, TypeError, KeyError):
                    success = False
                    value = "Invalid Bluetooth response. Refresh before retrying."
            if not success:
                self._ready = False
                self._polling = False
                if kind == "action":
                    self._unknown = True
                    self.status_var.set(UNKNOWN + " " + value)
                else:
                    self.status_var.set((UNKNOWN + " " if self._unknown else "") + value)
            self._controls()
        if (self._polling and not self._thread and not self._confirmation and not self._unknown
                and time.monotonic() >= self._next_snapshot):
            self._refresh()
        if not self._closed:
            self._after_id = self.window.after(POLL_MS, self._poll)

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._generation += 1
        self._polling = False
        # Best effort only for our known operation and only with no network worker.
        # Never wait on Tk; a request currently in flight is left to server expiry.
        if self._thread is None and self._client is not None and self._running() and not self._unknown:
            client, operation = self._client, self._operation["id"]

            def cancel():
                try:
                    client.action("cancel", operation=operation)
                except Exception:
                    pass  # No success claim; bounded server expiry is the fallback.

            try:
                threading.Thread(target=cancel, name="bluetooth-close", daemon=True).start()
            except RuntimeError:
                pass
        try:
            self.input_var.set("")
        except tk.TclError:
            pass  # Parent/interpreter teardown must not skip remaining cleanup.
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
