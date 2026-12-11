#!/usr/bin/env python3
"""PortClaim Receiver — claim bar + device controls.

Drivers and capture live on the hub. This window claims a device and injects
on the local OS. SidestickBridge stays the T.A320 ViGEm map.
"""

from __future__ import annotations

import os
import socket
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

from client import claim, mic_sink, trackpad_sink, xbox_sink, platforms
from client.common import trackpad_config
from client.legacy_ui import LegacyControlsMixin

BG = "#181a1e"
PANEL = "#1c1e24"
FG = "#e6e6e6"
MUTED = "#b4d2ff"
ACCENT = "#385a82"
ROW = "#24262e"

SUPPORTED = (
    ("ta320", "T.A320 Copilot"),
    ("xboxelite", "Xbox Elite"),
    ("magictrackpad", "Magic Trackpad"),
    ("mic", "Microphone"),
    ("webcam", "Webcam"),
    ("minikey", "MINI keyboard"),
    ("control_surface", "StreamDock / AJAZZ"),
)


def device_controls(payload: dict | None) -> tuple[list[str], dict]:
    """Describe inventory, not compatibility or permission to activate a device."""
    online = isinstance(payload, dict)
    payload = payload if online else {}
    devices = payload.get("devices") or []
    present = {name for row in devices for name in row.get("adapters") or []}
    surface_inventory_failed = any(row.get("kind") == "control-surface" and row.get("available") is False
                                   for row in devices)
    mini_present = any(str(row.get("vid", "")).lower() == "1189" and
                       str(row.get("pid", "")).lower() == "8890" for row in devices)
    capabilities = payload.get("capabilities")
    mini = capabilities.get("minikey") if isinstance(capabilities, dict) else None
    mini = mini if isinstance(mini, dict) else {}
    surface = capabilities.get("control_surface") if isinstance(capabilities, dict) else None
    surface = surface if isinstance(surface, dict) else {}
    routes = payload.get("routes") or {}
    labels, meta = [], {}
    for adapter, title in SUPPORTED:
        on_hub = (mini_present if adapter == "minikey" else adapter in present) if online else None
        if adapter == "control_surface" and surface_inventory_failed:
            on_hub = None
        claimed = adapter in routes if adapter not in {"minikey", "control_surface"} else False
        if not online:
            suffix = "unknown — hub offline"
        elif adapter == "minikey":
            if type(mini.get("schema")) is not int or mini["schema"] < 2:
                availability = "hub update required"
            elif mini.get("enabled") is False:
                availability = "disabled on hub"
            elif mini.get("enabled") is True:
                availability = "inspect to use"
            else:
                availability = "hub capability unknown"
            suffix = ("present" if on_hub else "not on hub") + " — " + availability
        elif adapter == "control_surface":
            if type(surface.get("schema")) is not int or surface["schema"] != 1:
                availability = "hub update required"
            elif surface.get("qualification_required") is True:
                availability = "connection unavailable"
            elif surface.get("enabled") is True and surface.get("qualification_required") is False:
                availability = "preview" if surface.get("preview") is True else "ready"
            else:
                availability = "unavailable on hub"
            presence = ("inventory unavailable" if surface_inventory_failed else
                        "candidate present" if on_hub else "no recognized candidate")
            suffix = presence + " — " + availability
        elif on_hub:
            suffix = "claimed" if claimed else "not claimed"
        else:
            suffix = "claimed — not on hub" if claimed else "not on hub"
        label = f"{title}  ({suffix})"
        labels.append(label)
        meta[label] = {"adapter": adapter, "claimed": claimed, "present": on_hub,
                       "online": online, "status": suffix,
                       "available": bool(online and on_hub and type(mini.get("schema")) is int
                                         and mini["schema"] >= 2 and mini.get("enabled") is True)
                                    if adapter == "minikey" else
                                    bool(online and on_hub and type(surface.get("schema")) is int
                                         and surface["schema"] == 1 and surface.get("enabled") is True
                                         and surface.get("qualification_required") is False)
                                    if adapter == "control_surface" else bool(online and on_hub)}
    return labels, meta

