"""Tk controls for on-chain bounty discovery and the miner's local claim wallet."""
import queue
import re
import threading
import time
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

from . import settings
from .bounty_market import Bounty, BountyMarket, MIN_SEARCH_BLOCKS, coins
from .ledger import parse_coins


class MarketplacePane(ttk.Frame):
    def __init__(self, parent, window):
        super().__init__(parent)
        self.window = window
        self.head = self.cursor = None
        self.jobs = {}
        self.address = ""
        self.busy = set()
        self.replies = queue.Queue()
        self.cancel = threading.Event()
        self.loaded = False
        self.follow_head = False
        self.last_read = 0
        self.last_url = None
        self.mine = tk.BooleanVar(self)
        self.include_closed = tk.BooleanVar(self)
        self.summary = tk.StringVar(self, "Open the marketplace to read on-chain bounties.")
        self.activity = tk.StringVar(self, "")
        self.wallet_status = tk.StringVar(self, "")
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)
        bar = ttk.Frame(self)
        bar.grid(sticky="ew")
        ttk.Button(bar, text="Post bounty…", style="Go.TButton", command=self.post).pack(side="left", padx=(0, 8))
        ttk.Button(bar, text="Find by ID…", command=self.lookup).pack(side="left")
        self.refresh_button = ttk.Button(bar, text="Refresh", command=self.refresh)
        self.refresh_button.pack(side="right")
        filters = ttk.Frame(self)
        filters.grid(row=1, sticky="ew", pady=(12, 5))
        self.mine_only = ttk.Checkbutton(filters, text="My bounties", variable=self.mine, command=self.filters_changed)
        self.mine_only.pack(side="left", padx=(0, 12))
        self.closed_toggle = ttk.Checkbutton(filters, text="Include closed", variable=self.include_closed,
                                             command=self.filters_changed)
        self.closed_toggle.pack(side="left")
        self.more = ttk.Button(filters, text="Next page", command=lambda: self.refresh(more=True))
        self.more.pack(side="right")

        listing = ttk.Frame(self)
        listing.grid(row=2, column=0, sticky="nsew")
        listing.columnconfigure(0, weight=1)
        listing.rowconfigure(0, weight=1)
        columns = ("pattern", "kind", "status", "amount", "refund")
        self.table = ttk.Treeview(listing, columns=columns, show="headings", selectmode="browse", height=4)
        for name, title, width in zip(columns, ("Pattern", "Match type", "Status", "VNTE reward", "Refund block"),
                                      (140, 90, 102, 120, 110)):
            self.table.heading(name, text=title, anchor="w")
            self.table.column(name, width=width, minwidth=55, anchor="w", stretch=name in ("pattern", "status"))
        self.table.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(listing, command=self.table.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.table.configure(yscrollcommand=scroll.set)
        self.empty = ttk.Label(self.table, style="Panel.TLabel")
        buttons = ttk.Frame(self)
        buttons.grid(row=3, column=0, sticky="ew", pady=(9, 5))
        for text, fn in (("Search selected", self.search), ("Claim match…", self.claim)):
            ttk.Button(buttons, text=text, command=fn).pack(side="left", padx=(0, 6))
        other = ttk.Menubutton(buttons, text="More actions")
        menu = tk.Menu(other, tearoff=False)
        for text, fn in (("Copy bounty ID", self.copy_id), ("Recover buyer key", self.recover),
                         ("Stop bounty search", self.stop_search)):
            menu.add_command(label=text, command=fn)
        other.configure(menu=menu)
        other.pack(side="right")
        for row, var in ((4, self.summary), (5, self.activity), (6, self.wallet_status)):
            line = ttk.Label(self, textvariable=var, style="Muted.TLabel", wraplength=600)
            line.grid(row=row, column=0, sticky="ew")
            line.bind("<Configure>", lambda event, label=line: label.configure(wraplength=max(180, event.width)))
            var.trace_add("write", lambda *_, label=line, value=var: label.grid() if value.get() else label.grid_remove())
            if not var.get():
                line.grid_remove()
        self.more.state(["disabled"])
        self.after(120, self._poll)
        self.after(15000, self._refresh_visible)

    def market(self):
        return BountyMarket(self.window.network, "", self.window.directory, wallet_rpc=self.window.wallet_rpc.get())

    def on_show(self):
        if not self.loaded or self.last_url != self.window.wallet_rpc.get() or (self.follow_head and time.monotonic() - self.last_read >= 15):
            self.refresh()

    def filters_changed(self):
        self.refresh()

    def reset_view(self):
        self.head = self.cursor = None
        self.jobs.clear()
        self.loaded = self.follow_head = False
        self.address = ""
        self.activity.set("")
        self.wallet_status.set("")
        self.summary.set("Open the marketplace to read on-chain bounties.")
        self.table.delete(*self.table.get_children())
        self.empty.place_forget()
        self.more.state(["disabled"])

    def _refresh_visible(self):
        if self.cancel.is_set():
            return
        if self.winfo_ismapped() and self.follow_head:
            self.refresh()
        self.after(15000, self._refresh_visible)

    def run_task(self, kind, work, success):
        if kind in self.busy or self.cancel.is_set():
            return False
        self.busy.add(kind)
        def run():
            try:
                value = work()
            except Exception as exc:
                self.replies.put((kind, None, str(exc), success))
            else:
                self.replies.put((kind, value, None, success))
        threading.Thread(target=run, name="market-" + kind, daemon=True).start()
        return True

    def _poll(self):
        while not self.replies.empty():
            kind, value, error, callback = self.replies.get_nowait()
            self.busy.discard(kind)
            if self.cancel.is_set():
                continue
            if kind == "read":
                self.mine_only.state(["!disabled"])
                self.closed_toggle.state(["!disabled"])
            if error:
                (self.wallet_status if kind == "wallet" else self.summary).set(error)
            else:
                callback(value)
        if not self.cancel.is_set() or self.busy:
            self.after(120, self._poll)

    def shutdown(self):
        self.cancel.set()

    def refresh(self, more=False, ident=None):
        if "read" in self.busy or (more and not self.cursor):
            return
        try:
            market = self.market()
        except ValueError as exc:
            self.summary.set(str(exc))
            return
        old_head, old_cursor = self.head, self.cursor
        mine, include_closed = self.mine.get(), self.include_closed.get()
        self.last_url = self.window.wallet_rpc.get()
        self.summary.set("Reading bounties from the selected chain…")
        def read():
            if mine or ident:
                head = market.node.tip()
                ids = [ident] if ident else market.local_ids()
                jobs = []
                owned = set(market.local_ids(buyers_only=True))
                for key in ids:
                    if self.cancel.is_set():
                        break
                    record = market.node.rpc("vanity_bounty", key, head["hash"])
                    if record is None and key in owned:
                        record = market.transact("show", ident=key, cancel=self.cancel)
                    if record is not None:
                        jobs.append(Bounty.from_record(key, record))
                cursor = None
            else:
                head, cursor = (old_head, old_cursor) if more else (None, None)
                for _ in range(4):
                    head, jobs, cursor = market.page(head, cursor)
                    if not include_closed:
                        jobs = [job for job in jobs if job.status == "open"]
                    if jobs or not cursor or self.cancel.is_set():
                        break
            if mine and not ident and not include_closed:
                jobs = [job for job in jobs if job.status == "open"]
            address, _ = settings.local_wallet(market.directory)
            try:
                wallet_head = head if market.node is market.wallet_node else market.wallet_node.tip()
                free = market.wallet_node.rpc("vanity_account", "0x" + address, wallet_head["hash"])["free"]
            except (OSError, ValueError):
                free = None
            return head, jobs, cursor, address, free, set(market.local_ids(matches_only=True))
        def display(result):
            head, jobs, cursor, address, free, matches = result
            selected = self.table.selection()
            self.head, self.cursor, self.address = head, cursor, "0x" + address
            self.loaded, self.follow_head, self.last_read = True, not (more or ident), time.monotonic()
            self.table.delete(*self.table.get_children())
            if jobs:
                self.empty.place_forget()
            else:
                self.empty.configure(text="No matching bounties" if mine or include_closed or ident else "No open bounties")
                self.empty.place(relx=0.5, rely=0.55, anchor="center")
            self.jobs = {j.ident: j for j in jobs}
            for j in jobs:
                status = "Claimed" if j.status == "paid" else j.status.capitalize()
                if j.status == "open":
                    if not j.searchable(head["height"]):
                        status = "Closing"
                    elif j.ident in matches:
                        status = "Match saved"
                self.table.insert("", "end", iid=j.ident, values=(j.pattern, j.kind, status, coins(j.amount), f"{j.refund:,}"))
            if selected and selected[0] in self.jobs:
                self.table.selection_set(selected[0])
            elif len(jobs) == 1:
                self.table.selection_set(jobs[0].ident)
            self.more.state(["!disabled"] if cursor else ["disabled"])
            if not jobs and cursor:
                count = "No visible listings on these pages. Choose Next page to continue"
            else:
                count = ("1 listing" if len(jobs) == 1 else f"{len(jobs)} listings") if jobs else "No bounties in this view"
            if ident and jobs:
                count = f"Showing bounty {ident[:14]}…"
            funds = f"Finder balance {coins(free)} test VNTE." if free is not None else "Local finder balance unavailable."
            self.summary.set(f"{count} at block {head['height']:,}. {funds}")
        if self.run_task("read", read, display):
            self.mine_only.state(["disabled"])
            self.closed_toggle.state(["disabled"])

    def selected(self):
        selection = self.table.selection()
        if not selection:
            self.activity.set("Select a bounty in the list first.")
            return None
        return self.jobs[selection[0]]

    def lookup(self):
        ident = simpledialog.askstring("Find bounty", "Full 0x bounty ID", parent=self)
        if ident:
            from .sdk_mining import rpc_hash
            try:
                self.refresh(ident="0x" + rpc_hash(ident.strip()).hex())
            except ValueError as exc:
                self.summary.set(str(exc))

    def copy_id(self):
        job = self.selected()
        if job:
            self.clipboard_clear()
            self.clipboard_append(job.ident)

    def search(self):
        if self.window.mode.get() not in ("solo", "search"):
            self.activity.set("Choose Solo or Pool + search (TLS) on the Miner tab to search for a bounty.")
            return
        job = self.selected()
        if not job:
            return
        if not job.searchable(self.head["height"]):
            self.activity.set(f"Choose an open bounty with at least {MIN_SEARCH_BLOCKS} blocks before refund.")
            return
        try:
            saved = job.ident in self.market().local_ids(matches_only=True)
        except ValueError as exc:
            self.activity.set(str(exc))
            return
        if saved:
            self.activity.set("A match is already saved. Choose Claim match to submit it.")
            return
        self.activity.set(f"Selected {job.kind} {job.pattern} for {coins(job.amount)} test VNTE.")
        if self.window.thread:
            self.window.search_target.select(job)
        else:
            self.window.toggle_mining(bounty=job)
        self.window.tabs.select(self.window.miner_page)

    def stop_search(self):
        self.window.search_target.select(None)
        if self.window.personal_search.get() and self.window.prefix.get().strip():
            self.activity.set("Personal vanity search selected.")
        else:
            self.activity.set("Block mining only selected.")

    def mining_event(self, event):
        if event["event"] == "bounty_match":
            self.activity.set(f"Match saved for {event['id'][:14]}…. Select it and choose Claim match. Block mining continues.")
            self.refresh(ident=event["id"])
        elif event["event"] == "bounty_unavailable":
            self.activity.set("The bounty changed or has too little time left. Block mining continues.")
            self.refresh()
        elif event["event"] == "bounty_check_delayed":
            self.activity.set("Waiting for the wallet RPC to recheck this bounty. Pool mining continues.")
        elif event.get("id"):
            job = self.window.search_target.get()
            if job:
                self.activity.set(f"Mining blocks and searching the {job.kind} {job.pattern}.")

    def transact(self, action, **fields):
        if "wallet" in self.busy or self.window.wallet_pane.busy == "transaction":
            self.wallet_status.set("A wallet action is already in progress.")
            return False
        try:
            market = self.market()
        except ValueError as exc:
            self.wallet_status.set(str(exc))
            return False
        self.wallet_status.set("Waiting for the selected chain. Mining can continue.")
        def done(result):
            if action == "recover":
                self.wallet_status.set(f"Recovered {result['address']}. Buyer key saved to {result['saved']}")
            else:
                self.wallet_status.set(f"Bounty {result['id'][:16]}… is {result['state']['status']}.")
            self.refresh(ident=result.get("id") or fields.get("ident"))
        return self.run_task("wallet", lambda: market.transact(action, cancel=self.cancel, **fields), done)

    def claim(self):
        job = self.selected()
        if not job:
            return
        try:
            saved = job.ident in self.market().local_ids(matches_only=True)
        except ValueError as exc:
            self.wallet_status.set(str(exc))
            return
        if not saved:
            self.wallet_status.set("Search this bounty with the miner to save a match first.")
            return
        if job.status != "open":
            self.wallet_status.set(f"This bounty is {job.status}.")
            return
        if messagebox.askokcancel("Claim bounty", f"Claim {coins(job.amount)} test VNTE for {job.kind} {job.pattern}?\n\n"
                f"Finder wallet  {self.address}\nMaximum SDK fee  1 test VNTE.", parent=self):
            self.transact("claim", ident=job.ident, approved=job)

    def recover(self):
        job = self.selected()
        if job:
            self.transact("recover", ident=job.ident)

    def post(self):
        dialog = tk.Toplevel(self)
        dialog.title("Post a bounty")
        dialog.transient(self.winfo_toplevel())
        dialog.grab_set()
        form = ttk.Frame(dialog, padding=14)
        form.pack(fill="both", expand=True)
        kind, pattern, amount, lifetime = [tk.StringVar(dialog, s) for s in ("prefix", "", "", "720")]
        message = tk.StringVar(dialog, f"Posting costs up to 1 test VNTE and locks the reward. Use {MIN_SEARCH_BLOCKS}–1,440 "
                               "blocks to give finders time to search and deliver.")
        for i, (name, var) in enumerate((("Match type", kind), ("Hex pattern", pattern), ("Reward in test VNTE", amount),
                                         ("Lifetime in blocks", lifetime))):
            ttk.Label(form, text=name).grid(row=i, column=0, sticky="w", pady=3, padx=(0, 8))
            widget = ttk.Combobox(form, textvariable=var, values=("prefix", "suffix"), state="readonly") if i == 0 else ttk.Entry(form, textvariable=var)
            widget.grid(row=i, column=1, sticky="ew")
            if i == 1:
                widget.focus_set()
        ttk.Label(form, textvariable=message, wraplength=350).grid(row=4, columnspan=2, sticky="w", pady=8)
        def submit():
            try:
                value = pattern.get().strip().lower()
                count = int(lifetime.get())
                if not re.fullmatch("[0-9a-f]{1,40}", value):
                    raise ValueError("Enter 1–40 hexadecimal digits for the prefix or suffix.")
                if not MIN_SEARCH_BLOCKS <= count <= 1440 or parse_coins(amount.get().strip(), 8) < 100_000_000:
                    raise ValueError(f"Enter at least 1 VNTE and {MIN_SEARCH_BLOCKS}–1440 blocks to allow time for delivery.")
            except ValueError as exc:
                message.set(str(exc))
                return
            if not messagebox.askokcancel(
                "Confirm bounty",
                f"Lock {amount.get().strip()} test VNTE for a {kind.get()} match of {value} "
                f"for {count:,} blocks?\n\nYour wallet creates a fresh private request for one vanity address.\n"
                "Maximum opening fee  1 test VNTE.",
                parent=dialog,
            ):
                return
            if self.transact("post", kind=kind.get(), pattern=value, amount=amount.get().strip(), lifetime=count):
                dialog.destroy()
            else:
                message.set(self.wallet_status.get())
        ttk.Button(form, text="Post and lock reward", command=submit).grid(row=5, column=1, sticky="e")
