"""Desktop miner with optional personal and bounty address searches."""
from collections import deque
from dataclasses import asdict, replace
from heapq import nlargest
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
from tempfile import NamedTemporaryFile
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from uuid import uuid4

from . import settings, stratum
from .protocol import unhex
from . import keys as client
from .keys import export_receipt_key as export_key
from .mining import read_public_request
from . import protocol as ref
from . import transport
from .mining_session import Options, opencl_devices, run_session
from .bounty_market import BountyMarket, SearchTarget
from .sdk_mining import V3_NETWORK, SdkMiningNode, SdkNetwork, rpc_hash
from .public_rpc import default_wallet_rpc, wallet_connection, wallet_origin
from .desktop_node import ManagedNode, profile
from .desktop_ui import (ACCENT, BG, CARD, FIELD, FG, MUTED, RAIL, RAIL_ACTIVE, WARNING, NodePane,
                         layout_tiles, layout_toolbar, navigation, scrollable_body, table_scrollbars, workspace)
from .wallet_gui import WalletPane
from .wallet_accounts import WalletAccounts


def save_options(path, options):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False)
    temporary = Path(tmp.name)
    try:
        with tmp:
            json.dump(asdict(options), tmp, indent=2)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def gui_network(manifest=None):
    if manifest is None:
        return V3_NETWORK
    with Path(manifest).open("rb") as stream:
        raw = stream.read(16385)
    if len(raw) > 16384:
        raise ValueError("Select the network.json manifest for the Vanite testnet.")
    data = transport.decode(raw)
    if isinstance(data, dict) and "chain_sha256" in data:
        unhex(data["chain_sha256"], 32)
        genesis = rpc_hash(data.get("genesis"))
        if genesis != V3_NETWORK.chain_id:
            raise ValueError("The manifest belongs to a different network.")
        return V3_NETWORK
    raise ValueError("Expected a Vanite network manifest.")


def initial_options(directory, network):
    settings = directory / network.chain_id.hex() / "desktop-miner.json"
    defaults = Options(node=network.default_rpc, backend="cpu", personal_search=False)
    if settings.is_file():
        options = Options(**json.loads(settings.read_text(encoding="utf-8"))).checked()
        return replace(options, node=options.node or defaults.node)
    return defaults


def read_match(path):
    receipt = transport.decode(path.read_bytes())
    address = unhex(receipt["address"], 20)
    if not ref.mask_match(address, receipt["pattern"]):
        raise ValueError("Address does not match the saved prefix")
    return path, address.hex(), receipt["pattern"]


def recent_matches(receipts, limit=100, *, other_directories=()):
    def entries():
        for directory in (receipts, *other_directories):
            for path in directory.glob("receipt-*.json"):
                yield path.stat().st_mtime_ns, path
    for _, path in nlargest(limit, entries()):
        try:
            yield read_match(path)
        except (OSError, ValueError, TypeError, KeyError):
            continue


HISTORY_LIMIT = 100