class ReceiverApp(LegacyControlsMixin):
    def __init__(self, hub: str, dest_host: str, client_id: str, start_hidden: bool = False) -> None:
        self.hub = hub
        self.dest_host = dest_host
        self.client_id = client_id
        self.cfg = trackpad_config.load()
        self._busy = False
        self._last_devices: list[dict] = []
        self.desktop = None
        self.camera = None  # Created only by an explicit camera Start action.
        self.storage_window = None  # No storage connection/mount on receiver startup.
        self.bluetooth_window = None  # Explicit hub control window; never startup scanning/pairing.
        self.minikey_window = None  # Optional standalone host; no startup operation.
        self.minikey_editor = None  # Embedded editor is built lazily, without I/O.
        self._minikey_opened = False
        self.surface_editor = None
        self._surface_opened = False
        platforms.desktop_backend().prepare_app()
        self.root = tk.Tk()
        self.root.title("PortClaim")
        self.root.configure(bg=BG)
        self.root.minsize(720, 720)
        self.root.geometry("780x820")
        self._build_style()
        self._build()
        self.desktop = platforms.desktop_backend().Controller(self.root, start_hidden)
        self._ensure_sinks()
        self.media_controls = self.media_server = None
        if platforms.name() == 'linux':
            self._init_media_controls()
        if not self._hidden:
            self._refresh_devices()
        self.root.after(2000, self._tick)


    def _init_media_controls(self):
        from client.linux.media_controls import Controls
        from client.linux.media_ipc import Server
        self.media_controls = Controls(camera_factory=platforms.camera_backend().Controller,
                                       token=claim._token, on_camera=lambda value: setattr(self, 'camera', value))
        self._sync_media_configuration()
        self.media_server = Server(self.media_controls.handle)
        try:
            self.media_server.start()
            self.media_controls.start()
        except Exception:
            # Optional action IPC must not disrupt existing receiver routes.
            self.media_server.close()
            self.media_controls.close()
            self.media_server = self.media_controls = None
            print('PortClaim media actions unavailable; another receiver may own the local endpoint.', file=sys.stderr)

    def _sync_media_configuration(self):
        self._set_media_configuration()
        if getattr(self, 'media_controls', None) is not None:
            self.root.after(100, self._sync_media_configuration)

    def _set_media_configuration(self):
        controls = getattr(self, 'media_controls', None)
        if controls is None:
            return
        hub = self.hub_var.get().strip()
        if hub and not hub.startswith('http'):
            hub = f'http://{hub}:27180'
        try:
            width, height = map(int, self.camera_mode_var.get().split('x'))
            controls.configure(hub, self._dest_host(), self.client_id, width, height)
        except (ValueError, TypeError):
            controls.configure('', '', self.client_id)

    @property
    def _hidden(self):
        return bool(self.desktop is not None and self.desktop._hidden)

    def _hide_window(self):
        if self.desktop is not None:
            self.desktop._hide_window()

    def _show_window(self):
        if self.desktop is not None:
            self.desktop._show_window()

    def _open_storage(self) -> None:
        from client.storage_ui import StorageWindow
        current = getattr(self, "storage_window", None)
        if current is not None and current.window.winfo_exists():
            current.window.deiconify()
            current.window.lift()
        else:
            self.storage_window = StorageWindow(self.root)

    def _open_bluetooth(self) -> None:
        from client.bluetooth_ui import BluetoothWindow
        hub = self.hub_var.get().strip()
        current = getattr(self, "bluetooth_window", None)
        if current is not None and current.window.winfo_exists():
            if hub != self._bluetooth_hub:
                messagebox.showwarning("Bluetooth hub changed", "Close the current Bluetooth window before opening a different hub.", parent=self.root)
            current.window.deiconify()
            current.window.lift()
        else:
            self.bluetooth_window = BluetoothWindow(self.root, hub)
            self._bluetooth_hub = hub

    def _open_minikey(self) -> None:
        from client.minikey_ui import MiniKeyWindow
        hub = self.hub_var.get().strip()
        current = getattr(self, "minikey_window", None)
        if current is not None and current.window.winfo_exists():
            if hub != self._minikey_hub:
                messagebox.showwarning("Mini-keyboard hub changed", "Close the current mapper before opening a different hub.", parent=self.root)
            current.window.deiconify()
            current.window.lift()
        else:
            self.minikey_window = MiniKeyWindow(self.root, hub)
            self._minikey_hub = hub

    def _build_style(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TFrame", background=BG)
        style.configure("Panel.TFrame", background=PANEL)
        style.configure("TLabel", background=BG, foreground=FG, font=("Segoe UI", 10))
        style.configure("Muted.TLabel", background=BG, foreground=MUTED, font=("Segoe UI", 9))
        style.configure("Head.TLabel", background=BG, foreground=FG, font=("Segoe UI", 14, "bold"))
        style.configure("Group.TLabel", background=PANEL, foreground=MUTED, font=("Segoe UI", 9, "bold"))
        style.configure("Panel.TLabel", background=PANEL, foreground=FG, font=("Segoe UI", 10))
        style.configure("TButton", background=ACCENT, foreground="white", font=("Segoe UI", 10))
        style.configure("TCheckbutton", background=PANEL, foreground=FG, font=("Segoe UI", 10))
        style.configure("TRadiobutton", background=PANEL, foreground=FG, font=("Segoe UI", 10))
        style.configure("TCombobox", fieldbackground=ROW, background=ROW, foreground=FG)
        # Clam's readonly state otherwise overrides the dark field with light
        # grey while retaining our light text, making every selection unreadable.
        style.map("TCombobox", fieldbackground=[("disabled", PANEL), ("readonly", ROW)],
                  foreground=[("disabled", MUTED), ("readonly", FG)],
                  selectbackground=[("readonly", ACCENT)], selectforeground=[("readonly", FG)])
        self.root.option_add("*TCombobox*Listbox.background", ROW)
        self.root.option_add("*TCombobox*Listbox.foreground", FG)
        self.root.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
        self.root.option_add("*TCombobox*Listbox.selectForeground", FG)
        style.configure("Horizontal.TScale", background=PANEL)

    def _build(self) -> None:
        pad = {"padx": 16, "pady": 6}
        top = ttk.Frame(self.root)
        top.pack(fill="x", **pad)
        tools = ttk.Frame(self.root)
        tools.pack(fill="x", padx=16, pady=4)
        ttk.Button(tools, text="Storage (read-only)", command=self._open_storage).pack(side="left", padx=(0, 8))
        ttk.Button(tools, text="Hub Bluetooth", command=self._open_bluetooth).pack(side="left", padx=8)
        self.minikey_quick_stop = ttk.Button(tools, text="Stop deck input", command=self._stop_deck_input, state="disabled")
        self.minikey_quick_stop.pack(side="left", padx=8)
        if sys.platform == "linux":
            ttk.Button(tools, text="Hide to tray", command=self._hide_window).pack(side="right")
            # Local stop must remain reachable even when hub inventory is offline.
            self.camera_quick_stop = ttk.Button(tools, text="Stop camera", command=self._stop_camera, state="disabled")
            self.camera_quick_stop.pack(side="right", padx=8)
        ttk.Label(top, text="PortClaim", style="Head.TLabel").pack(anchor="w")
        ttk.Label(
            top,
            text="Claim a hub device here. Drivers live on the hub; this window injects.",
            style="Muted.TLabel",
        ).pack(anchor="w")

        bar = ttk.Frame(self.root)
        bar.pack(fill="x", padx=16, pady=8)
        ttk.Label(bar, text="Hub").grid(row=0, column=0, sticky="w")
        self.hub_var = tk.StringVar(value=self.hub)
        self.hub_var.trace_add("write", self._minikey_hub_changed)
        self.hub_var.trace_add("write", self._surface_hub_changed)
        ttk.Entry(bar, textvariable=self.hub_var, width=36).grid(row=0, column=1, sticky="ew", padx=8)
        ttk.Label(bar, text="Dest").grid(row=0, column=2, sticky="w")
        self.dest_var = tk.StringVar(value=self.dest_host)
        ttk.Entry(bar, textvariable=self.dest_var, width=16).grid(row=0, column=3, sticky="ew", padx=8)
        self.connect_btn = ttk.Button(bar, text="Toggle input routes", command=self._toggle_connect)
        self.connect_btn.grid(row=0, column=4, padx=8)
        bar.columnconfigure(1, weight=1)

        ttk.Label(self.root, text="Device controls", style="Head.TLabel").pack(anchor="w", padx=16, pady=(8, 0))
        map_row = ttk.Frame(self.root)
        map_row.pack(fill="x", padx=16, pady=4)
        ttk.Label(map_row, text="Device", style="Muted.TLabel").pack(side="left", padx=(0, 8))
        self.device_var = tk.StringVar()
        self.device_combo = ttk.Combobox(map_row, textvariable=self.device_var, state="readonly", width=36)
        self.device_combo.pack(side="left", fill="x", expand=True)
        self.device_combo.bind("<<ComboboxSelected>>", lambda _e: self._show_pane())
        self.claim_btn = ttk.Button(map_row, text="Claim", command=self._claim_selected)
        self.claim_btn.pack(side="left", padx=8)

        self.pane_host = ttk.Frame(self.root)
        self.pane_host.pack(fill="both", expand=True, padx=16, pady=8)
        self.panes: dict[str, ttk.Frame] = {}
        self._build_ta320_pane()
        self._build_xbox_pane()
        self._build_trackpad_pane()
        self._build_mic_pane()
        self._build_webcam_pane()
        self._build_minikey_pane()
        self._build_surface_pane()

        self.status = ttk.Label(self.root, text="Idle.", style="Muted.TLabel")
        self.status.pack(fill="x", padx=16, pady=(0, 12))

    def _minikey_current_hub(self) -> str:
        hub = self.hub_var.get().strip()
        return f"http://{hub}:27180" if hub and not hub.startswith("http") else hub

    def _minikey_hub_changed(self, *_args) -> None:
        editor = getattr(self, "minikey_editor", None)
        if editor is not None:
            editor.set_receiver_hub(self._minikey_current_hub())
            self._update_minikey_inventory()

    def _build_minikey_pane(self) -> None:
        pane = ttk.Frame(self.pane_host)
        self.panes["minikey"] = pane
        self.minikey_inventory = ttk.Label(pane, style="Muted.TLabel", wraplength=660)
        self.minikey_inventory.pack(anchor="w", pady=4)
        actions = ttk.Frame(pane)
        actions.pack(fill="x")
        self.minikey_open = ttk.Button(actions, text="Open editor for current hub", command=self._open_minikey_editor)
        self.minikey_open.pack(side="left")
        self.minikey_close = ttk.Button(actions, text="Close editor / stop media", command=self._close_minikey_editor, state="disabled")
        self.minikey_close.pack(side="left", padx=8)
        # Keep lifecycle buttons outside the scroll area at smaller window sizes.
        viewport = ttk.Frame(pane)
        viewport.pack(fill="both", expand=True, pady=4)
        canvas = tk.Canvas(viewport, highlightthickness=0, bg=BG)
        scroll = ttk.Scrollbar(viewport, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        self.minikey_host = ttk.Frame(canvas)
        item = canvas.create_window((0, 0), window=self.minikey_host, anchor="nw")
        self.minikey_host.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(item, width=e.width))

    def _open_minikey_editor(self) -> None:
        from client.minikey_ui import MiniKeyEditor
        if self.minikey_editor is not None:
            self._minikey_hub_changed()
            return
        self.minikey_editor = MiniKeyEditor(self.minikey_host, self._minikey_current_hub())
        self.minikey_editor.window.pack(fill="both", expand=True)
        self._update_minikey_inventory()
        self._minikey_opened = True
        self.minikey_open.configure(state="disabled")
        self.minikey_close.configure(state="normal")
        self.minikey_quick_stop.configure(state="normal")

    def _update_minikey_inventory(self) -> None:
        meta = next((value for value in getattr(self, "_device_meta", {}).values()
                     if value["adapter"] == "minikey"), {})
        changed = getattr(self.minikey_editor, "_hub_changed", False) is True
        self.minikey_inventory.configure(text=(
            "Hub changed: editor is frozen. Close/reopen for the current hub; Stop still works. " if changed else "") +
            "MINI: " + meta.get("status", "unknown — hub offline") +
            ". Inventory is not descriptor compatibility. Inspect and select a target explicitly.")
        if self.minikey_editor is not None:
            self.minikey_editor.set_inventory_available(meta.get("available", False))

    def _close_minikey_editor(self) -> None:
        if self.minikey_editor is not None:
            self.minikey_editor.close()
            self.minikey_editor = None
        self.minikey_open.configure(state="normal")
        self.minikey_close.configure(state="disabled")
        self._update_deck_stop()

    def _stop_minikey_media(self) -> None:
        if self.minikey_editor is not None:
            self.minikey_editor._stop_media()

    def _surface_hub_changed(self, *_args) -> None:
        editor = getattr(self, "surface_editor", None)
        if editor is not None:
            editor.set_receiver_hub(self._minikey_current_hub())

    def _build_surface_pane(self) -> None:
        pane = ttk.Frame(self.pane_host)
        self.panes["control_surface"] = pane
        self.surface_host = ttk.Frame(pane)
        self.surface_host.pack(fill="both", expand=True)

    def _open_surface_editor(self) -> None:
        from client.surface_connection_ui import SurfaceConnection
        if getattr(self, "surface_editor", None) is not None:
            self._surface_hub_changed()
            return
        self.surface_editor = SurfaceConnection(self.surface_host, self._minikey_current_hub())
        self.surface_editor.window.pack(fill="both", expand=True)
        self._surface_opened = True
        self._update_deck_stop()
        # The broad inventory is advisory, not the connection's lifetime owner.
        # Connect performs fresh exact-target checks; the relay supervises liveness.

    def _close_surface_editor(self) -> None:
        if getattr(self, "surface_editor", None) is not None:
            self.surface_editor.close()
            self.surface_editor = None
        self._surface_opened = False
        self._update_deck_stop()

    def _stop_surface(self) -> None:
        if getattr(self, "surface_editor", None) is not None:
            self.surface_editor.stop()

    def _stop_deck_input(self) -> None:
        failed = False
        for stop in (self._stop_minikey_media, self._stop_surface):
            try:
                stop()
            except Exception:
                failed = True  # One editor must not prevent the other's Stop.
        if failed:
            message = "Deck Stop incomplete; inspect each editor's cleanup status."
            if getattr(self, "status", None) is not None:
                self.status.configure(text=message)
            else:
                print(message, file=sys.stderr)

    def _update_deck_stop(self) -> None:
        opened = any(getattr(self, name, None) is not None for name in ("minikey_editor", "surface_editor"))
        self.minikey_quick_stop.configure(state="normal" if opened else "disabled")

    def _group(self, parent: ttk.Frame, title: str) -> ttk.Frame:
        box = ttk.Frame(parent, style="Panel.TFrame")
        box.pack(fill="x", pady=8)
        ttk.Label(box, text=title.upper(), style="Group.TLabel").pack(anchor="w", padx=12, pady=(10, 4))
        inner = ttk.Frame(box, style="Panel.TFrame")
        inner.pack(fill="x", padx=12, pady=(0, 12))
        return inner

    def _build_ta320_pane(self) -> None:
        pane = ttk.Frame(self.pane_host)
        self.panes["ta320"] = pane
        box = self._group(pane, "T.A320 Copilot")
        ttk.Label(
            box,
            text=(
                "SidestickBridge is Windows-only. This pane still claims ta320 on the hub. Map the stick on a Windows Receiver, or add a later uinput X360 sidecar."
                if sys.platform != "win32"
                else "Xbox mapping stays in SidestickBridge. This pane only claims the stick and opens that map."
            ),
            style="Panel.TLabel",
            wraplength=680,
        ).pack(anchor="w", pady=4)
        self.ta320_status = ttk.Label(box, text=self._claim_dest_text(27182), style="Panel.TLabel")
        self.ta320_status.pack(anchor="w", pady=4)
        ttk.Button(box, text="Open SidestickBridge mapping", command=self._open_sidestick).pack(anchor="w", pady=8)

    def _build_xbox_pane(self) -> None:
        pane = ttk.Frame(self.pane_host)
        self.panes["xboxelite"] = pane
        box = self._group(pane, "Xbox Elite")
        ttk.Label(
            box,
            text="Microsoft pad on the hub (xpad). This Receiver injects an Xbox 360 controller on UDP :27185 (uinput on Linux, ViGEm on Windows). Unchanged reports do not cause repeated device writes. SidestickBridge stays the separate T.A320 map.",
            style="Panel.TLabel",
            wraplength=680,
        ).pack(anchor="w", pady=4)
        self.xbox_status = ttk.Label(box, text=self._claim_dest_text(27185), style="Panel.TLabel")
        self.xbox_status.pack(anchor="w", pady=4)
        self.xbox_frames = ttk.Label(box, text="XB10 idle", style="Panel.TLabel")
        self.xbox_frames.pack(anchor="w", pady=2)

    def _build_mic_pane(self) -> None:
        pane = ttk.Frame(self.pane_host)
        self.panes["mic"] = pane
        box = self._group(pane, "USB microphone")
        ttk.Label(
            box,
            text=(
                "The hub captures the USB condenser (AU10). This Receiver passes native-rate PCM to PipeWire PortClaim Mic. Handy records portclaim_mic.monitor; use app-specific routing rather than changing the desktop's default microphone."
                if sys.platform != "win32"
                else "The hub captures the USB condenser (AU10). This Receiver injects PCM into CABLE Input (VB-CABLE). Handy records CABLE Output — not Steam Streaming Microphone, and not a Bluetooth hands-free mic."
            ),
            style="Panel.TLabel",
            wraplength=680,
        ).pack(anchor="w", pady=4)
        self.mic_source = ttk.Label(box, text="Hub source: (poll the fabric)", style="Panel.TLabel")
        self.mic_source.pack(anchor="w", pady=2)
        self.mic_dest = ttk.Label(box, text=self._claim_dest_text(27183), style="Panel.TLabel")
        self.mic_dest.pack(anchor="w", pady=2)
        self.mic_inject = ttk.Label(box, text="Inject into: (sink not started)", style="Panel.TLabel")
        self.mic_inject.pack(anchor="w", pady=2)
        self.mic_frames = ttk.Label(box, text="AU10 idle", style="Panel.TLabel")
        self.mic_frames.pack(anchor="w", pady=2)
        self.mic_level = ttk.Label(box, text="Level: —", style="Panel.TLabel")
        self.mic_level.pack(anchor="w", pady=2)
        self.monitor_var = tk.BooleanVar(value=False)
        if sys.platform == "win32":
            ttk.Checkbutton(
                box,
                text="Hear the stream on these speakers (howls if the condenser is in the same room)",
                variable=self.monitor_var,
                command=self._on_monitor,
            ).pack(anchor="w", pady=6)
        ttk.Label(
            box,
            text=(
                "Handy (AUR) records portclaim_mic.monitor. Bind Hyprland to handy --toggle-transcription. If Handy lists only Default, configure its own ALSA/Pulse input routing. The receiver does not implement Linux speaker monitoring."
                if sys.platform != "win32"
                else "Handy records CABLE Output (VB-Audio Virtual Cable). Hold Ctrl+Space for the whole sentence. Turn Handy VAD off for the first proof. Leave monitor off — speakers into that dock mic howl."
            ),
            style="Panel.TLabel",
            wraplength=680,
        ).pack(anchor="w", pady=8)

    def _build_webcam_pane(self) -> None:
        pane = ttk.Frame(self.pane_host)
        self.panes["webcam"] = pane
        box = self._group(pane, "Webcam — video only")
        supported = platforms.name() == "linux"
        text = (
            "Start explicitly to claim the USB camera. MJPEG is decoded locally into PortClaim Camera. "
            "Connect does not start it. Hiding this window keeps an explicitly started camera live. "
            "Stop or Quit releases it. No recording and no microphone changes. "
            "Provision the loopback output first; see docs/webcam.md."
            if supported else
            "Webcam receiving is currently Linux-only. Windows virtual-camera injection is not implemented; "
            "existing Windows input/audio remain available. No camera will be claimed here."
        )
        ttk.Label(box, text=text, style="Panel.TLabel", wraplength=680).pack(anchor="w", pady=8)
        self.camera_mode_var = tk.StringVar(value="1280x720")
        self.camera_mode_combo = ttk.Combobox(box, textvariable=self.camera_mode_var,
                                              state="readonly" if supported else "disabled", width=20,
                                              values=("640x480", "1280x720", "1920x1080"))
        self.camera_mode_combo.pack(anchor="w")
        ttk.Label(box, text="30 fps requested; unsupported camera modes fail rather than silently change.",
                  style="Panel.TLabel", wraplength=680).pack(anchor="w", pady=4)
        self.camera_start = ttk.Button(box, text="Start & claim camera", command=self._start_camera,
                                       state="normal" if supported else "disabled")
        self.camera_start.pack(anchor="w", pady=4)
        self.camera_stop = ttk.Button(box, text="Stop camera", command=self._stop_camera, state="disabled")
        self.camera_stop.pack(anchor="w", pady=4)
        self.camera_status = ttk.Label(box, text="Camera off — explicit activation only.", style="Panel.TLabel",
                                        wraplength=680)
        self.camera_status.pack(anchor="w", pady=8)

    def _start_camera(self) -> None:
        controls = getattr(self, 'media_controls', None)
        if controls is not None:
            self._set_media_configuration()
            accepted = controls.action('camera', 'start')['accepted']
            self.camera_status.configure(text='Camera starting…' if accepted else 'Camera action unavailable; wait for confirmed status.')
            return
        backend = platforms.camera_backend()
        if backend is None:
            self.status.configure(text="Webcam receiving is Linux-only; nothing claimed.")
            return
        hub = self.hub_var.get().strip()
        if hub and not hub.startswith("http"):
            hub = f"http://{hub}:27180"
        try:
            width, height = (int(value) for value in self.camera_mode_var.get().split("x"))
            if self.camera is None:
                self.camera = backend.Controller()
            self.camera.start(hub, claim._token(), self.client_id, backend.Mode(width, height, 30))
        except (Exception, SystemExit) as exc:
            self.camera_status.configure(text=str(exc) or type(exc).__name__)
            return
        self._camera_status_tick()

    def _stop_camera(self) -> None:
        controls = getattr(self, 'media_controls', None)
        if controls is not None:
            controls.action('camera', 'stop')
        elif self.camera is not None:
            self.camera.stop()
        self._camera_status_tick()

    def _camera_status_tick(self) -> None:
        camera = getattr(self, "camera", None)
        if camera is None:
            return
        state = camera.snapshot()
        detail = state["error"] or f"{state['frames']} frames written to PortClaim Camera"
        if state["last_frame"] and time.monotonic() - state["last_frame"] > 1:
            detail += " — stale; output timeout armed"
        self.camera_status.configure(text=f"Camera {state['state']}: {detail}")
        self.camera_start.configure(state="disabled" if state["busy"] else "normal")
        self.camera_stop.configure(state="normal" if state["busy"] else "disabled")
        if getattr(self, "camera_quick_stop", None) is not None:
            self.camera_quick_stop.configure(state="normal" if state["busy"] else "disabled")
        if getattr(self, "camera_mode_combo", None) is not None:
            self.camera_mode_combo.configure(state="disabled" if state["busy"] else "readonly")

    def _build_trackpad_pane(self) -> None:
        pane = ttk.Frame(self.pane_host)
        self.panes["magictrackpad"] = pane
        if platforms.native_backend():
            from client.linux.panel import build_trackpad_panel
            build_trackpad_panel(self, pane)
        else:
            self._build_legacy_trackpad_controls(pane)


    def _on_monitor(self) -> None:
        mic_sink.MONITOR["enabled"] = bool(self.monitor_var.get())

    def _inventory(self) -> tuple[list[str], dict]:
        hub = self.hub_var.get().strip()
        if hub and not hub.startswith("http"):
            hub = f"http://{hub}:27180"
        try:
            payload = claim.request(hub, "GET", "/v1/devices")
            controls = device_controls(payload)
            self._last_devices = (payload.get("devices") or []) if isinstance(payload, dict) else []
            return controls
        except (Exception, SystemExit):
            self._last_devices = []
            return device_controls(None)

    def _refresh_devices(self) -> None:
        selected = self._selected_adapter()
        labels, meta = self._inventory()
        self._device_meta = meta
        if hasattr(self, "minikey_inventory"):
            self._update_minikey_inventory()
        current = self.device_var.get()
        self.device_combo["values"] = labels
        if labels and current not in labels:
            prefer = next((label for label in labels if meta[label]["adapter"] == selected),
                          next((label for label in labels if "Magic Trackpad" in label), labels[0]))
            self.device_var.set(prefer)
        self._show_pane()

    def _dest_host(self) -> str:
        return self.dest_var.get().strip() if hasattr(self, "dest_var") else (self.dest_host or "")

    def _claim_dest_text(self, port: int, extra: str = "") -> str:
        dest = self._dest_host()
        if not dest:
            return "Claim dest (set Dest)"
        suffix = f"    {extra}" if extra else ""
        return f"Claim dest {dest}:{port}{suffix}"

    def _selected_adapter(self) -> str | None:
        meta = getattr(self, "_device_meta", {}).get(self.device_var.get())
        if not meta:
            return None
        return str(meta["adapter"])

    def _show_pane(self) -> None:
        adapter = self._selected_adapter()
        for name, pane in self.panes.items():
            pane.pack_forget()
        if adapter in self.panes:
            self.panes[adapter].pack(fill="both", expand=True)
        meta = getattr(self, "_device_meta", {}).get(self.device_var.get()) or {}
        if adapter == "minikey" and not self._minikey_opened:
            self._open_minikey_editor()
        if adapter == "control_surface" and not getattr(self, "_surface_opened", False):
            self._open_surface_editor()
        if adapter in {"minikey", "webcam", "control_surface"}:
            self.claim_btn.pack_forget()  # These panes own explicit, non-UDP activation.
        else:
            self.claim_btn.pack(side="left", padx=8)
        self.claim_btn.configure(state=("normal" if meta.get("present") and not meta.get("claimed")
                                        and adapter in claim.CONNECT else "disabled"))

    def _route_change(self, adapter, mode, hub, dest):
        if mode == 'start':
            operation = lambda: claim._register_and_claim(
                hub, self.client_id, adapter, f'{dest}:{claim.DEFAULT_PORTS[adapter]}')
        else:
            operation = lambda: claim.request(hub, 'POST', f'/v1/devices/{adapter}/release', {})
        controls = getattr(self, 'media_controls', None)
        if adapter == 'mic' and controls is not None:
            return controls.legacy_microphone(mode, operation, hub, dest)
        return operation()

    def _toggle_connect(self) -> None:
        if self._busy:
            return
        hub = self.hub_var.get().strip()
        if not hub:
            self.status.configure(text="set Hub")
            return
        if hub and not hub.startswith("http"):
            hub = f"http://{hub}:27180"
        dest = self._dest_host()
        if not dest:
            self.status.configure(text="set Dest")
            return
        self._set_media_configuration()
        self._busy = True

        def work() -> None:
            try:
                routes = claim.request(hub, "GET", "/v1/routes").get("routes") or {}
                if all(name in routes for name in claim.CONNECT):
                    for adapter in claim.CONNECT:
                        self._route_change(adapter, 'stop', hub, dest)
                    msg = "Released stick, Elite, trackpad, and mic claims."
                else:
                    claim._start_sidestick()
                    claim._start_xbox_sink()
                    for adapter in claim.CONNECT:
                        self._route_change(adapter, 'start', hub, dest)
                    msg = f"Claimed ta320 + xboxelite + magictrackpad + mic → {dest}"
                self.root.after(0, lambda: self._after_connect(msg))
            except (Exception, SystemExit) as exc:
                # Exception variables are cleared when the handler exits. Capture
                # the message now so the deferred UI callback cannot raise NameError.
                message = str(exc) or type(exc).__name__
                self.root.after(0, lambda message=message: self._after_connect(message))

        threading.Thread(target=work, daemon=True).start()

    def _ensure_sinks(self) -> None:
        if not claim._port_open(27183):
            threading.Thread(
                target=mic_sink.serve,
                args=(27183, "", False),
                name="au10-sink",
                daemon=True,
            ).start()
        if not claim._port_open(27184):
            threading.Thread(target=trackpad_sink.serve, args=(27184,), name="tp10-sink", daemon=True).start()
        else:
            print("TP10 :27184 already bound — this Receiver will not start a second sink", flush=True)
        if not claim._port_open(27185):
            def _xbox() -> None:
                try:
                    xbox_sink.serve(27185)
                except BaseException as exc:
                    xbox_sink.STATS["error"] = str(exc) or type(exc).__name__
                    xbox_sink.STATS["listening"] = False
                    print(f"xbox_sink failed: {xbox_sink.STATS['error']}", flush=True)

            threading.Thread(target=_xbox, name="xb10-sink", daemon=True).start()

    def _after_connect(self, msg: str) -> None:
        self._busy = False
        self._ensure_sinks()
        self.status.configure(text=msg)
        self._refresh_devices()

    def _claim_selected(self) -> None:
        adapter = self._selected_adapter()
        if not adapter or adapter in {"minikey", "control_surface"}:
            return  # Deck controls never enter generic UDP claim dispatch.
        if adapter == "webcam":
            self._start_camera()  # Never route camera activation through the generic UDP claim path.
            return
        hub = self.hub_var.get().strip()
        if not hub:
            self.status.configure(text="set Hub")
            return
        if hub and not hub.startswith("http"):
            hub = f"http://{hub}:27180"
        dest_host = self._dest_host()
        if not dest_host:
            self.status.configure(text="set Dest")
            return
        dest = f"{dest_host}:{claim.DEFAULT_PORTS.get(adapter, 27182)}"
        self._set_media_configuration()
        try:
            self._route_change(adapter, 'start', hub, dest_host)
            self.status.configure(text=f"Claimed {adapter} → {dest}")
        except (Exception, SystemExit) as exc:
            self.status.configure(text=str(exc))
        self._refresh_devices()

    def _open_sidestick(self) -> None:
        if platforms.name() != "windows":
            self.status.configure(text="SidestickBridge is Windows-only.")
            return
        from client.windows.sidecar import open_mapping
        self.status.configure(text=open_mapping())

    def _tick(self) -> None:
        if self._hidden:
            # Sinks run independently; hidden controls need no HTTP polling or redraw.
            self.root.after(2000, self._tick)
            return
        self._camera_status_tick()
        last = trackpad_sink.STATS.get("tp10_last") or 0.0
        packets = trackpad_sink.STATS.get("tp10_packets") or 0
        mode = trackpad_sink.STATS.get("tp10_mode") or "-"
        if trackpad_sink.STATS.get("error"):
            tp = f"Trackpad: {trackpad_sink.STATS['error']}"
        elif last:
            age = time.time() - last
            sticky = " sticky" if trackpad_sink.STATS.get("tp10_sticky") else ""
            tp = f"TP10 {age:.1f}s ago  {packets} frames  mode={mode}{sticky}"
        else:
            tp = "TP10 idle"
        au_last = mic_sink.STATS.get("au10_last") or 0.0
        au_pkts = mic_sink.STATS.get("au10_packets") or 0
        au_dev = mic_sink.STATS.get("au10_device") or "-"
        au_rms = float(mic_sink.STATS.get("au10_rms") or 0.0)
        au_peak = float(mic_sink.STATS.get("au10_peak") or 0.0)
        au_err = (mic_sink.STATS.get("error") or "").strip()
        if au_err:
            au = f"AU10 failed: {au_err}"
        elif au_last:
            au = f"AU10 {time.time() - au_last:.1f}s ago  {au_pkts} frames"
        else:
            au = "AU10 idle"
        sb = "SB10 listening" if claim._port_open(27182) else "SB10 not listening"
        xb_last = xbox_sink.STATS.get("xb10_last") or 0.0
        xb_pkts = xbox_sink.STATS.get("xb10_packets") or 0
        xb_err = (xbox_sink.STATS.get("error") or "").strip()
        if xb_err:
            xb = f"XB10 failed: {xb_err}"
        elif xb_last:
            xb = f"XB10 {time.time() - xb_last:.1f}s ago  {xb_pkts} frames"
        else:
            xb = "XB10 idle" if claim._port_open(27185) else "XB10 not listening"
        self.status.configure(text=f"{tp}   ·   {sb}   ·   {au}   ·   {xb}")
        dest = self._dest_host()
        self.ta320_status.configure(text=self._claim_dest_text(27182, sb))
        self.xbox_status.configure(text=self._claim_dest_text(27185, xb))
        self.xbox_frames.configure(text=xb)
        self.mic_dest.configure(text=self._claim_dest_text(27183))
        self.mic_inject.configure(text=f"Inject into: {au_dev}")
        self.mic_frames.configure(text=au)
        self.mic_level.configure(text=f"Level: rms {au_rms:.0f}  peak {au_peak:.0f} / 32767")
        source = next(
            (
                f"{row.get('name')}  {row.get('path')}  {row.get('vid')}:{row.get('pid')}"
                for row in getattr(self, "_last_devices", [])
                if "mic" in (row.get("adapters") or [])
            ),
            next((row["mic_selection"] for row in getattr(self, "_last_devices", [])
                  if row.get("kind") == "audio" and row.get("mic_selection")),
                 "no selected microphone capture source on hub"),
        )
        self.mic_source.configure(text=f"Hub source: {source}")
        self._refresh_devices()
        self.root.after(2000, self._tick)

    def run(self) -> int:
        media_clean = True
        try:
            self.root.mainloop()
        finally:
            for resource in (getattr(self, 'media_server', None), getattr(self, 'media_controls', None)):
                if resource is not None:
                    try:
                        resource.close()
                    except Exception:
                        media_clean = False
                        print('Media actions shutdown unconfirmed.', file=sys.stderr)
            try:
                for editor in (getattr(self, "minikey_editor", None), getattr(self, "minikey_window", None),
                               getattr(self, "surface_editor", None)):
                    if editor is not None:
                        try:
                            editor.close()
                        except Exception as exc:
                            # Optional controls must never skip existing stream/storage cleanup.
                            print(f"Deck editor cleanup failed: {type(exc).__name__}", file=sys.stderr)
                try:
                    from client.common.minikey_receiver import shutdown_all
                    minikey_clean = shutdown_all()
                    media_clean = media_clean and minikey_clean
                except Exception:
                    media_clean = False
                try:
                    from client.common.control_surface_receiver import shutdown_all as shutdown_surfaces
                    surface_clean = shutdown_surfaces()
                    media_clean = media_clean and surface_clean
                except Exception:
                    media_clean = False
                if not media_clean:
                    print("Deck local input cleanup incomplete; do not assume keys are released.", file=sys.stderr)
                if getattr(self, "bluetooth_window", None) is not None:
                    self.bluetooth_window.close()
                if getattr(self, "storage_window", None) is not None:
                    self.storage_window.close()
                    # Mainloop has ended: give cancellation a bounded cleanup
                    # window before daemon threads/interpreter exit can strand a
                    # local partial. Never join from the Storage close callback.
                    worker = self.storage_window._thread
                    if worker is not None:
                        worker.join(timeout=4)
                        if worker.is_alive():
                            print("Storage cancellation still pending; partial imports are not complete files.", file=sys.stderr)
            finally:
                try:
                    if self.camera is not None:
                        self.camera.close()
                finally:
                    if self.desktop is not None:
                        self.desktop.close()
        return 0 if media_clean else 1


def main(hub: str | None = None, dest_host: str | None = None,
         client_id: str | None = None, start_hidden: bool = False) -> int:
    app = ReceiverApp(
        hub=hub or os.environ.get("USB_LOOM_HUB", "").strip(),
        dest_host=dest_host or os.environ.get("USB_LOOM_SELF", "").strip() or claim._self_host(),
        client_id=client_id or os.environ.get("USB_LOOM_CLIENT_ID", socket.gethostname()),
        start_hidden=start_hidden,
    )
    return app.run()
