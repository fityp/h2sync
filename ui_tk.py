"""Native window for H2Sync: pick device and server, plan, confirm, live progress, cancel.

Renders entirely from Run.state, polled on the Tk main loop; the engine runs
in worker threads and never touches Tk."""

from __future__ import annotations

import re
import sys
import threading
import unicodedata
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, font as tkfont, messagebox, ttk

from h2sync import (APP_NAME, Run, Settings, Subsonic, SyncError, album_artist, album_label, album_order,
                    eject_device, fmt_bytes, fmt_duration, list_volumes, load_device_settings,
                    load_manifest, login_token, make_cfg, normalize_url, nothing_selected, plan_notes,
                    plan_worker, plural, playlist_selection, read_device_playlist, renamed_playlist,
                    save_selection, selected, song_label, start_execution, volume_label)

POLL_MS = 200
RUNNING = ["scrobbles", "organize", "transfer", "covers", "playlists", "cleanup"]
STEP_LABELS = ["Plays", "Organize", "Copy", "Covers", "Playlists", "Clean up"]
IDLE = ("setup", "planning", "ready", "done", "cancelled", "error")
RED, AMBER, GREEN = "#c4302b", "#b26a00", "#1f8a4c"


def rate(n) -> str:
    return f"{fmt_bytes(n)}/s" if n else "—"


def dur(s) -> str:
    return "—" if s is None else fmt_duration(s)


def in_thread(fn, *args):
    threading.Thread(target=fn, args=args, daemon=True).start()


def search_key(text) -> str:
    """Lowercase words only, so "spider-man" finds "Spider‐Man" (Unicode hyphen)."""
    text = unicodedata.normalize("NFKD", str(text or "")).casefold()
    return " ".join(re.sub(r"[\W_]+", " ", text).split())


class Fonts:
    """Sizes relative to the platform's own UI font, so the window looks native
    on macOS, Windows and Linux alike."""

    def __init__(self, root):
        base = tkfont.nametofont("TkDefaultFont", root=root)
        fam, size = base.actual("family"), abs(base.actual("size")) or 12
        self.base = size

        def f(delta=0, bold=False):
            return tkfont.Font(root=root, family=fam, size=size + delta, weight="bold" if bold else "normal")
        self.title, self.value, self.pct = f(7, True), f(4, True), f(17, True)
        self.strong, self.step_on, self.small = f(1, True), f(0, True), f(-2)
        self.mono = tkfont.nametofont("TkFixedFont", root=root)