class MinerWindow:
    def __init__(self, root, network, directory, url=None, *, overrides=None, bounty_id=None,
                 start_tab="miner", remember_wallet=None, node_directory=None):
        self.root = root
        self.network = network
        self.accounts = WalletAccounts(directory)
        self.account_directory = self.accounts.active_directory()
        self._wallet_paths(self.account_directory)
        self.remember_wallet = remember_wallet
        home = Path.home() / ".vanite-v3" / "full-node" / profile(network)
        self.node_choice = home / "location.json" if node_directory is None else None
        if node_directory is None:
            node_directory = home / "data"
            try:
                saved = Path(json.loads(self.node_choice.read_bytes())["directory"])
                if saved.is_absolute():
                    node_directory = saved
            except (OSError, KeyError, TypeError, ValueError):
                pass
        self.full_node = ManagedNode(network, Path(node_directory).expanduser().resolve())
        self.waiting_solo = False
        self.stop_node_pending = False
        self.solo_origin = None
        self.node_view = None
        self.stop = threading.Event()
        self.search_target = SearchTarget() if isinstance(network, SdkNetwork) else None
        self.marketplace = None
        self.wallet_pane = None
        self.events = queue.Queue(maxsize=256)
        self.thread = None
        self.closing = False
        self.detecting = False
        self.started = 0
        self.samples = deque()
        self.device_name = ""
        self.match_count = 0
        self.candidate_count = 0
        self.blocks = 0
        note = "Start mining for block rewards. Personal vanity search is optional."
        try:
            options = initial_options(self.directory, network)
        except (OSError, TypeError, ValueError):
            options = Options(node=network.default_rpc if isinstance(network, SdkNetwork) else "", personal_search=False)
            note = "Saved settings could not be read. Check the fields before starting."
        options = replace(options, **(overrides or {}), node=options.node if url is None else url).checked()
        if self.search_target and options.auto_claim:
            self.search_target.auto_claim.set()
        if options.mode != "solo":
            note = f"Ready to mine to {options.pool}."
        if bounty_id is not None:
            options = replace(options, personal_search=False, public_request="")
            market = BountyMarket(network, options.node if options.mode == "solo" else "", self.directory,
                                  wallet_rpc=options.wallet_rpc)
            job = market.searchable_listing(bounty_id)
            self.search_target.select(job)
            note = f"Selected bounty {job.ident} ({job.kind} {job.pattern}). Press Start mining to search."
        self.prefix = tk.StringVar(root, options.prefix)
        self.match_kind = tk.StringVar(root, options.match_kind)
        self.personal_search = tk.BooleanVar(root, options.personal_search)
        self.public_request = tk.StringVar(root, options.public_request)
        self.node = tk.StringVar(root, options.node)
        self.wallet_rpc = tk.StringVar(root, options.wallet_rpc or default_wallet_rpc(network))
        self.saved_solo, self.saved_wallet = self.node.get(), self.wallet_rpc.get()
        self.active_wallet_url = self.saved_wallet
        self.mode = tk.StringVar(root, options.mode)
        self.pool_urls = self._pool_urls(options)
        self.last_mode = options.mode
        self.pool = tk.StringVar(root, self.pool_urls.get(options.mode, ""))
        self.rig = tk.StringVar(root, options.rig)
        self.backend = tk.StringVar(root, options.backend.upper())
        self.device = tk.StringVar(root, options.device)
        self.recipient = tk.StringVar(root, options.recipient)
        self.status = tk.StringVar(root, "Idle")
        self.detail = tk.StringVar(root, note)
        self.rate = tk.StringVar(root, "0.00 H/s")
        self.candidates = tk.StringVar(root, "0")
        self.accepted = tk.StringVar(root, "0")
        self.found = tk.StringVar(root, "0")
        self.accepted_label = tk.StringVar(root)
        self.result_label = tk.StringVar(root)
        self.payout = tk.StringVar(root, "")
        self.controls = []
        self._layout(start_tab)
        self._controls()
        self._load_matches()
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.after(150, self._poll)

    def _wallet_paths(self, directory):
        self.directory = Path(directory).expanduser().resolve()
        chain = self.directory / self.network.chain_id.hex()
        self.settings = chain / "desktop-miner.json"
        self.wallet = chain / "vanity" / "wallet"
        self.friend_receipts = chain / "friend-receipts"

    def auto_claim_directories(self):
        if self.search_target.auto_claim.is_set():
            yield self.directory
        if self.accounts.additional.is_dir():
            for address in self.accounts.addresses():
                account = self.accounts.account(address)
                if account != self.directory and initial_options(account, self.network).auto_claim:
                    yield account

    def wallet_rpc_for_account(self, directory):
        if directory == self.directory or self.active_wallet_url != self.saved_wallet:
            return self.wallet_rpc.get()
        return initial_options(directory, self.network).wallet_rpc or default_wallet_rpc(self.network)

    def _load_matches(self):
        self.results.delete(*self.results.get_children())
        try:
            for path, address, pattern in recent_matches(self.wallet / "receipts", HISTORY_LIMIT,
                                                        other_directories=(self.friend_receipts,)):
                self.results.insert("", "end", iid=str(path), values=(pattern, address))
        except OSError as exc:
            self.detail.set(f"Could not load saved matches. {exc}")
        self._results_state()

    def _layout(self, start_tab):
        root = self.root
        self.tabs, sans, mono = workspace(self)

        def label(parent, text="", *, size=10, color=FG, bold=False, fixed=False, **kw):
            return tk.Label(parent, text=text, anchor="w", font=(mono if fixed else sans, size,
                            "bold" if bold else "normal"), bg=parent["bg"], fg=color, **kw)
        if self.search_target is not None:
            self.wallet_pane = WalletPane(self.tabs, self)
            self.tabs.add(self.wallet_pane, text="Wallet")
        self.miner_page = ttk.Frame(self.tabs)
        body = scrollable_body(self.miner_page, padding=2)
        self.tabs.add(self.miner_page, text="Miner")
        body.columnconfigure(0, weight=1)
        body.rowconfigure(4, weight=1)

        mining_header = tk.Frame(body, bg=BG)
        mining_header.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        mode_label = label(mining_header, "Mining mode", size=12, bold=True)
        choices = []
        for mode, title in (("solo", "Solo"), ("tcp", "Pool (TCP)"), ("tls", "Pool (TLS)"),
                            ("search", "Pool + search (TLS)")):
            choice = ttk.Radiobutton(mining_header, text=title, value=mode, variable=self.mode,
                                     command=self._mode_changed)
            choices.append(choice)
        self.controls.extend(choices)
        self.badge = label(mining_header, textvariable=self.status, color=ACCENT, bold=True, padx=12, pady=4)
        self.badge.configure(bg=CARD)
        layout_toolbar(mining_header, mode_label, *choices, self.badge)

        setup = tk.Frame(body, bg=CARD, padx=14, pady=10)
        setup.grid(row=3, column=0, sticky="ew", pady=(0, 10))
        setup.columnconfigure(1, weight=1)
        label(setup, "Backend", size=9, color=MUTED, bold=True).grid(row=0, column=0, sticky="w")
        backend = ttk.Combobox(setup, textvariable=self.backend, values=("CPU", "GPU"), width=8, state="readonly")
        backend.grid(row=1, column=0, sticky="w", padx=(0, 10))
        backend.bind("<<ComboboxSelected>>", lambda _: self._controls())
        device_label = label(setup, "GPU index", size=9, color=MUTED, bold=True)
        device_label.grid(row=0, column=1, sticky="w")
        devices = tk.Frame(setup, bg=CARD)
        devices.grid(row=1, column=1, columnspan=2, sticky="w")
        self.gpu_fields = (device_label, devices)
        self.device_entry = ttk.Entry(devices, textvariable=self.device, width=6)
        self.device_entry.pack(side="left", padx=(0, 8))
        self.detect_button = ttk.Button(devices, text="Detect GPUs…", command=self.detect_devices)
        self.detect_button.pack(side="left")

        search = ttk.Checkbutton(setup, text="Search for a vanity address", variable=self.personal_search,
                                 command=self._controls)
        search.grid(row=2, column=0, columnspan=3, sticky="w", pady=(9, 3))
        self.kind_entry = ttk.Combobox(setup, textvariable=self.match_kind, values=("prefix", "suffix"),
                                       width=8, state="readonly")
        self.kind_entry.grid(row=3, column=0, sticky="ew", padx=(0, 10))
        self.prefix_entry = ttk.Entry(setup, textvariable=self.prefix, style="Code.TEntry")
        self.prefix_entry.grid(row=3, column=1, columnspan=2, sticky="ew")
        request_label = label(setup, "Friend’s public request (leave blank for your own address)", size=9, color=MUTED)
        request_label.grid(row=4, column=0, columnspan=3, sticky="w", pady=(8, 2))
        request = tk.Frame(setup, bg=CARD)
        request.columnconfigure(0, weight=1)
        request.grid(row=5, column=0, columnspan=3, sticky="ew")
        self.request_entry = ttk.Entry(request, textvariable=self.public_request, width=20)
        self.request_entry.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        choose = ttk.Button(request, text="Choose file…", command=self.choose_request)
        choose.grid(row=0, column=1, sticky="ew", padx=(0, 8))
        owner = ttk.Menubutton(request, text="My requests")
        menu = tk.Menu(owner, tearoff=False)
        menu.add_command(label="Create public request…", command=self.create_request)
        menu.add_command(label="Recover returned receipt…", command=self.recover_receipt)
        owner.configure(menu=menu)
        owner.grid(row=0, column=2, sticky="ew")
        self.search_fields = (search, self.kind_entry, self.prefix_entry, request_label, request)
        self.pool_fields = tk.Frame(setup, bg=CARD)
        self.pool_fields.grid(row=6, column=0, columnspan=3, sticky="ew", pady=(9, 2))
        self.pool_fields.columnconfigure(0, weight=1)
        label(self.pool_fields, "Pool URL", size=9, color=MUTED, bold=True).grid(row=0, column=0, sticky="w")
        label(self.pool_fields, "Rig name (optional)", size=9, color=MUTED).grid(row=0, column=1, sticky="w")
        pool_entry = ttk.Entry(self.pool_fields, textvariable=self.pool, width=32, style="Code.TEntry")
        pool_entry.grid(row=1, column=0, sticky="ew", padx=(0, 10))
        rig_entry = ttk.Entry(self.pool_fields, textvariable=self.rig, width=16)
        rig_entry.grid(row=1, column=1, sticky="ew")
        label(setup, "Reward address (blank uses the active wallet)", size=9, color=MUTED, bold=True).grid(
            row=7, column=0, columnspan=3, sticky="w", pady=(8, 2))
        recipient = ttk.Entry(setup, textvariable=self.recipient, style="Code.TEntry")
        recipient.grid(row=8, column=0, columnspan=3, sticky="ew")
        self.controls.extend((backend, self.device_entry, search, self.kind_entry, self.prefix_entry,
                              self.request_entry, choose, recipient, pool_entry, rig_entry))

        action = tk.Frame(body, bg=BG)
        action.grid(row=1, column=0, sticky="ew", pady=(2, 10))
        action.columnconfigure(1, weight=1)
        self.toggle = ttk.Button(action, text="Start mining", style="Go.TButton", command=self.toggle_mining)
        self.toggle.grid(row=0, column=0, rowspan=2, sticky="w", padx=(0, 12))
        self.detail_label = label(action, textvariable=self.detail, justify="left", color=MUTED)
        self.detail_label.grid(row=0, column=1, sticky="sw")
        action.bind("<Configure>", lambda e: self.detail_label.config(
            wraplength=max(140, e.width - self.toggle.winfo_reqwidth() - 18)))
        label(action, textvariable=self.payout, fixed=True, size=9, color=MUTED).grid(row=1, column=1, sticky="nw")

        metrics = tk.Frame(body, bg=BG)
        metrics.grid(row=2, column=0, sticky="ew", pady=(0, 12))
        tiles = []
        for name, var in (("Hashrate", self.rate), ("Candidates", self.candidates),
                          (self.accepted_label, self.accepted), (self.result_label, self.found)):
            tile = tk.Frame(metrics, bg=CARD, padx=10, pady=6)
            tiles.append(tile)
            caption = {"textvariable": name} if isinstance(name, tk.StringVar) else {"text": name}
            label(tile, size=9, color=MUTED, **caption).pack(anchor="w")
            label(tile, textvariable=var, size=15, bold=True, fixed=True).pack(anchor="w")
        layout_tiles(metrics, tiles, gap=2)

        if self.search_target is not None:
            from .bounty_market_gui import MarketplacePane
            self.marketplace = MarketplacePane(self.tabs, self)
            self.tabs.add(self.marketplace, text="Bounties")
        matches = tk.Frame(body, bg=BG)
        matches.grid(row=4, column=0, sticky="nsew")
        matches.columnconfigure(0, weight=1)
        matches.rowconfigure(1, weight=1)
        bar = tk.Frame(matches, bg=BG)
        bar.grid(row=0, column=0, sticky="ew", pady=(3, 6))
        bar.columnconfigure(0, weight=1)
        label(bar, "Saved matches", size=13, bold=True).grid(row=0, column=0, sticky="w")
        self.browse = ttk.Button(bar, text="Open receipt…", command=self.open_receipt)
        self.browse.grid(row=0, column=1, padx=(0, 6))
        self.copy = ttk.Button(bar, text="Copy address", command=self.copy_address)
        self.copy.grid(row=0, column=2, padx=(0, 6))
        self.copy_receipt = ttk.Button(bar, text="Copy receipt path", command=self.copy_receipt_path)
        self.copy_receipt.grid(row=0, column=3, padx=(0, 6))
        self.export = ttk.Button(bar, text="Export key", command=self.export_selected)
        self.export.grid(row=0, column=4)
        table = tk.Frame(matches, bg=FIELD)
        table.grid(row=1, column=0, sticky="nsew")
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        self.results = ttk.Treeview(table, columns=("pattern", "address"), show="headings",
                                    selectmode="browse", height=4)
        self.results.heading("pattern", text="Pattern", anchor="w")
        self.results.heading("address", text="Address", anchor="w")
        self.results.column("pattern", width=125, minwidth=65, stretch=False)
        self.results.column("address", width=340, minwidth=300, stretch=True)
        self.results.grid(row=0, column=0, sticky="nsew")
        table_scrollbars(table, self.results)
        self.results.bind("<<TreeviewSelect>>", lambda event: self._results_state())
        self.empty = label(table, "Saved vanity matches appear here.", color=MUTED)
        self.empty.configure(bg=CARD)
        self.node_pane = NodePane(self.tabs, self)
        self.tabs.add(self.node_pane, text="Full node")
        navigation(self, (("Wallet", self.wallet_pane), ("Miner", self.miner_page),
                          ("Bounties", self.marketplace), ("Full node", self.node_pane)))
        if start_tab == "node":
            self.tabs.select(self.node_pane)
        elif start_tab == "wallet" and self.wallet_pane:
            self.tabs.select(self.wallet_pane)
        elif start_tab == "bounties" and self.marketplace:
            self.tabs.select(self.marketplace)
        else:
            self.tabs.select(self.miner_page)
            (self.prefix_entry if self.personal_search.get() else self.toggle).focus_set()
        self.tabs.bind("<<NotebookTabChanged>>", self._show_tab)
        self._node_tick()
        root.after_idle(self._show_tab)
        self._controls()

    def _show_tab(self, _=None):
        selected = self.tabs.select()
        for path, (title, button) in self.nav_items.items():
            active = selected == path
            if active:
                self.page_title.set(title)
            button.configure(bg=RAIL_ACTIVE if active else RAIL, fg="white" if active else "#c9dcdf",
                             relief="sunken" if active else "flat")
        if self.wallet_pane and selected == str(self.wallet_pane):
            self.wallet_pane.on_show()
        if self.marketplace and selected == str(self.marketplace):
            self.marketplace.on_show()

    def _mode_changed(self):
        if self.last_mode in self.pool_urls:
            self.pool_urls[self.last_mode] = self.pool.get()
        self.last_mode = self.mode.get()
        if self.last_mode != "solo":
            self.pool.set(self.pool_urls[self.last_mode])
            if self.search_target and self.last_mode != "search":
                self.search_target.select(None)
        self._controls()
        self.accepted.set("0")
        self.found.set("0")
        self.detail.set("Ready to start " + ("solo mining." if self.last_mode == "solo" else "pool mining."))

    @staticmethod
    def _pool_urls(options):
        urls = dict(stratum.ENDPOINTS)
        if options.pool and options.mode in urls:
            urls[options.mode] = options.pool
        return urls

    def _controls(self):
        solo = self.mode.get() == "solo"
        for index, field in enumerate(self.search_fields):
            if self.mode.get() in ("solo", "search") and (index == 0 or self.personal_search.get()):
                field.grid()
            else:
                field.grid_remove()
        if solo:
            self.pool_fields.grid_remove()
        else:
            self.pool_fields.grid()
        self.accepted_label.set("Accepted blocks" if solo else "Accepted shares")
        self.result_label.set({"solo": "Vanity matches", "search": "Search matches"}.get(self.mode.get(), "Rejected shares"))
        for widget in self.controls:
            widget.state(["disabled"] if self.thread or self.waiting_solo else ["!disabled"])
        for widget in self.gpu_fields:
            if self.backend.get() == "GPU":
                widget.grid()
            else:
                widget.grid_remove()
        self.detect_button.state(["disabled"] if self.thread or self.detecting else ["!disabled"])
        if not self.personal_search.get():
            self.prefix_entry.state(["disabled"])
            self.request_entry.state(["disabled"])
            self.kind_entry.state(["disabled"])

    def market_busy(self):
        return bool(self.marketplace and self.marketplace.busy)

    def market_wallet_busy(self, directory=None):
        if not self.marketplace or "wallet" not in self.marketplace.busy:
            return False
        signer = self.marketplace.active_claim[0] if self.marketplace.active_claim else self.directory
        return directory is None or signer == directory

    def toggle_node(self):
        if self.full_node.running:
            if self.market_wallet_busy() or (self.wallet_pane and self.wallet_pane.busy == "transaction"):
                messagebox.showinfo("Full node", "Let the current wallet transaction finish before stopping the node.",
                                    parent=self.root)
                return
            self.waiting_solo = False
            state, _ = self.full_node.snapshot()
            if self.thread and self.solo_origin and self.solo_origin == state.url:
                self.stop_node_pending = True
                self.stop.set()
                self._state("Stopping", "Finishing solo work before stopping the full node.")
            else:
                self.full_node.stop()
                if not self.thread:
                    self.toggle.configure(text="Start mining")
                    self._controls()
        else:
            try:
                self.full_node.start()
            except (OSError, ValueError) as exc:
                messagebox.showerror("Could not start node", str(exc), parent=self.root)
        self._node_tick()

    def choose_node_folder(self):
        if self.full_node.running:
            return
        parent = filedialog.askdirectory(parent=self.root, title="Choose a parent folder for blockchain data")
        if parent:
            directory = Path(parent).resolve() / ("vanite-node-" + profile(self.network))
            try:
                if self.node_choice:
                    self.node_choice.parent.mkdir(parents=True, exist_ok=True)
                    client.replace_private(self.node_choice, json.dumps({"directory": str(directory)}).encode())
            except OSError as exc:
                messagebox.showerror("Node data folder", str(exc), parent=self.root)
                return
            self.full_node.directory = directory
            self._node_tick()

    def _node_tick(self):
        if self.stop_node_pending and not self.thread and not self.market_wallet_busy() and not (
            self.wallet_pane and self.wallet_pane.busy == "transaction"
        ):
            self.stop_node_pending = False
            self.full_node.stop()
        state, lines = self.full_node.snapshot(detailed=self.node_pane.verbose.get())
        running = self.full_node.running
        self.node_pane.render(state, lines, running)
        if self.closing:
            return
        local = state.url if state.ready and running and not self.stop_node_pending else ""
        solo, wallet = local or self.saved_solo, local or self.saved_wallet
        if self.node.get() != solo:
            self.node.set(solo)
            if self.solo_origin and self.thread and not self.stop.is_set():
                self.waiting_solo = running and state.phase != "Stopping" and not self.stop_node_pending
                self.stop.set()
                self._state("Switching node", "Finishing the current batch before changing solo work.")
        if wallet != self.active_wallet_url and not self.market_busy() and not (self.wallet_pane and self.wallet_pane.busy):
            self.active_wallet_url = wallet
            self.wallet_rpc.set(wallet)
            if self.wallet_pane:
                self.wallet_pane.reset(same_wallet=True)
            if self.marketplace:
                self.marketplace.reset_view()
                if self.marketplace.winfo_ismapped():
                    self.marketplace.on_show()
        source = ("Local full node" if local and self.active_wallet_url == local else
                  "Public wallet RPC" if self.active_wallet_url == "https://rpc.vanite.org" else "Configured wallet RPC")
        if self.connection_label.get() != source:
            self.connection_label.set(source)
        if self.waiting_solo and not self.thread:
            if local:
                self.waiting_solo = False
                self.toggle_mining()
            elif not running or state.phase == "Stopping":
                self.waiting_solo = False
                self.toggle.configure(text="Start mining")
                self._state("Stopped", "The local node stopped before mining could resume.")
                self._controls()
            else:
                self.toggle.configure(text="Cancel queued mining")
                self._state("Waiting for node", "Solo mining will start when the local node is synced.")
                self._controls()

    def set_auto_claim(self, enabled):
        options = initial_options(self.directory, self.network)
        save_options(self.settings, replace(options, auto_claim=enabled))
        if enabled:
            self.search_target.auto_claim.set()
        else:
            self.search_target.auto_claim.clear()

    def select_wallet(self, directory):
        accounts = WalletAccounts(directory)
        selected = accounts.active_directory()
        self.accounts, self.account_directory = accounts, selected
        self._use_mining_account(selected)
        self.wallet_pane.reset()
        if self.remember_wallet:
            try:
                self.remember_wallet(self.accounts.directory)
            except OSError:
                messagebox.showinfo("Wallet opened", "The selected wallet could not be saved as the startup wallet.",
                                    parent=self.root)

    def sync_mining_account(self):
        if (self.directory == self.account_directory or self.closing or self.thread or self.waiting_solo or self.market_busy()
                or (self.wallet_pane and self.wallet_pane.busy in ("transaction", "files"))):
            return
        self._use_mining_account(self.account_directory)

    def _use_mining_account(self, directory):
        self._wallet_paths(directory)
        if self.search_target:
            self.search_target.auto_claim.clear()
        try:
            if self.settings.is_file():
                options = initial_options(self.directory, self.network)
                self.saved_solo = options.node
                self.saved_wallet = options.wallet_rpc or default_wallet_rpc(self.network)
            else:
                options = Options(node=self.saved_solo, wallet_rpc=self.saved_wallet, mode=self.mode.get(),
                                  pool=self.pool.get(), rig=self.rig.get(), backend=self.backend.get().lower(),
                                  device=self.device.get())
                save_options(self.settings, options)
            self.pool_urls = self._pool_urls(options)
            if self.search_target and options.auto_claim:
                self.search_target.auto_claim.set()
            self.mode.set(options.mode)
            self.last_mode = options.mode
            self.pool.set(self.pool_urls.get(options.mode, ""))
            self.rig.set(options.rig)
            self._controls()
        except (OSError, TypeError, ValueError):
            self.detail.set("Check node settings for this wallet before mining.")
        self.recipient.set("")
        self.public_request.set("")
        self.payout.set("")
        if self.search_target:
            self.search_target.select(None)
        self._load_matches()
        if self.marketplace:
            self.marketplace.reset_view()
            self.marketplace.load_auto_claims()
            if self.marketplace.winfo_ismapped():
                self.marketplace.on_show()
        self._node_tick()

    def node_settings(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("Vanite node settings")
        dialog.transient(self.root)
        dialog.grab_set()
        pane = ttk.Frame(dialog, padding=16)
        pane.pack(fill="both", expand=True)
        pane.columnconfigure(0, weight=1)
        address = tk.StringVar(dialog, self.saved_solo)
        wallet = tk.StringVar(dialog, self.saved_wallet)
        note = tk.StringVar(dialog, "Desktop uses these connections until its own full node is synced. Your wallet signs locally.")
        ttk.Label(pane, text="Solo mining node RPC URL").grid(row=0, column=0, columnspan=2, sticky="w")
        entry = ttk.Entry(pane, textvariable=address, width=48)
        entry.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(4, 8))
        entry.focus_set()
        ttk.Label(pane, text="Wallet and bounty RPC URL").grid(row=2, column=0, columnspan=2, sticky="w")
        ttk.Entry(pane, textvariable=wallet, width=48).grid(row=3, column=0, columnspan=2, sticky="ew", pady=(4,8))
        ttk.Label(pane, textvariable=note, wraplength=390).grid(row=4, column=0, columnspan=2, sticky="w", pady=(0, 8))

        def apply():
            if self.thread or self.waiting_solo or self.market_busy() or (self.wallet_pane and self.wallet_pane.busy):
                note.set("Stop mining and let the current wallet and bounty actions finish before changing nodes.")
                return
            try:
                rpc = transport.public_origin(address.get().strip() or self.network.default_rpc)
                wallet_url = wallet_origin(wallet.get().strip() or default_wallet_rpc(self.network))
                try:
                    options = initial_options(self.directory, self.network)
                except (OSError, TypeError, ValueError):
                    options = Options(backend="cpu", personal_search=False)
                save_options(self.settings, replace(options, node=rpc, wallet_rpc=wallet_url))
            except (OSError, ValueError) as exc:
                note.set(str(exc))
                return
            self.saved_solo, self.saved_wallet = rpc, wallet_url
            self._node_tick()
            if self.search_target:
                self.search_target.select(None)
            if self.marketplace:
                self.marketplace.reset_view()
            if self.wallet_pane:
                self.wallet_pane.reset()
            self._show_tab()
            dialog.destroy()

        ttk.Button(pane, text="Cancel", command=dialog.destroy).grid(row=5, column=0, sticky="w")
        ttk.Button(pane, text="Save connection", style="Go.TButton", command=apply).grid(
            row=5, column=1, sticky="e")
        dialog.bind("<Escape>", lambda _: dialog.destroy())

    def detect_devices(self):
        if self.detecting or self.thread:
            return
        self.detecting = True
        self._controls()
        self.detail.set("Looking for OpenCL devices…")

        def detect():
            try:
                devices = opencl_devices(settings.worker_path())
                self.events.put({"event": "devices", "devices": devices})
            except (OSError, ValueError) as exc:
                self.events.put({"event": "devices", "error": str(exc)})

        threading.Thread(target=detect, name="vanite-opencl-devices", daemon=True).start()

    def _results_state(self):
        selected = self.results.selection()
        friend = selected and Path(selected[0]).parent == self.friend_receipts
        for widget, visible in ((self.copy, selected), (self.copy_receipt, friend), (self.export, selected and not friend)):
            widget.state(["!disabled"] if visible else ["disabled"])
            if visible:
                widget.grid()
            else:
                widget.grid_remove()
        if self.results.get_children():
            self.empty.place_forget()
        else:
            self.empty.place(relx=0.5, rely=0.58, anchor="center")

    def _state(self, status, detail, warn=False):
        self.status.set(status)
        self.detail.set(detail)
        self.badge.configure(fg=WARNING if warn else ACCENT)

    def toggle_mining(self, *, bounty=None):
        if self.waiting_solo and bounty is None:
            self.waiting_solo = False
            self.toggle.configure(text="Stop mining" if self.thread else "Start mining")
            self._state("Stopping" if self.thread else "Idle", "Queued solo mining cancelled.")
            self._controls()
            return
        if self.thread:
            self.stop.set()
            self.toggle.state(["disabled"])
            self._state("Stopping", "Finishing the current batch and saving results.")
            return
        if self.directory != self.account_directory and not self.waiting_solo:
            self.sync_mining_account()
            if self.directory != self.account_directory:
                self._state("Waiting for wallet", "The previous address is finishing a wallet or bounty action.")
                return
        try:
            if bounty is not None and self.mode.get() not in ("solo", "search"):
                raise ValueError("Choose Solo or Pool + search (TLS) on the Miner tab to search for a bounty.")
            options = Options(self.prefix.get(), self.saved_solo, self.backend.get(),
                              self.device.get(), self.recipient.get(), self.personal_search.get(),
                              self.public_request.get(), self.match_kind.get(), self.mode.get(),
                              self.pool.get(), self.rig.get(), self.saved_wallet,
                              auto_claim=bool(self.search_target and self.search_target.auto_claim.is_set())).checked()
            save_options(self.settings, options)
        except (OSError, ValueError) as exc:
            self._state("Check settings", str(exc), True)
            return
        self.personal_search.set(options.personal_search)
        if options.mode != "solo":
            self.pool.set(options.pool)
        if bounty is not None:
            self.search_target.select(bounty)
        if options.mode == "solo" and self.full_node.running and not self.full_node.snapshot()[0].ready:
            self.waiting_solo = True
            self._node_tick()
            return
        options = replace(options, node=self.node.get(), wallet_rpc=self.active_wallet_url)
        self.solo_origin = options.node if options.mode == "solo" else None
        self.stop.clear()
        self.samples.clear()
        self.started = time.monotonic()
        self.samples.append((self.started, 0))
        self.candidate_count = self.match_count = self.blocks = 0
        for var in (self.candidates, self.accepted, self.found):
            var.set("0")
        self.device_name = ""
        self.rate.set("0.00 H/s")
        self.payout.set("")
        self._state("Connecting", "Checking the node’s testnet identity and sync status." if options.mode == "solo"
                    else f"Connecting to {options.pool}.")
        self.toggle.configure(text="Stop mining")
        self.thread = threading.Thread(target=self._work, args=(options,), name="vanity-miner")
        self._controls()
        self.thread.start()

    def _work(self, options):
        try:
            job = self.search_target.get() if self.search_target else None
            listing = options.node if options.mode == "solo" else ""
            if job and BountyMarket(self.network, listing, self.directory,
                                    wallet_rpc=options.wallet_rpc).searchable_listing(job.ident) != job:
                raise ValueError("The selected bounty changed. Refresh the marketplace and choose it again.")
            stats = run_session(self.network, self.directory, options, self.stop, self.events.put, self.search_target,
                                bounty_node=lambda: wallet_connection(self.network, self.active_wallet_url))
            self.events.put({"event": "finished", "stats": stats})
        except Exception as exc:
            self.events.put({"event": "finished", "error": str(exc)})

    def _mining_detail(self):
        if self.mode.get() in ("tcp", "tls"):
            return f"{self.pool.get()} · {self.device_name}"
        job = self.search_target.get() if self.search_target else None
        if job:
            mode = f"Bounty {job.kind} {job.pattern}"
        elif self.personal_search.get():
            mode = "Friend’s vanity search" if self.public_request.get() else "Personal vanity search"
        else:
            mode = "Pool shares" if self.mode.get() == "search" else "Blocks only"
        if self.mode.get() == "search":
            return f"{self.pool.get()} · {mode} · {self.device_name}"
        return f"{mode} · {self.device_name}"

    def _event(self, event):
        kind = event["event"]
        stopping = self.stop.is_set()
        if kind == "devices":
            self.detecting = False
            self._controls()
            if self.closing or self.thread:
                return
            devices = event.get("devices") or []
            if not devices:
                self.detail.set(event.get("error") or "No OpenCL GPUs detected. Choose CPU to mine.")
                return
            indexes = {d["index"] for d in devices}
            choices = "\n".join(f"{d['index']}  {d['name']}" for d in devices)
            selected = simpledialog.askinteger("Select an OpenCL GPU", f"{choices}\n\nGPU index", parent=self.root,
                                               initialvalue=min(indexes))
            if selected in indexes:
                self.device.set(str(selected))
                self.backend.set("GPU")
                self.detail.set(f"OpenCL GPU {selected} selected.")
                self._controls()
            elif selected is not None:
                self.detail.set("No GPU has that index.")
            else:
                self.detail.set("GPU selection was cancelled.")
        elif kind in ("bounty_match", "bounty_unavailable", "bounty_check_delayed", "search_changed"):
            self.marketplace.mining_event(event)
        elif kind == "friend_complete":
            self.personal_search.set(False)
        elif kind == "vanity_match":
            path = event["receipt"]
            if not self.results.exists(path):
                self.results.insert("", 0, iid=path, values=(event["pattern"], event["address"]))
                rows = self.results.get_children()
                if len(rows) > HISTORY_LIMIT:
                    self.results.delete(rows[-1])
                if not self.results.selection():
                    self.results.selection_set(path)
                self._results_state()
            self.match_count += 1
            self.found.set(f"{self.match_count:,}")
        elif kind == "connected":
            self.payout.set("Reward  0x" + event["recipient"])
            if not stopping:
                self._state("Starting", f"Connected to {event['node']}. Starting the worker.")
        elif kind == "worker_ready":
            self.device_name = event["metadata"].get("device", self.backend.get())
            if not stopping:
                self._state("Mining", self._mining_detail())
        elif kind == "mining_retry" and not stopping:
            hint = " Check the GPU index or try CPU." if not self.device_name and self.backend.get() == "GPU" else ""
            self._state("Retrying", f"{event['error']} · Retrying in {event['retry_seconds']}s.{hint}", True)
        elif kind in ("mining_batch", "finished"):
            stats = event if kind == "mining_batch" else event.get("stats")
            if stats:
                self.candidate_count = stats["candidates"]
                self.blocks = stats["blocks_accepted"]
                self.match_count = stats["vanity_deliveries"]
                self.candidates.set(f"{self.candidate_count:,}")
                self.accepted.set(f"{stats.get('shares_accepted', self.blocks):,}")
                result = self.match_count if self.mode.get() in ("solo", "search") else stats["shares_rejected"]
                self.found.set(f"{result:,}")
            if kind == "finished":
                self.thread.join()
                self.thread = None
                self.rate.set("0.00 H/s")
                self.toggle.configure(text="Start mining")
                self.toggle.state(["!disabled"])
                self._controls()
                if "error" in event:
                    self._state("Stopped", event["error"], True)
                else:
                    self._state("Stopped", "Mining stopped.")
            elif not stopping:
                self._state("Mining", self._mining_detail())

    def _poll(self):
        for _ in range(256):
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            self._event(event)
        self.sync_mining_account()
        self._node_tick()
        if self.closing and self.thread is None and not self.market_busy() and not (self.wallet_pane and self.wallet_pane.busy):
            if self.full_node.running:
                self.full_node.stop()
            else:
                self.root.destroy()
                return
        if self.thread:
            now = time.monotonic()
            self.samples.append((now, self.candidate_count))
            while len(self.samples) > 2 and self.samples[1][0] <= now - 5:
                self.samples.popleft()
            start, count = self.samples[0]
            rate = (self.candidate_count - count) / max(0.001, now - start)
            units = ((1e12, "TH/s"), (1e9, "GH/s"), (1e6, "MH/s"), (1e3, "kH/s"), (1, "H/s"))
            scale, unit = next((s, u) for s, u in units if rate >= s or s == 1)
            self.rate.set(f"{rate / scale:.2f} {unit}")
        self.root.after(150, self._poll)

    def copy_address(self):
        selected = self.results.selection()
        if selected:
            self.root.clipboard_clear()
            self.root.clipboard_append("0x" + self.results.item(selected[0], "values")[1].removeprefix("0x"))

    def copy_receipt_path(self):
        selected = self.results.selection()
        if selected:
            self.root.clipboard_clear()
            self.root.clipboard_append(str(Path(selected[0]).resolve()))
            self.detail.set("Receipt path copied. Send the receipt file to the request owner.")

    def choose_request(self):
        chosen = filedialog.askopenfilename(parent=self.root, title="Choose your friend’s public request",
                                            filetypes=[("Public request", "*.json")])
        if not chosen:
            return
        try:
            request = read_public_request(chosen)
        except (OSError, ValueError, TypeError, KeyError):
            messagebox.showerror("Invalid public request", "Choose the public-request.json sent by the owner.",
                                 parent=self.root)
            return
        self.public_request.set(chosen)
        self.prefix.set(request["mask"])
        self.match_kind.set("prefix")
        self.personal_search.set(True)
        self._controls()
        self.prefix_entry.focus_set()

    def create_request(self):
        parent = filedialog.askdirectory(parent=self.root, title="Choose where to create a private request folder")
        if not parent:
            return
        directory = Path(parent) / ("vanite-request-" + uuid4().hex[:12])
        try:
            pattern = self.prefix.get().strip().lower().removeprefix("0x")
            opts = Options(prefix=pattern, match_kind=self.match_kind.get(), personal_search=True).checked()
            client.create(directory, mask=opts.mask)
            public_file = directory / "public-request.json"
            self.root.clipboard_clear()
            self.root.clipboard_append(str(public_file))
            messagebox.showinfo("Request created", f"Share {public_file} for the approved mask {opts.mask}.\n\n"
                                "The public file path was copied. Keep the original folder private for recovery. "
                                "Create a fresh request for each additional address.", parent=self.root)
        except (OSError, ValueError) as exc:
            messagebox.showerror("Could not create request", str(exc), parent=self.root)

    def recover_receipt(self):
        folder = filedialog.askdirectory(parent=self.root, title="Select your original private request folder")
        if not folder:
            return
        receipt = filedialog.askopenfilename(parent=self.root, title="Select the receipt returned by your finder",
                                             filetypes=[("Vanity receipt", "*.json")])
        if not receipt:
            return
        try:
            path = export_key(Path(folder), Path(receipt))
            messagebox.showinfo("Vanity key recovered", f"Your verified private key was saved to\n\n{path}", parent=self.root)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            messagebox.showerror("Could not recover receipt", str(exc), parent=self.root)

    def open_receipt(self):
        directory = self.wallet / "receipts"
        chosen = filedialog.askopenfilename(parent=self.root, initialdir=directory if directory.is_dir() else self.directory,
                                            title="Open a saved vanity match",
                                            filetypes=[("Vanity receipt", "receipt-*.json")])
        if not chosen:
            return
        try:
            path, address, pattern = read_match(Path(chosen))
            if not self.results.exists(str(path)):
                self.results.insert("", 0, iid=str(path), values=(pattern, address))
            self.results.selection_set(str(path))
            self.results.see(str(path))
            self._results_state()
        except (OSError, ValueError, TypeError, KeyError):
            messagebox.showerror("Could not open receipt", "Choose a valid vanity match receipt.", parent=self.root)

    def export_selected(self):
        selected = self.results.selection()
        if not selected:
            return
        try:
            receipt = Path(selected[0]).resolve()
            wallet = self.wallet
            if receipt.is_relative_to(self.directory):
                parts = receipt.relative_to(self.directory).parts
                if len(parts) == 5 and re.fullmatch(r"[0-9a-f]{64}", parts[0]) and parts[1:4] == ("vanity", "wallet", "receipts"):
                    wallet = receipt.parent.parent
            path = export_key(wallet, receipt)
            if messagebox.askyesno("Vanity key saved", f"The private key is saved at\n\n{path}\n\nOpen its folder?",
                                   parent=self.root):
                if os.name == "nt":
                    os.startfile(path.parent)
                else:
                    subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path.parent)])
        except (OSError, ValueError, TypeError, KeyError):
            messagebox.showerror("Could not export key", "Check that this receipt belongs to the local vanity wallet "
                                 "and that its key file and export directory are accessible.", parent=self.root)

    def close(self):
        self.waiting_solo = False
        if self.wallet_pane:
            self.wallet_pane.shutdown()
        if self.marketplace:
            self.marketplace.shutdown()
        if self.thread or self.full_node.running or self.market_busy() or (self.wallet_pane and self.wallet_pane.busy):
            self.closing = True
            if self.thread and not self.stop.is_set():
                self.toggle_mining()
        else:
            self.root.destroy()


def launch(manifest, directory, url=None, *, overrides=None, bounty_id=None, start_tab="miner",
           remember_wallet=None, start_mining=False, node_directory=None):
    root = tk.Tk()
    try:
        network = gui_network(manifest)
    except (OSError, ValueError) as exc:
        root.withdraw()
        messagebox.showerror("Vanite Miner", str(exc), parent=root)
        root.destroy()
        return
    try:
        window = MinerWindow(root, network, directory, url, overrides=overrides, bounty_id=bounty_id,
                             start_tab=start_tab, remember_wallet=remember_wallet, node_directory=node_directory)
        if start_mining:
            root.after_idle(window.toggle_mining)
    except Exception:
        root.destroy()
        raise
    root.mainloop()
