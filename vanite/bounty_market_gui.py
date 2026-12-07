"""Tk controls for on-chain bounty discovery and the miner's local claim wallet."""
import queue
import re
import threading
import time
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

from . import settings
from .bounty_market import Bounty, BountyMarket, ClaimDeferred, MIN_SEARCH_BLOCKS, coins
from .desktop_ui import layout_toolbar, scrollable_body, table_scrollbars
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
        self.auto_claim = tk.BooleanVar(self)
        self.claim_queue = {}
        self.active_claim = None
        body = scrollable_body(self)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(2, weight=1)
        bar = ttk.Frame(body)
        bar.grid(sticky="ew")
        post = ttk.Button(bar, text="Post bounty…", style="Go.TButton", command=self.post)
        find = ttk.Button(bar, text="Find by ID…", command=self.lookup)
        self.refresh_button = ttk.Button(bar, text="Refresh", command=self.refresh)
        layout_toolbar(bar, post, find, self.refresh_button)
        filters = ttk.Frame(body)
        filters.grid(row=1, sticky="ew", pady=(12, 5))
        self.mine_only = ttk.Checkbutton(filters, text="My bounties", variable=self.mine, command=self.filters_changed)
        self.closed_toggle = ttk.Checkbutton(filters, text="Include closed", variable=self.include_closed,
                                             command=self.filters_changed)
        self.more = ttk.Button(filters, text="Next page", command=lambda: self.refresh(more=True))
        layout_toolbar(filters, self.mine_only, self.closed_toggle, self.more)

        listing = ttk.Frame(body)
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
        table_scrollbars(listing, self.table)
        self.empty = ttk.Label(self.table, style="Panel.TLabel")
        buttons = ttk.Frame(body)
        buttons.grid(row=3, column=0, sticky="ew", pady=(9, 5))
        search = ttk.Button(buttons, text="Search selected", command=self.search)
        claim = ttk.Button(buttons, text="Claim match…", command=self.claim)
        other = ttk.Menubutton(buttons, text="More actions")
        menu = tk.Menu(other, tearoff=False)
        for text, fn in (("Copy bounty ID", self.copy_id), ("Recover buyer key", self.recover),
                         ("Stop bounty search", self.stop_search)):
            menu.add_command(label=text, command=fn)
        other.configure(menu=menu)
        layout_toolbar(buttons, search, claim, other)
        claiming = ttk.Frame(body)
        claiming.grid(row=4, sticky="ew", pady=(0, 6))
        toggle = ttk.Checkbutton(claiming, text="Auto-claim matches", variable=self.auto_claim,
                                 command=self.toggle_auto_claim)
        fee = ttk.Label(claiming, text="Maximum fee 1 VNTE per claim", style="Muted.TLabel")
        layout_toolbar(claiming, toggle, fee)
        for row, var in ((5, self.summary), (6, self.activity), (7, self.wallet_status)):
            line = ttk.Label(body, textvariable=var, style="Muted.TLabel", wraplength=600)
            line.grid(row=row, column=0, sticky="ew")
            line.bind("<Configure>", lambda event, label=line: label.configure(wraplength=max(180, event.width)))
            var.trace_add("write", lambda *_, label=line, value=var: label.grid() if value.get() else label.grid_remove())
            if not var.get():
                line.grid_remove()
        self.more.state(["disabled"])
        self.load_auto_claims()
        self.after(120, self._poll)
        self.after(15000, self._refresh_visible)

    def market(self, directory=None):
        directory = directory or self.window.directory
        return BountyMarket(self.window.network, "", directory, wallet_rpc=self.window.wallet_rpc_for_account(directory))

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

    def run_task(self, kind, work, success, on_error=None):
        if kind in self.busy or self.cancel.is_set():
            return False
        self.busy.add(kind)
        def run():
            try:
                value = work()
            except Exception as exc:
                self.replies.put((kind, None, exc, success, on_error))
            else:
                self.replies.put((kind, value, None, success, on_error))
        threading.Thread(target=run, name="market-" + kind, daemon=True).start()
        return True

    def _poll(self):
        while not self.replies.empty():
            kind, value, error, callback, on_error = self.replies.get_nowait()
            self.busy.discard(kind)
            if self.cancel.is_set():
                continue
            if kind == "read":
                self.mine_only.state(["!disabled"])
                self.closed_toggle.state(["!disabled"])
            if error:
                if on_error:
                    on_error(error)
                else:
                    (self.wallet_status if kind == "wallet" else self.summary).set(str(error))
            else:
                callback(value)
        self.start_queued_claim()
        if not self.cancel.is_set() or self.busy:
            self.after(120, self._poll)

    def shutdown(self):
        self.cancel.set()
        if self.active_claim:
            self.active_claim[1].set()

    def load_auto_claims(self):
        self.auto_claim.set(self.window.search_target.auto_claim.is_set())
        queued = {}
        try:
            for directory in self.window.auto_claim_directories():
                for ident in self.market(directory).queued_claims():
                    key = (directory, ident)
                    queued[key] = self.claim_queue.get(key, 0)
        except (ValueError, OSError) as exc:
            self.wallet_status.set(f"Could not read queued bounty claims. {exc}")
        self.claim_queue = queued

    def toggle_auto_claim(self):
        try:
            self.window.set_auto_claim(self.auto_claim.get())
        except (OSError, TypeError, ValueError) as exc:
            self.auto_claim.set(self.window.search_target.auto_claim.is_set())
            self.wallet_status.set(f"Could not save the auto-claim setting. {exc}")
            return
        if not self.auto_claim.get() and self.active_claim and self.active_claim[0] == self.window.directory:
            self.active_claim[1].set()
        self.load_auto_claims()
        self.activity.set("New bounty matches will be claimed automatically." if self.auto_claim.get()
                          else "Auto-claim is off. You can claim saved matches manually.")

    def start_queued_claim(self):
        if not self.claim_queue or self.cancel.is_set() or "wallet" in self.busy:
            return
        wallet_busy = self.window.wallet_pane.busy
        if wallet_busy == "files":
            return
        now = time.monotonic()
        key = next((key for key, ready in self.claim_queue.items() if ready <= now
                    and (wallet_busy != "transaction" or key[0] != self.window.account_directory)), None)
        if key is None:
            return
        directory, ident = key
        label = ident[:14] + "…"
        try:
            market = self.market(directory)
        except ValueError as exc:
            self.claim_queue.pop(key)
            self.wallet_status.set(f"Auto-claim for {label} needs attention. {exc}")
            return
        cancel = threading.Event()
        self.active_claim = (directory, cancel)

        def done(receipt):
            self.active_claim = None
            self.claim_queue.pop(key, None)
            if receipt:
                finder = receipt["state"]["finder"]
                self.wallet_status.set(f"Auto-claim confirmed. Bounty {label} paid finder {finder[:10]}…{finder[-6:]}.")
                self.refresh(ident=ident)
            else:
                self.wallet_status.set(f"Match saved for {label}.")

        def failed(exc):
            self.active_claim = None
            if key not in self.claim_queue:
                return
            if isinstance(exc, (ClaimDeferred, OSError)) or cancel.is_set():
                delay = exc.retry_seconds if isinstance(exc, ClaimDeferred) else 15
                self.claim_queue[key] = time.monotonic() + delay
                self.wallet_status.set(f"Auto-claim for {label} is queued. {exc}")
            else:
                self.claim_queue.pop(key, None)
                self.wallet_status.set(f"Auto-claim for {label} needs attention. {exc} Your match is saved.")

        self.wallet_status.set(f"Claiming bounty {label} from your finder wallet…")
        self.run_task("wallet", lambda: market.transact("auto_claim", ident=ident, cancel=cancel), done, failed)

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
            finder = self.address[:10] + "…" + self.address[-6:]
            funds = (f"Finder {finder} · {coins(free)} test VNTE." if free is not None
                     else f"Balance unavailable for finder {finder}.")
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
            if event.get("auto_claim") and self.auto_claim.get():
                self.claim_queue.setdefault((self.window.directory, event["id"]), 0)
                self.activity.set(f"Match saved for {event['id'][:14]}…. Mining continues.")
                self.start_queued_claim()
            else:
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
        if "wallet" in self.busy or (self.window.wallet_pane.busy == "transaction"
                                     and self.window.account_directory == self.window.directory):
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
        sender = self.address
        if messagebox.askokcancel("Claim bounty", f"Claim {coins(job.amount)} test VNTE for {job.kind} {job.pattern}?\n\n"
                f"Finder wallet  {sender}\nMaximum SDK fee  1 test VNTE.", parent=self):
            self.transact("claim", ident=job.ident, approved=job, expected_address=sender)

    def recover(self):
        job = self.selected()
        if job:
            self.transact("recover", ident=job.ident)

    def post(self):
        try:
            sender = "0x" + settings.local_wallet(self.window.directory)[0]
        except (OSError, ValueError) as exc:
            self.wallet_status.set(str(exc))
            return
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
                f"for {count:,} blocks?\nFunding address  {sender}\n\nYour wallet creates a fresh private request for one vanity address.\n"
                "Maximum opening fee  1 test VNTE.",
                parent=dialog,
            ):
                return
            if self.transact("post", kind=kind.get(), pattern=value, amount=amount.get().strip(), lifetime=count,
                             expected_address=sender):
                dialog.destroy()
            else:
                message.set(self.wallet_status.get())
        ttk.Button(form, text="Post and lock reward", command=submit).grid(row=5, column=1, sticky="e")