class Window:
    def __init__(self, settings: Settings, device: Path | None, server_ref: str | None):
        self.settings = settings
        self.device = device
        self.server = settings.server(server_ref or settings.data.get("last_server")) or (
            settings.servers[0] if settings.servers else None)
        self.run: Run | None = None
        self.idle_message = ""
        self.seen_version = -1
        self.seen_run = None
        self.log_count = 0
        self.close_when_idle = False
        self.plan_shown = None
        self.volumes: list[dict] = []

        self.root = root = tk.Tk()
        root.title(APP_NAME)
        root.geometry("860x900")
        root.minsize(700, 660)
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        F = self.F = Fonts(root)

        style = ttk.Style(root)
        style.configure("Title.TLabel", font=F.title)
        style.configure("Sub.TLabel", foreground="gray")
        style.configure("Key.TLabel", foreground="gray", font=F.small)
        style.configure("Value.TLabel", font=F.value)
        style.configure("Detail.TLabel", foreground="gray", font=F.small)
        style.configure("Pct.TLabel", font=F.pct)
        style.configure("Step.TLabel", foreground="gray")
        style.configure("StepOn.TLabel", font=F.step_on)
        style.configure("StepDone.TLabel", foreground=GREEN)

        outer = ttk.Frame(root, padding=16)
        outer.pack(fill="both", expand=True)

        # Header
        head = ttk.Frame(outer)
        head.pack(fill="x")
        self.title = ttk.Label(head, text=APP_NAME, style="Title.TLabel")
        self.title.pack(side="left")
        self.status = ttk.Label(head, text="", font=F.strong)
        self.status.pack(side="right")

        # Setup: device, server and playlists are chosen and saved independently.
        setup = ttk.Frame(outer, padding=(0, 8, 0, 4))
        setup.pack(fill="x")
        setup.columnconfigure(1, weight=1)
        ttk.Label(setup, text="Device", style="Key.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 10))
        self.device_box = ttk.Combobox(setup, state="readonly")
        self.device_box.grid(row=0, column=1, sticky="ew", pady=2)
        self.device_box.bind("<<ComboboxSelected>>", self.on_device_picked)
        self.device_box.bind("<Button-1>", lambda e: self.refresh_volumes(), add="+")
        dbtn = ttk.Frame(setup)
        dbtn.grid(row=0, column=2, sticky="w", padx=(8, 0))
        self.b_browse = ttk.Button(dbtn, text="Folder…", command=self.browse_device)
        self.b_browse.pack(side="left")

        ttk.Label(setup, text="Server", style="Key.TLabel").grid(row=1, column=0, sticky="w", padx=(0, 10))
        self.server_box = ttk.Combobox(setup, state="readonly")
        self.server_box.grid(row=1, column=1, sticky="ew", pady=2)
        self.server_box.bind("<<ComboboxSelected>>", self.on_server_picked)
        sbtn = ttk.Frame(setup)
        sbtn.grid(row=1, column=2, sticky="w", padx=(8, 0))
        self.b_edit_server = ttk.Button(sbtn, text="Edit…", command=lambda: self.server_dialog(self.server))
        self.b_edit_server.pack(side="left")
        self.b_add_server = ttk.Button(sbtn, text="Add…", command=lambda: self.server_dialog(None))
        self.b_add_server.pack(side="left", padx=(4, 0))

        ttk.Label(setup, text="Playlists", style="Key.TLabel").grid(row=2, column=0, sticky="w", padx=(0, 10))
        self.playlist_summary = ttk.Label(setup, text="")
        self.playlist_summary.grid(row=2, column=1, sticky="w", pady=2)
        self.b_playlists = ttk.Button(setup, text="Choose…", command=self.playlist_dialog)
        self.b_playlists.grid(row=2, column=2, sticky="w", padx=(8, 0))

        ttk.Label(setup, text="Albums", style="Key.TLabel").grid(row=3, column=0, sticky="w", padx=(0, 10))
        self.album_summary = ttk.Label(setup, text="")
        self.album_summary.grid(row=3, column=1, sticky="w", pady=2)
        self.b_albums = ttk.Button(setup, text="Choose…", command=self.album_dialog)
        self.b_albums.grid(row=3, column=2, sticky="w", padx=(8, 0))

        self.notes = tk.Label(outer, justify="left", anchor="w", wraplength=800, fg=RED, font=F.strong)
        self.notes.pack(fill="x", pady=(4, 0))

        # Connection
        conn = ttk.LabelFrame(outer, text="Connection", padding=10)
        conn.pack(fill="x", pady=(6, 10))
        self.conn = {}
        for col, key in enumerate(["Link", "Card writes", "Network", "Limited by", "Free space"]):
            self.conn[key] = self._tile(conn, key, 0, col)
            conn.columnconfigure(col, weight=1, uniform="conn")

        # Body: one of setup / planning / plan / progress shows at a time; result under it.
        self.body = ttk.Frame(outer)
        self.body.pack(fill="both", expand=True)

        self.setup_msg = ttk.Frame(self.body, padding=(0, 30))
        self.setup_text = ttk.Label(self.setup_msg, font=F.strong, justify="center")
        self.setup_text.pack()

        self.planning = ttk.Frame(self.body, padding=(0, 20))
        self.spinner = ttk.Progressbar(self.planning, mode="indeterminate", length=260)
        self.spinner.pack(pady=(0, 8))
        self.plan_step = ttk.Label(self.planning, text="Starting", font=F.strong)
        self.plan_step.pack()
        ttk.Label(self.planning, style="Sub.TLabel",
                  text="Nothing on the device changes until you press Start sync.").pack()

        self.plan = ttk.LabelFrame(self.body, text="Plan", padding=10)
        tiles = ttk.Frame(self.plan)
        tiles.pack(fill="x")
        self.ptile = {}
        names = ["Plays to send", "Tracks to copy", "Already on device",
                 "Files to organize", "To remove", "Album covers"]
        for i, key in enumerate(names):
            self.ptile[key] = self._tile(tiles, key, i // 3, i % 3)
        for c in range(3):
            tiles.columnconfigure(c, weight=1, uniform="plan")
        self.tabs = ttk.Notebook(self.plan)
        self.tabs.pack(fill="both", expand=True, pady=(10, 0))
        self.trees = {}
        for key, cols in [("Playlists", ("Playlist", "Tracks", "New")),
                          ("Albums", ("Album", "On card", "After sync", "Why")),
                          ("Plays", ("Track", "Played")),
                          ("To copy", ("Track", "Size")),
                          ("Organize", ("From", "To")),
                          ("Remove", ("File", "Why")),
                          ("Not on server", ("File (left as is)",))]:
            self.trees[key] = self._tree(self.tabs, key, cols)

        self.progress = ttk.LabelFrame(self.body, text="Sync", padding=12)
        steps = ttk.Frame(self.progress)
        steps.pack(fill="x", pady=(0, 10))
        self.step_labels = []
        for label in STEP_LABELS:
            lab = ttk.Label(steps, text=label, style="Step.TLabel")
            lab.pack(side="left", padx=(0, 14))
            self.step_labels.append(lab)
        row = ttk.Frame(self.progress)
        row.pack(fill="x")
        self.pct = ttk.Label(row, text="0%", style="Pct.TLabel")
        self.pct.pack(side="left")
        self.phase_step = ttk.Label(row, style="Sub.TLabel")
        self.phase_step.pack(side="right", anchor="s")
        self.bar = ttk.Progressbar(self.progress, mode="determinate", maximum=1000)
        self.bar.pack(fill="x", pady=(6, 10))
        stats = ttk.Frame(self.progress)
        stats.pack(fill="x")
        self.stat = {}
        for col, key in enumerate(["Tracks", "Data", "Speed", "Time left", "Elapsed"]):
            self.stat[key] = self._tile(stats, key, 0, col, small=True)
            stats.columnconfigure(col, weight=1, uniform="stats")
        cur = ttk.Frame(self.progress, padding=(0, 12, 0, 0))
        cur.pack(fill="x")
        self.cur_label = ttk.Label(cur, font=F.strong)
        self.cur_label.pack(anchor="w")
        self.cur_path = ttk.Label(cur, style="Detail.TLabel")
        self.cur_path.pack(anchor="w")
        self.cur_bar = ttk.Progressbar(cur, mode="determinate", maximum=1000)
        self.cur_bar.pack(fill="x", pady=(4, 0))

        self.result = ttk.LabelFrame(self.body, text="Finished", padding=10)
        self.rtile = {}
        for i, key in enumerate(["Plays sent", "Tracks copied", "Files organized",
                                 "Files removed", "Playlists written", "Time"]):
            self.rtile[key] = self._tile(self.result, key, i // 3, i % 3)
        for c in range(3):
            self.result.columnconfigure(c, weight=1, uniform="result")

        # Buttons
        self.actions = ttk.Frame(outer, padding=(0, 10))
        self.actions.pack(fill="x")
        self.btn = {
            "start": ttk.Button(self.actions, text="Start sync", command=self.start, default="active"),
            "cancel": ttk.Button(self.actions, text="Cancel sync", command=self.cancel),
            "replan": ttk.Button(self.actions, text="Check again", command=self.replan),
            "eject": ttk.Button(self.actions, text="Eject", command=self.eject),
            "close": ttk.Button(self.actions, text="Close", command=self.on_close),
        }
        self.hint = ttk.Label(self.actions, style="Sub.TLabel")
        self.remove_gone = tk.BooleanVar(value=False)
        self.gone_box = ttk.Checkbutton(self.actions, variable=self.remove_gone,
                                        command=lambda: self.run and self._render_actions(self.run.snapshot()))

        # Activity
        logf = ttk.LabelFrame(outer, text="Activity", padding=6)
        logf.pack(fill="both", expand=False)
        self.log = tk.Text(logf, height=8, wrap="word", font=F.mono, borderwidth=0,
                           highlightthickness=0, state="disabled")
        if sys.platform == "darwin":
            try:
                self.log.configure(background="systemTextBackgroundColor", foreground="systemTextColor")
            except tk.TclError:
                pass
        scroll = ttk.Scrollbar(logf, command=self.log.yview)
        self.log.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.log.pack(fill="both", expand=True)
        for tag, color in (("ok", GREEN), ("warn", AMBER), ("error", RED), ("time", "gray")):
            self.log.tag_configure(tag, foreground=color)

        root.bind("<Return>", lambda e: self.start())
        root.bind("<Escape>", lambda e: self.cancel())

    # ------------------------------------------------ widgets

    def _tile(self, parent, key, row, col, small=False):
        f = ttk.Frame(parent, padding=(4, 4, 12, 4))
        f.grid(row=row, column=col, sticky="nsew")
        ttk.Label(f, text=key, style="Key.TLabel").pack(anchor="w")
        v = ttk.Label(f, text="…", style="Value.TLabel" if not small else "StepOn.TLabel")
        v.pack(anchor="w")
        d = ttk.Label(f, text="", style="Detail.TLabel", wraplength=150 if not small else 130)
        d.pack(anchor="w")
        return v, d

    def _tree(self, notebook, title, cols):
        frame = ttk.Frame(notebook)
        tree = ttk.Treeview(frame, columns=cols, show="headings", height=8)
        for c in cols:
            tree.heading(c, text=c)
            numeric = c in ("Tracks", "New", "Size", "Played", "On card", "After sync")
            tree.column(c, anchor="e" if numeric else "w", stretch=not numeric,
                        width=110 if numeric else 300)
        sb = ttk.Scrollbar(frame, command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        tree.pack(fill="both", expand=True)
        notebook.add(frame, text=title)
        return tree

    @staticmethod
    def _set(tile, value, detail="", color=None):
        v, d = tile
        v.configure(text=value, foreground=color or "")
        d.configure(text=detail)

    # ------------------------------------------------ setup choices

    def phase(self) -> str:
        return self.run.state["phase"] if self.run else "setup"

    def device_name(self) -> str:
        return volume_label(self.device) if self.device else "device"

    def refresh_volumes(self):
        self.volumes = list_volumes()
        paths = [v["path"] for v in self.volumes]
        if self.device and self.device not in paths:
            self.volumes.append({"path": self.device, "name": volume_label(self.device),
                                 "rockbox": False, "folder": True})
        labels = []
        for v in self.volumes:
            kind = "Rockbox player" if v["rockbox"] else ("folder" if v.get("folder") else "drive")
            labels.append(f"{v['name']}   —   {v['path']}   ({kind})")
        self.device_box["values"] = labels
        idx = next((i for i, v in enumerate(self.volumes) if v["path"] == self.device), None)
        if idx is not None:
            self.device_box.current(idx)
        else:
            self.device_box.set("No device found: plug in a player or card, or pick a folder")

    def refresh_servers(self):
        self.server_box["values"] = [f"{s['name']}   —   {s['user']} @ {s['url']}" for s in self.settings.servers]
        idx = next((i for i, s in enumerate(self.settings.servers) if self.server and s["id"] == self.server["id"]), None)
        if idx is not None:
            self.server_box.current(idx)
        else:
            self.server_box.set("No server yet: press Add…")
        self.b_edit_server.state(["!disabled"] if self.server else ["disabled"])

    def refresh_playlist_summary(self):
        if not (self.device and self.server):
            self.playlist_summary.configure(text="—", foreground="gray")
            self.album_summary.configure(text="—", foreground="gray")
            return
        try:
            sel = playlist_selection(load_device_settings(self.device), self.server)
        except SyncError as exc:
            self.playlist_summary.configure(text=str(exc), foreground=RED)
            self.album_summary.configure(text="")
            return
        parts = sel["names"] + [f"names matching “{p}”" for p in sel["patterns"]]
        if sel["inherited"] and parts:
            parts.insert(0, f"(saved for {sel['inherited']})")
        if not parts:
            self.playlist_summary.configure(text="None chosen for this device yet",
                                            foreground=AMBER if nothing_selected(sel) else "gray")
        else:
            text = ", ".join(parts)
            self.playlist_summary.configure(text=text if len(text) < 90 else text[:87] + "…", foreground="")
        a, t = len(sel["albums"]), len(sel["tracks"])
        if not (a or t):
            self.album_summary.configure(text="None chosen", foreground="gray")
        else:
            self.album_summary.configure(foreground="", text=" · ".join(
                x for x in (f"{a} whole album{'s' * (a != 1)}" if a else "",
                            f"{t} single track{'s' * (t != 1)}" if t else "") if x))

    def on_device_picked(self, _event=None):
        i = self.device_box.current()
        if 0 <= i < len(self.volumes) and self.volumes[i]["path"] != self.device:
            self.set_device(self.volumes[i]["path"])

    def browse_device(self):
        path = filedialog.askdirectory(parent=self.root, title="Choose the device or folder to sync",
                                       initialdir=str(self.device or Path.home()))
        if path:
            self.set_device(Path(path))

    def set_device(self, device: Path):
        self.device = device
        self.settings.remember(device=device)
        self.refresh_volumes()
        self.restart()

    def on_server_picked(self, _event=None):
        i = self.server_box.current()
        if 0 <= i < len(self.settings.servers):
            self.server = self.settings.servers[i]
            self.settings.remember(server=self.server)
            self.restart()

    def restart(self):
        """New device or server: drop the old plan and make a new one."""
        if self.run:
            self.run.cancel_event.set()
        self.run = None
        self.refresh_servers()
        self.refresh_playlist_summary()
        self.root.title(f"{APP_NAME} — {self.device_name()}" if self.device else APP_NAME)
        self.title.configure(text=volume_label(self.device) if self.device else APP_NAME)
        if not self.server:
            self.idle_message = "Add your Navidrome server to get started."
        elif not self.server.get("token"):
            self.idle_message = f"Enter the password for {self.server['user']} (Edit…)."
        elif not self.device:
            self.idle_message = "Plug in your player or card, or choose a folder."
        else:
            self.idle_message = ""
            self.run = Run(make_cfg(self.device, self.server), Subsonic(self.server))
            in_thread(plan_worker, self.run)
        self.plan_shown = None
        self.seen_version = -1
        self.remove_gone.set(False)

    # ------------------------------------------------ dialogs

    def server_dialog(self, server: dict | None):
        if self.phase() not in IDLE:
            return
        dlg = tk.Toplevel(self.root)
        dlg.title("Edit server" if server else "Add server")
        dlg.transient(self.root)
        dlg.resizable(False, False)
        frm = ttk.Frame(dlg, padding=16)
        frm.pack(fill="both", expand=True)
        frm.columnconfigure(1, weight=1)
        fields = {}
        rows = [("Name", "name", server["name"] if server else "Navidrome"),
                ("Address", "url", server["url"] if server else "http://"),
                ("Username", "user", server["user"] if server else ""),
                ("Password", "password", "")]
        for r, (label, key, value) in enumerate(rows):
            ttk.Label(frm, text=label).grid(row=r, column=0, sticky="w", pady=3, padx=(0, 10))
            e = ttk.Entry(frm, width=44, show="•" if key == "password" else "")
            e.insert(0, value)
            e.grid(row=r, column=1, sticky="ew", pady=3)
            fields[key] = e
        has_token = bool(server and server.get("token"))
        ttk.Label(frm, style="Detail.TLabel", wraplength=380, justify="left",
                  text=("Leave the password empty to keep the saved login. " if has_token else "")
                  + "The password itself is not stored. A login token made from it is saved in "
                    "the H2Sync folder, so anyone with this card can sign in to your account "
                    "with it. Changing your Navidrome password revokes it.").grid(
            row=4, column=0, columnspan=2, sticky="w", pady=(6, 8))
        msg = ttk.Label(frm, text="", wraplength=380, justify="left")
        msg.grid(row=5, column=0, columnspan=2, sticky="w")
        btns = ttk.Frame(frm)
        btns.grid(row=6, column=0, columnspan=2, sticky="e", pady=(10, 0))

        def collect() -> dict | None:
            name, url = fields["name"].get().strip(), normalize_url(fields["url"].get())
            user, pw = fields["user"].get().strip(), fields["password"].get()
            if not (name and url and user):
                msg.configure(text="Name, address and username are needed.", foreground=RED)
                return None
            new = {**(server or {}), "name": name, "url": url, "user": user}
            if pw:
                new["salt"], new["token"] = login_token(pw)
            elif not (server and server.get("token") and server["url"] == url and server["user"] == user):
                msg.configure(text="Enter the password.", foreground=RED)
                return None
            return new

        def save():
            new = collect()
            if not new:
                return
            msg.configure(text=f"Connecting to {new['url']}…", foreground="gray")
            save_btn.state(["disabled"])

            def check():
                try:
                    Subsonic(new).ping()
                    err = None
                except SyncError as exc:
                    err = str(exc)
                self.root.after(0, done, err)

            def done(err):
                save_btn.state(["!disabled"])
                if err and not messagebox.askyesno("Couldn't sign in", f"{err}\n\nSave it anyway?", parent=dlg):
                    msg.configure(text=err, foreground=RED)
                    return
                self.server = self.settings.put_server(new)
                self.settings.remember(server=self.server)
                dlg.destroy()
                self.restart()
            in_thread(check)

        def delete():
            if messagebox.askyesno("Remove server", f"Remove {server['name']} and its saved login?", parent=dlg):
                self.settings.remove_server(server["id"])
                self.server = self.settings.servers[0] if self.settings.servers else None
                dlg.destroy()
                self.restart()

        if server:
            ttk.Button(btns, text="Remove", command=delete).pack(side="left", padx=(0, 20))
        ttk.Button(btns, text="Cancel", command=dlg.destroy).pack(side="left", padx=(0, 6))
        save_btn = ttk.Button(btns, text="Save", command=save, default="active")
        save_btn.pack(side="left")
        dlg.bind("<Return>", lambda e: save())
        dlg.bind("<Escape>", lambda e: dlg.destroy())
        fields["password" if server else "url"].focus_set()
        dlg.grab_set()

    def playlist_dialog(self):
        """Server playlists next to the ones already on the device. A chosen
        playlist the server doesn't have (renamed, or after a server change)
        is listed too, so it can be unticked or swapped for its new name."""
        if self.phase() not in IDLE or not (self.device and self.server and self.server.get("token")):
            return
        device, server = self.device, self.server
        dlg = tk.Toplevel(self.root)
        dlg.title(f"Playlists for {volume_label(device)}")
        dlg.transient(self.root)
        dlg.geometry("640x600")
        frm = ttk.Frame(dlg, padding=16)
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, wraplength=600, justify="left",
                  text=f"Playlists from {server['name']} to keep on {volume_label(device)}. "
                       "Click a playlist to tick or untick it. Unticked playlists leave the device "
                       "with the songs only they needed.").pack(anchor="w")
        tree = ttk.Treeview(frm, columns=("on", "name", "songs", "card"), show="headings", height=14)
        for col, text, width, anchor, stretch in (("on", "", 36, "center", False), ("name", "Playlist", 300, "w", True),
                                                  ("songs", "Songs", 60, "e", False),
                                                  ("card", "On the device", 200, "w", False)):
            tree.heading(col, text=text, anchor=anchor if col != "name" else "w")
            tree.column(col, width=width, anchor=anchor, stretch=stretch)
        tree.tag_configure("gone", foreground=AMBER)
        tree.pack(fill="both", expand=True, pady=(8, 8))
        ttk.Label(frm, text="Also include every playlist whose name matches (e.g. “alice - *”, comma separated):",
                  wraplength=600, justify="left").pack(anchor="w")
        pattern = ttk.Entry(frm)
        pattern.pack(fill="x", pady=(4, 8))
        status = ttk.Label(frm, text="Loading playlists…", style="Detail.TLabel", wraplength=600, justify="left")
        status.pack(anchor="w")
        btns = ttk.Frame(frm)
        btns.pack(fill="x", pady=(8, 0))
        swap = ttk.Button(btns, text="Use the new names")

        ds = load_device_settings(device)
        sel = playlist_selection(ds, server)
        manifest = load_manifest(device)
        on_card = dict(manifest["playlists"])
        pattern.insert(0, ", ".join(sel["patterns"]))
        ticked: set[str] = set(sel["names"])
        known = {"server": []}  # server playlist names, once loaded

        def patterns():
            return [p.strip() for p in pattern.get().split(",") if p.strip()]

        def mark(name):
            return "☑" if name in ticked else ("◐" if selected(name, {"names": [], "patterns": patterns()}) else "☐")

        def swaps() -> dict[str, str]:
            """Ticked playlists the server lacks -> the server playlist they became."""
            out = {}
            for name in ticked - set(known["server"]):
                new = renamed_playlist(name, known["server"])
                if new:
                    out[name] = new
            return out

        def redraw(*_):
            for iid in tree.get_children():
                tree.set(iid, "on", mark(tree.set(iid, "name")))
            pending = swaps()
            swap.configure(text=f"Use the new names ({len(pending)})")
            swap.state(["!disabled"] if pending else ["disabled"])

        def toggle(event):
            iid = tree.identify_row(event.y)
            if not iid or tree.identify_region(event.x, event.y) == "heading":
                return
            ticked.symmetric_difference_update({tree.set(iid, "name")})
            redraw()

        def use_new_names():
            for old, new in swaps().items():
                ticked.discard(old)
                ticked.add(new)
            redraw()

        def loaded(items, err):
            if err:
                status.configure(text=err, foreground=RED)
                return
            known["server"] = [p["name"] for p in items]
            rows = [(p["name"], p.get("songCount", 0), "on the device" if p["name"] in on_card else "", ())
                    for p in items]
            gone = (ticked | set(on_card)) - set(known["server"])
            for name in gone:
                new = renamed_playlist(name, known["server"])
                where = "on the device · " if name in on_card else ""
                tracks = len(read_device_playlist(device, on_card[name])) if name in on_card else ""
                rows.append((name, tracks, f"{where}not on the server" + (f" · now “{new}”?" if new else ""),
                             ("gone",)))
            for name, songs, card, tags in sorted(rows, key=lambda r: (not r[3], r[0].casefold())):
                tree.insert("", "end", values=(mark(name), name, songs, card), tags=tags)
            text = "☑ chosen   ◐ included by a name pattern"
            if gone:
                text += (f"\n{len(gone)} playlists aren't on {server['name']} (listed first). A ticked one keeps "
                         "its songs on the device until you untick it.")
            status.configure(text=text, foreground="gray")
            redraw()

        def load():
            try:
                items, err = Subsonic(server).playlists(), None
            except SyncError as exc:
                items, err = [], str(exc)
            self.root.after(0, loaded, items, err)

        def save():
            try:
                save_selection(device, server, names=ticked, patterns=patterns())
            except OSError as exc:
                messagebox.showerror("Couldn't save", str(exc), parent=dlg)
                return
            dlg.destroy()
            self.restart()

        tree.bind("<Button-1>", toggle)
        pattern.bind("<KeyRelease>", redraw)
        swap.configure(command=use_new_names)
        swap.state(["disabled"])
        swap.pack(side="left")
        ttk.Button(btns, text="Save", command=save, default="active").pack(side="right")
        ttk.Button(btns, text="Cancel", command=dlg.destroy).pack(side="right", padx=(0, 6))
        dlg.bind("<Escape>", lambda e: dlg.destroy())
        dlg.grab_set()
        in_thread(load)

    def album_dialog(self):
        """Browse the library as Artist > Album > Track and tick whole albums or
        single tracks. A whole album also gets tracks added to it later."""
        if self.phase() not in IDLE or not (self.device and self.server and self.server.get("token")):
            return
        device, server = self.device, self.server
        # The last check already read the library and the device: reuse it, so
        # the browser opens at once and shows what is on the device and why.
        run = self.run
        known = run if (run and run.library is not None and run.plan_data is not None) else None
        on_device = {sid: e["origin"] for sid, e in known.plan_data["layout"].items()} if known else {}
        in_playlists: dict[str, list[str]] = {}
        if known:
            for name, ids in known.plan_data["playlist_tracks"].items():
                for sid in ids:
                    in_playlists.setdefault(sid, []).append(name)

        dlg = tk.Toplevel(self.root)
        dlg.title(f"Albums for {volume_label(device)}")
        dlg.transient(self.root)
        dlg.geometry("820x680")
        frm = ttk.Frame(dlg, padding=16)
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, wraplength=780, justify="left",
                  text=f"Albums and tracks from {server['name']} to keep on {volume_label(device)}. "
                       "Click the box to tick a whole album (tracks added to it later come along too), "
                       "or open an album and tick single tracks.").pack(anchor="w")
        bar = ttk.Frame(frm)
        bar.pack(fill="x", pady=(8, 4))
        ttk.Label(bar, text="Search").pack(side="left")
        query = ttk.Entry(bar)
        query.pack(side="left", fill="x", expand=True, padx=(6, 10))
        only_mine = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="Only chosen or on the device", variable=only_mine).pack(side="left")

        tf = ttk.Frame(frm)
        tf.pack(fill="both", expand=True, pady=(4, 8))
        tree = ttk.Treeview(tf, columns=("on", "info", "size"), show="tree headings", height=18)
        tree.heading("#0", text="Artist / Album / Track")
        tree.heading("on", text="")
        tree.heading("info", text="")
        tree.heading("size", text="Size")
        tree.column("#0", width=380)
        tree.column("on", width=36, anchor="center", stretch=False)
        tree.column("info", width=260)
        tree.column("size", width=80, anchor="e", stretch=False)
        sb = ttk.Scrollbar(tf, command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        tree.pack(fill="both", expand=True)
        status = ttk.Label(frm, text="Loading the library…", style="Detail.TLabel")
        status.pack(anchor="w")
        btns = ttk.Frame(frm)
        btns.pack(anchor="e", pady=(8, 0))

        sel = playlist_selection(load_device_settings(device), server)
        # Picks the server knows by new ids show under those ids, and are saved so.
        found = known.plan_data["repicked"] if known else {}
        whole: set[str] = {found.get(a, a) for a in sel["albums"]}
        tracks: set[str] = {found.get(t, t) for t in sel["tracks"]}
        lib = {"songs": {}, "albums": {}, "artists": {}}  # filled once the library is in

        def chosen(song) -> bool:
            return song.get("albumId") in whole or song["id"] in tracks

        def album_mark(key) -> str:
            if key in whole:
                return "☑"
            songs = lib["albums"][key]["songs"]
            n = sum(1 for s in songs if s["id"] in tracks)
            return "☑" if n and n == len(songs) else "◐" if n else "☐"

        def album_info(key) -> str:
            songs = lib["albums"][key]["songs"]
            parts = []
            if key in whole:
                parts.append("whole album")
            else:
                n = sum(1 for s in songs if s["id"] in tracks)
                if n:
                    parts.append(f"{n} of {len(songs)} chosen")
            pl = sum(1 for s in songs if s["id"] in in_playlists)
            if pl:
                parts.append(f"{pl} in playlists")
            dev = sum(1 for s in songs if s["id"] in on_device)
            if dev:
                parts.append(f"{dev} of {len(songs)} on device")
            return " · ".join(parts)

        def track_info(song) -> str:
            parts = []
            names = in_playlists.get(song["id"])
            if names:
                parts.append("in " + ", ".join(names[:2]) + (f" +{len(names) - 2}" if len(names) > 2 else ""))
            origin = on_device.get(song["id"])
            if origin:
                parts.append("your own copy" if origin == "keep" else "on device")
            return " · ".join(parts)

        def artist_mark(artist) -> str:
            marks = {album_mark(k) for k in lib["artists"][artist]}
            return "☑" if marks == {"☑"} else "☐" if marks == {"☐"} else "◐"

        def redraw(artist):
            iid = "ar:" + artist
            if not tree.exists(iid):
                return
            tree.set(iid, "on", artist_mark(artist))
            for key in lib["artists"][artist]:
                aid = "al:" + key
                if not tree.exists(aid):
                    continue
                tree.set(aid, "on", album_mark(key))
                tree.set(aid, "info", album_info(key))
                for s in lib["albums"][key]["songs"]:
                    if tree.exists("tr:" + s["id"]):
                        tree.set("tr:" + s["id"], "on", "☑" if chosen(s) else "☐")
            update_status()

        def set_album(key, on: bool):
            ids = {s["id"] for s in lib["albums"][key]["songs"]}
            tracks.difference_update(ids)
            whole.discard(key)
            if on:
                if lib["albums"][key]["real"]:
                    whole.add(key)
                else:
                    tracks.update(ids)

        def toggle(iid):
            kind, _, ref = iid.partition(":")
            if kind == "ar":
                on = artist_mark(ref) != "☑"
                for key in lib["artists"][ref]:
                    set_album(key, on)
                redraw(ref)
            elif kind == "al":
                set_album(ref, album_mark(ref) != "☑")
                redraw(lib["albums"][ref]["artist"])
            elif kind == "tr":
                song = lib["songs"][ref]
                key = album_key(song)
                album = lib["albums"][key]
                ids = {s["id"] for s in album["songs"]}
                if chosen(song):
                    if key in whole:
                        whole.discard(key)
                        tracks.update(ids)
                    tracks.discard(ref)
                else:
                    tracks.add(ref)
                    # Every track ticked one by one is the whole album.
                    if album["real"] and ids <= tracks:
                        set_album(key, True)
                redraw(album["artist"])

        def album_key(song) -> str:
            return song.get("albumId") or f"?{album_artist(song)}\t{song.get('album')}"

        def fill_tracks(key):
            aid = "al:" + key
            if tree.get_children(aid) and not tree.get_children(aid)[0].startswith("tr:"):
                tree.delete(*tree.get_children(aid))
            if tree.get_children(aid):
                return
            for s in lib["albums"][key]["songs"]:
                n = f"{int(s['track']):02d}  " if s.get("track") else ""
                tree.insert(aid, "end", "tr:" + s["id"], text=f"{n}{s.get('title') or s['id']}",
                            values=("☑" if chosen(s) else "☐", track_info(s), fmt_bytes(int(s.get("size") or 0))))

        def on_open(_event=None):
            iid = tree.focus()
            if iid.startswith("al:"):
                fill_tracks(iid[3:])

        def build(*_):
            tree.delete(*tree.get_children())
            words = search_key(query.get()).split()
            mine = only_mine.get()
            shown = opened = 0
            for artist in sorted(lib["artists"], key=str.casefold):
                keys = []
                for key in lib["artists"][artist]:
                    album = lib["albums"][key]
                    if mine and not (album_mark(key) != "☐" or any(s["id"] in on_device for s in album["songs"])):
                        continue
                    track_hit = False
                    if words:
                        head = album["search"]
                        if not all(w in head for w in words):
                            if not all(any(w in t for t in album["titles"]) or w in head for w in words):
                                continue
                            track_hit = True
                    keys.append((key, track_hit))
                if not keys:
                    continue
                arid = "ar:" + artist
                tree.insert("", "end", arid, text=artist, values=(artist_mark(artist), "", ""),
                            open=bool(words) and len(keys) <= 20)
                for key, track_hit in keys:
                    album = lib["albums"][key]
                    title = album["name"] + (f" ({album['year']})" if album["year"] else "")
                    tree.insert(arid, "end", "al:" + key, text=title,
                                values=(album_mark(key), album_info(key), fmt_bytes(album["size"])))
                    tree.insert("al:" + key, "end", "pending:" + key, text="…")
                    if track_hit and opened < 30:
                        fill_tracks(key)
                        tree.item("al:" + key, open=True)
                        opened += 1
                    shown += 1
                if shown > 3000:
                    break
            update_status(shown)

        def update_status(shown=None):
            if shown is not None:
                update_status.shown = shown
            songs = lib["songs"].values()
            picked = [s for s in songs if chosen(s)]
            new = [s for s in picked if s["id"] not in on_device and s["id"] not in in_playlists]
            text = (f"{len(whole)} whole album{'s' * (len(whole) != 1)} · {len(tracks)} single "
                    f"track{'s' * (len(tracks) != 1)} chosen")
            if known:
                text += f" · {fmt_bytes(sum(int(s.get('size') or 0) for s in new))} more to copy"
            else:
                text += " · press Check again first to see what is already on the device"
            text += f"      {update_status.shown} albums shown · ☑ chosen  ◐ some tracks"
            status.configure(text=text, foreground="gray")
        update_status.shown = 0

        def loaded(songs, err):
            if err:
                status.configure(text=err, foreground=RED)
                return
            for s in songs:
                lib["songs"][s["id"]] = s
                key = album_key(s)
                album = lib["albums"].get(key)
                if album is None:
                    artist = album_artist(s) or "Unknown Artist"
                    album = lib["albums"][key] = {
                        "artist": artist, "name": s.get("album") or "Unknown Album", "year": s.get("year"),
                        "real": bool(s.get("albumId")), "songs": [], "size": 0}
                    lib["artists"].setdefault(artist, []).append(key)
                album["songs"].append(s)
                album["size"] += int(s.get("size") or 0)
            for album in lib["albums"].values():
                album["songs"].sort(key=album_order)
                album["search"] = search_key(f"{album['artist']} {album['name']}")
                album["titles"] = [search_key(f"{s.get('title')} {s.get('artist')}") for s in album["songs"]]
            for keys in lib["artists"].values():
                keys.sort(key=lambda k: (lib["albums"][k]["year"] or 0, lib["albums"][k]["name"].casefold()))
            only_mine.set(bool(whole or tracks or on_device))
            build()
            query.focus_set()

        def load():
            try:
                songs, err = Subsonic(server).all_songs(), None
            except SyncError as exc:
                songs, err = [], str(exc)
            self.root.after(0, loaded, songs, err)

        def on_click(event):
            iid = tree.identify_row(event.y)
            if iid and tree.identify_column(event.x) == "#1" and not iid.startswith("pending:"):
                toggle(iid)
                return "break"

        def on_space(_event):
            for iid in tree.selection():
                if not iid.startswith("pending:"):
                    toggle(iid)
            return "break"

        pending = {"job": None}

        def on_query(_event=None):
            if pending["job"]:
                dlg.after_cancel(pending["job"])
            pending["job"] = dlg.after(250, build)

        def save():
            try:
                labels = {s.get("albumId"): album_label(s) for s in lib["songs"].values() if s.get("albumId") in whole}
                labels.update({t: song_label(lib["songs"][t]) for t in tracks if t in lib["songs"]})
                save_selection(device, server, albums=whole, tracks=tracks, labels=labels)
            except OSError as exc:
                messagebox.showerror("Couldn't save", str(exc), parent=dlg)
                return
            dlg.destroy()
            self.restart()

        tree.bind("<Button-1>", on_click)
        tree.bind("<space>", on_space)
        tree.bind("<<TreeviewOpen>>", on_open)
        query.bind("<KeyRelease>", on_query)
        only_mine.trace_add("write", lambda *_: build() if lib["songs"] else None)
        ttk.Button(btns, text="Cancel", command=dlg.destroy).pack(side="left", padx=(0, 6))
        ttk.Button(btns, text="Save", command=save, default="active").pack(side="left")
        dlg.bind("<Escape>", lambda e: dlg.destroy())
        dlg.grab_set()
        if known:
            loaded(known.library, None)
        else:
            in_thread(load)

    # ------------------------------------------------ actions

    def start(self):
        if not self.run:
            return
        st = self.run.state
        p = st["plan"]
        gone = bool(p and p["orphans"] and self.remove_gone.get())
        if st["phase"] != "ready" or not p or (p["nothing_to_do"] and not gone) or not p["fits"]:
            return
        removing = p["deletions"] + (p["orphans"] if gone else 0)
        if (p["big_removal"] or (gone and p["orphans"] >= 50)) and not messagebox.askyesno(
                "Remove a lot of music?",
                f"This sync removes {removing} of the {p['synced_files']} songs H2Sync copied to "
                f"{self.device_name()}. Check the Remove tab first if that isn't what you expect.\n\n"
                "Start the sync?", icon="warning", default="no", parent=self.root):
            return
        self.run.remove_orphans = gone
        self.run.update(phase="scrobbles", step="Starting")
        start_execution(self.run)

    def cancel(self):
        if not self.run or self.run.state["phase"] in IDLE or self.run.cancel_event.is_set():
            return
        if messagebox.askyesno("Cancel sync?", f"Files already copied stay on {self.device_name()}, and the "
                               "next sync carries on from there.", icon="warning", parent=self.root):
            self.run.cancel_event.set()
            self.run.update(step="Cancelling after the current file")

    def replan(self):
        if self.phase() in IDLE and self.phase() != "planning":
            self.refresh_volumes()
            self.restart()

    def eject(self):
        if not self.device:
            return
        name, device = self.device_name(), self.device

        def work():
            ok, msg = eject_device(device)
            if self.run is None:
                return
            if ok:
                self.run.update(device={"ejected": True})
                self.run.log(f"Ejected. It is safe to unplug {name}.", "ok")
            else:
                self.run.log(f"Eject failed: {msg}", "error")
        in_thread(work)

    def on_close(self):
        if self.phase() in IDLE:
            self.root.destroy()
            return
        if messagebox.askyesno("Sync in progress", f"Cancel the sync and close? Files already "
                               f"copied stay on {self.device_name()}.", icon="warning", parent=self.root):
            self.run.cancel_event.set()
            self.run.update(step="Cancelling after the current file")
            self.close_when_idle = True

    # ------------------------------------------------ rendering

    def setup_state(self) -> dict:
        return {"version": 0, "phase": "setup", "step": "", "error": None, "device": {},
                "plan": None, "transfer": None, "result": None, "log": []}

    def poll(self):
        st = self.run.snapshot() if self.run else self.setup_state()
        if self.run is not self.seen_run or st["version"] != self.seen_version:
            if self.run is not self.seen_run:
                self.seen_run = self.run
                self.log_count = 0
                self.log.configure(state="normal")
                self.log.delete("1.0", "end")
                self.log.configure(state="disabled")
            self.seen_version = st["version"]
            self.render(st)
        if self.close_when_idle and st["phase"] in IDLE and st["phase"] != "planning":
            self.root.destroy()
            return
        self.root.after(POLL_MS, self.poll)

    def render(self, st):
        ph, d, p, t = st["phase"], st["device"], st.get("plan"), st.get("transfer")
        labels = {"setup": ("", ""), "planning": ("Checking", "gray"), "ready": ("Ready", ""),
                  "done": ("Done", GREEN), "cancelled": ("Cancelled", AMBER), "error": ("Error", RED)}
        text, color = labels.get(ph, ("Syncing", "#2f6fde"))
        self.status.configure(text=text, foreground=color)
        base_title = f"{APP_NAME} — {self.device_name()}" if self.device else APP_NAME
        if ph in RUNNING and t:
            self.root.title(f"{int(100 * t['bytes_done'] / max(t['bytes_total'], 1))}% · {base_title}")
        else:
            self.root.title(base_title)

        busy = ph not in IDLE
        for w in (self.b_browse, self.b_edit_server, self.b_add_server, self.b_playlists, self.b_albums):
            w.state(["disabled"] if busy else ["!disabled"])
        for box in (self.device_box, self.server_box):
            box.state(["disabled"] if busy else ["!disabled", "readonly"])
        if not self.server:
            self.b_edit_server.state(["disabled"])
        if not (self.device and self.server and self.server.get("token")):
            self.b_playlists.state(["disabled"])
            self.b_albums.state(["disabled"])

        name = self.device_name()
        notes = []
        link = d.get("link") or {}
        if link.get("slow"):
            notes.append(f"{name} is connected at USB Full Speed ({link['mbps']:.0f} Mb/s): copying will "
                         "crawl at about 1 MB/s. Plug it straight into the computer (no hub), try another "
                         "cable or port, then press Check again.")
        if p and not p["fits"]:
            notes.append(f"Not enough free space: {fmt_bytes(p['download_bytes'])} to copy, "
                         f"{fmt_bytes(d.get('free', 0))} free.")
        if st.get("error"):
            notes.append(st["error"])
        info = []
        if ph == "ready" and p:
            if nothing_selected(p["selection"]):
                info.append("Nothing chosen for this device yet: press Choose… next to Playlists or Albums.")
            info += plan_notes(p)
            if not p["rockbox"]:
                info.append(f"{name} has no .rockbox folder, so there are no plays to send.")
            elif not p["scrobbles"]["logging"]:
                info.append(f"No playback log on {name}, so no plays to send. "
                            "Turn on Settings > Playback > Logging on the player.")
        if d.get("ejected"):
            info.append(f"Ejected. It is safe to unplug {name}.")
        self.notes.configure(text="\n".join(notes + info), fg=RED if notes else "gray")

        self._render_connection(st)
        for frame in (self.setup_msg, self.planning, self.plan, self.progress, self.result):
            frame.pack_forget()
        if ph == "setup":
            self.setup_text.configure(text=self.idle_message)
            self.setup_msg.pack(fill="both", expand=True)
        if ph == "planning":
            self.planning.pack(fill="both", expand=True)
            self.spinner.start(12)
            self.plan_step.configure(text=st["step"])
        else:
            self.spinner.stop()
        if ph == "ready" and p:
            self.plan.pack(fill="both", expand=True)
            if self.plan_shown != st["version"]:
                self._render_plan(p)
                self.plan_shown = st["version"]
        if ph in RUNNING:
            self.progress.pack(fill="both", expand=True)
            self._render_progress(st)
        if st.get("result") and ph in ("done", "cancelled"):
            self.result.configure(text="Cancelled" if st["result"].get("cancelled") else "Finished")
            self.result.pack(fill="x")
            self._render_result(st["result"])
        self._render_actions(st)
        self._render_log(st["log"])

    def _render_connection(self, st):
        d, t = st["device"], st.get("transfer") or {}
        link = d.get("link")
        if link:
            value = f"{link['mbps']:.0f} Mb/s" if link.get("mbps") else (
                "SD reader" if link.get("kind") == "card" else "USB" if link.get("kind") == "usb" else "—")
            self._set(self.conn["Link"], value, link["label"],
                      RED if link.get("slow") else GREEN if link.get("mbps") or link.get("kind") == "card" else None)
        else:
            self._set(self.conn["Link"], "…")
        w = d.get("write_bps")
        self._set(self.conn["Card writes"], rate(t.get("write_bps") or w) if (w or t.get("write_bps")) else "…",
                  "this sync" if t.get("write_bps") else "test write")
        self._set(self.conn["Network"], rate(t.get("net_bps")),
                  "this sync" if t.get("net_bps") else "once copying starts")
        if t.get("bottleneck"):
            dev = t["bottleneck"] == "device"
            self._set(self.conn["Limited by"], "The card" if dev else "Network", "slowest link")
        elif link and link.get("slow"):
            self._set(self.conn["Limited by"], "USB link", "~1 MB/s cap", RED)
        elif w:
            self._set(self.conn["Limited by"], "The card", "expected")
        else:
            self._set(self.conn["Limited by"], "…")
        if d.get("free") is not None:
            self._set(self.conn["Free space"], fmt_bytes(d["free"]), f"of {fmt_bytes(d['total'])}")
        else:
            self._set(self.conn["Free space"], "…")

    def _render_plan(self, p):
        s = p["scrobbles"]
        self._set(self.ptile["Plays to send"], str(s["pending"]),
                  f"{s['already']} already sent · {s['short']} too short"
                  + (f" · {s['unknown']} not identified" if s["unknown"] else "") if s["logging"] else "no playback log")
        self._set(self.ptile["Tracks to copy"], str(p["downloads"]),
                  fmt_bytes(p["download_bytes"]) + (f" · about {fmt_duration(p['estimate_s'])}" if p["estimate_s"] else ""))
        self._set(self.ptile["Already on device"], f"{p['on_device']} / {p['tracks_total']}",
                  f"chosen tracks · {p['kept_files']} library files kept")
        self._set(self.ptile["Files to organize"], str(p["moves"]),
                  "into /Music/Artist/Album (Year)" if p["moves"] else "layout is already standard")
        self._set(self.ptile["To remove"], str(p["deletions"] + p["duplicates"] + len(p["stale_playlists"])),
                  f"{p['deletions']} unused synced · {p['duplicates']} duplicates"
                  + (f" · {len(p['stale_playlists'])} old playlists" if p["stale_playlists"] else ""))
        self._set(self.ptile["Album covers"], str(p["covers"]), "cover.jpg for album art" if p["covers"] else "all albums have one")

        def fill(key, rows, total=None):
            tree = self.trees[key]
            tree.delete(*tree.get_children())
            for r in rows:
                tree.insert("", "end", values=r)
            if total and total > len(rows):
                tree.insert("", "end", values=(f"…and {total - len(rows)} more",))
            title = key if not (total or rows) else f"{key} ({total if total is not None else len(rows)})"
            self.tabs.tab(tree.master, text=title)

        fill("Playlists", [(x["name"], x["tracks"], x["new"] or "") for x in p["playlists"]])
        def of(n, total):
            return f"{n} / {total}" if total else str(n)
        fill("Albums", [(x["name"], of(x["on"], x["total"]), of(x["after"], x["total"]), x["why"])
                        for x in p["device_albums"]])
        rows = p["device_albums"]
        server_rows = [x for x in rows if x["on_server"]]
        complete = sum(1 for x in server_rows if x["total"] and x["on"] >= x["total"])
        foreign = len(rows) - len(server_rows)
        summary = [f"{len(server_rows)} on the card ({complete} complete)"]
        if foreign:
            summary.append(f"{foreign} folders not on the server")
        whole = sum(1 for a in p["albums"] if a["whole"])
        single = sum(a["tracks"] for a in p["albums"] if not a["whole"])
        if whole or single:
            summary.append(" and ".join(x for x in (f"{whole} chosen whole" if whole else "",
                                                     f"{single} single tracks chosen" if single else "") if x))
        self.album_summary.configure(text=" · ".join(summary), foreground="")
        fill("Plays", [(x["label"], x["when"]) for x in s["items"]], s["pending"])
        fill("To copy", [(x["label"], fmt_bytes(x["size"])) for x in p["download_items"]], p["downloads"])
        fill("Organize", [(x["from"], x["to"]) for x in p["move_items"]], p["moves"])
        fill("Remove", [(x["label"], "no longer chosen") for x in p["deletion_items"]]
             + [(x["path"], "duplicate copy") for x in p["duplicate_items"]]
             + [(x["path"], "not on the server: kept unless you tick “Also remove”") for x in p["orphan_items"]],
             p["deletions"] + p["duplicates"] + p["orphans"])
        fill("Not on server", [(x,) for x in p["unmatched_items"]], p["unmatched_files"])

    def _render_progress(self, st):
        ph, t = st["phase"], st.get("transfer")
        idx = RUNNING.index(ph)
        for i, lab in enumerate(self.step_labels):
            if i < idx:
                lab.configure(text=f"✓ {STEP_LABELS[i]}", style="StepDone.TLabel")
            elif i == idx:
                lab.configure(text=STEP_LABELS[i], style="StepOn.TLabel")
            else:
                lab.configure(text=STEP_LABELS[i], style="Step.TLabel")
        self.phase_step.configure(text=st["step"])
        frac = t["bytes_done"] / max(t["bytes_total"], 1) if t else 0.0
        self.pct.configure(text=f"{int(frac * 100)}%")
        self.bar["value"] = frac * 1000
        if t:
            n = t["files_done"] + t["failed"]
            self._set(self.stat["Tracks"], f"{n} / {t['files_total']}", f"{t['failed']} failed" if t["failed"] else "",
                      RED if t["failed"] else None)
            self._set(self.stat["Data"], fmt_bytes(t["bytes_done"]), f"of {fmt_bytes(t['bytes_total'])}")
            self._set(self.stat["Speed"], rate(t["rate"]), "last 10 s")
            self._set(self.stat["Time left"], dur(t["eta_s"]))
            self._set(self.stat["Elapsed"], dur(t["elapsed_s"]))
        else:
            for key in self.stat:
                self._set(self.stat[key], "—")
        c = (t or {}).get("current")
        if c:
            self.cur_label.configure(text=c["label"])
            self.cur_path.configure(text=f"{fmt_bytes(c['done'])} of {fmt_bytes(c['size'])}  ·  /{c['path']}")
            self.cur_bar["value"] = 1000 * c["done"] / c["size"] if c["size"] else 0
        else:
            self.cur_label.configure(text="")
            self.cur_path.configure(text="")
            self.cur_bar["value"] = 0

    def _render_result(self, r):
        self._set(self.rtile["Plays sent"], str(r.get("scrobbled", 0)))
        self._set(self.rtile["Tracks copied"], str(r.get("downloaded", 0)),
                  fmt_bytes(r.get("downloaded_bytes", 0)) + (f" · {r['failed']} failed" if r.get("failed") else ""),
                  AMBER if r.get("failed") else None)
        self._set(self.rtile["Files organized"], str(r.get("moved", 0)))
        self._set(self.rtile["Files removed"], str(r.get("deleted", 0)))
        self._set(self.rtile["Playlists written"], str(r.get("playlists", 0)),
                  f"{r['covers']} album covers added" if r.get("covers") else "")
        avg = r.get("downloaded_bytes", 0) / r["elapsed_s"] if r.get("elapsed_s") else 0
        self._set(self.rtile["Time"], dur(r.get("elapsed_s")), f"average {rate(avg)}" if avg else "")

    def _render_actions(self, st):
        ph, p, d = st["phase"], st.get("plan"), st["device"]
        for b in self.btn.values():
            b.pack_forget()
        self.hint.pack_forget()
        self.gone_box.pack_forget()
        self.btn["eject"].configure(text=f"Eject {self.device_name()}")
        can_eject = bool(self.device) and not d.get("ejected")
        show, hint = [], ""
        if ph == "ready" and p:
            if p["nothing_to_do"] and not (p["orphans"] and self.remove_gone.get()):
                hint = "Everything is already in sync." + (" Tick the box to remove the songs the server "
                                                            "no longer has." if p["orphans"] else "")
            else:
                show.append("start")
                self.btn["start"].state(["!disabled"] if p["fits"] else ["disabled"])
                hint = f"Nothing changes on {self.device_name()} until you start."
            show += ["replan"] + (["eject"] if can_eject else []) + ["close"]
        elif ph in RUNNING:
            show = ["cancel"]
            cancelling = self.run.cancel_event.is_set()
            self.btn["cancel"].configure(text="Cancelling…" if cancelling else "Cancel sync")
            self.btn["cancel"].state(["disabled"] if cancelling else ["!disabled"])
            hint = "Cancelling keeps every finished file; the next sync carries on from there."
        elif ph == "planning":
            show = ["close"]
        elif ph == "setup":
            show = ["replan", "close"]
        else:
            show = (["eject"] if can_eject else []) + ["replan", "close"]
        for key in show:
            self.btn[key].pack(side="left", padx=(0, 8))
        if ph == "ready" and p and p["orphans"]:
            self.gone_box.configure(text=f"Also remove {plural(p['orphans'], 'synced song')} the server no longer "
                                         f"has ({fmt_bytes(p['orphan_bytes'])})")
            self.gone_box.pack(side="left", padx=(6, 0))
        if hint:
            self.hint.configure(text=hint)
            self.hint.pack(side="left", padx=(6, 0))

    def _render_log(self, entries):
        if len(entries) < self.log_count:
            self.log_count = 0
        new = entries[self.log_count:]
        if not new:
            return
        at_bottom = self.log.yview()[1] > 0.98
        self.log.configure(state="normal")
        for e in new:
            self.log.insert("end", f"{e['t']}  ", "time")
            self.log.insert("end", e["text"] + "\n", e["level"] if e["level"] != "info" else ())
        self.log.configure(state="disabled")
        self.log_count = len(entries)
        if at_bottom:
            self.log.see("end")

    # ------------------------------------------------ lifecycle

    def bring_to_front(self):
        self.root.lift()
        self.root.attributes("-topmost", True)
        self.root.after(600, lambda: self.root.attributes("-topmost", False))
        self.root.focus_force()


def run(settings: Settings, device: Path | None, server_ref: str | None) -> int:
    win = Window(settings, device, server_ref)
    win.refresh_volumes()
    win.restart()
    win.root.after(100, win.bring_to_front)
    win.root.after(POLL_MS, win.poll)
    if not settings.servers:
        win.root.after(400, lambda: win.server_dialog(None))
    win.root.mainloop()
    return 0
