"""Desktop account, transfers, activity, and wallet files."""
from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from uuid import uuid4
import webbrowser

from . import settings
from .bounty_market import BountyMarket, coins
from .desktop_ui import layout_tiles, layout_toolbar, scrollable_body, table_scrollbars
from .ledger import parse_coins
from .wallet_activity import account_state, activity_page, pending_transaction
from .wallet_accounts import import_secret, read_secret
from .wallet_files import backup_wallet, create_wallet, open_wallet, receiving_address, restore_wallet
from .wallet_import import import_v2
from .sdk_mining import PUBLIC_V2, PUBLIC_V3


FEE = 100_000_000


class WalletPane(ttk.Frame):
    def __init__(self, parent, window):
        super().__init__(parent)
        self.window = window
        self.explorer = "https://explorer.vanite.org" if window.network == PUBLIC_V3 else "http://127.0.0.1:8080"
        self.root = window.root
        self.address = tk.StringVar(self)
        self.spendable = tk.StringVar(self, "—")
        self.held = tk.StringVar(self, "—")
        self.connection = tk.StringVar(self, "Checking the local wallet…")
        self.pending = tk.StringVar(self)
        self.feedback = tk.StringVar(self)
        self.activity_note = tk.StringVar(self, "Load activity from your wallet RPC.")
        self.busy = None
        self.read_generation = 0
        self.ready = False
        self.free = None
        self.head = None
        self.activity_head = None
        self.cursor = None
        self.last_transfer = None
        self.replies = queue.Queue()
        self.cancel = threading.Event()
        self.activity_cancel = threading.Event()
        self._layout()
        self.after(100, self._poll)
        self.after(12000, self._refresh_visible)

    def _layout(self):
        body = scrollable_body(self)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(5, weight=1)
        balance = ttk.Frame(body)
        balance.grid(sticky="ew")
        tiles = []
        for column, title, value in ((0, "Available balance · VNTE", self.spendable),
                                     (1, "Locked in bounties · VNTE", self.held)):
            tile = ttk.Frame(balance, style="Panel.TFrame", padding=(14, 12))
            tiles.append(tile)
            tile.columnconfigure(0, weight=1)
            ttk.Label(tile, text=title, style="Panel.TLabel").grid(row=0, column=0, sticky="w")
            ttk.Label(tile, textvariable=value, style="Balance.TLabel" if column == 0 else "Value.TLabel").grid(
                row=1, column=0, sticky="w")
        layout_tiles(balance, tiles, gap=8)

        receive = ttk.Frame(body, style="Panel.TFrame", padding=(14, 10))
        receive.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        receive.columnconfigure(0, weight=1)
        ttk.Label(receive, text="Wallet address", style="Panel.TLabel").grid(row=0, column=0, sticky="w")
        self.address_menu = ttk.Menubutton(receive, text="Manage addresses")
        menu = tk.Menu(self.address_menu, tearoff=False)
        for title, action in (("New address", self.new_address), ("Import private key…", self.import_key),
                              ("Import key file…", self.import_key_file), ("Export private key…", self.export_key)):
            menu.add_command(label=title, command=action)
        self.address_menu.configure(menu=menu)
        self.address_menu.grid(row=0, column=1, columnspan=2, sticky="e")
        self.selector = address = ttk.Combobox(receive, state="readonly", width=42, font="TkFixedFont",
                                               postcommand=self.refresh_choices)
        address.bind("<<ComboboxSelected>>", self.choose_address)
        self.copy_button = ttk.Button(receive, text="Copy address", command=self.copy_address)
        self.send_button = ttk.Button(receive, text="Send VNTE…", style="Go.TButton", command=self.send_dialog)
        def fit_address(event):
            compact = event.width < sum(w.winfo_reqwidth() for w in (address, self.copy_button, self.send_button)) + 44
            address.grid(row=1, column=0, columnspan=3 if compact else 1, sticky="ew",
                         padx=(0, 0 if compact else 8), pady=(4, 0))
            row = 2 if compact else 1
            self.copy_button.grid(row=row, column=1, sticky="e", padx=(0, 8), pady=(4, 0))
            self.send_button.grid(row=row, column=2, sticky="e", pady=(4, 0))
        receive.bind("<Configure>", fit_address)

        actions = ttk.Frame(body)
        actions.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        refresh = ttk.Button(actions, text="Refresh", command=self.refresh)
        self.address_explorer = ttk.Button(actions, text="View address in explorer", command=self.open_address)
        files = ttk.Menubutton(actions, text="Wallet files")
        menu = tk.Menu(files, tearoff=False)
        for text, command in (
            ("New wallet…", self.new_wallet),
            ("Open wallet folder…", self.select_wallet),
            ("Import legacy v2 wallet…", self.import_legacy),
            ("Back up wallet…", self.backup),
            ("Restore backup…", self.restore),
        ):
            menu.add_command(label=text, command=command)
        files.configure(menu=menu)
        layout_toolbar(actions, refresh, self.address_explorer, files)

        status = ttk.Frame(body, padding=(0, 8, 0, 0))
        status.grid(row=3, column=0, sticky="ew")
        status.columnconfigure(0, weight=1)
        self._status_label(status, self.connection, 0)
        self._status_label(status, self.feedback, 1)
        self.pending_actions = retry = ttk.Frame(status)
        retry.grid(row=2, column=0, sticky="ew")
        self.resume_button = ttk.Button(retry, text="Resume pending", command=lambda: self.transact("resume"))
        self.resume_button.pack(side="left", padx=(0, 6))
        self.forget_button = ttk.Button(retry, text="Clear pending…", command=self.forget)
        self.forget_button.pack(side="left", padx=(0, 6))
        self.transaction_button = ttk.Button(retry, text="View last submission", command=self.open_last_transfer)
        self.transaction_button.pack(side="left")
        self._status_label(status, self.pending, 3)

        header = ttk.Frame(body, padding=(0, 10, 0, 4))
        header.grid(row=4, column=0, sticky="ew")
        header.columnconfigure(0, weight=1)
        ttk.Label(header, text="Account activity", style="Section.TLabel").grid(row=0, column=0, sticky="w")
        self.recent_button = ttk.Button(header, text="Refresh activity", command=self.load_activity)
        self.recent_button.grid(row=0, column=3)
        self.older_button = ttk.Button(header, text="Older blocks", command=lambda: self.load_activity(older=True))
        self.older_button.grid(row=0, column=2, padx=6)
        self.item_button = ttk.Button(header, text="Open selected", command=self.open_activity)
        self.item_button.grid(row=0, column=1, padx=6)

        listing = ttk.Frame(body)
        listing.grid(row=5, column=0, sticky="nsew")
        listing.columnconfigure(0, weight=1)
        listing.rowconfigure(0, weight=1)
        columns = ("height", "type", "amount", "id")
        self.table = ttk.Treeview(listing, columns=columns, show="headings", selectmode="browse", height=4)
        for col, title, width in zip(columns, ("Block", "Activity", "Test VNTE", "Transaction or block"), (66, 145, 100, 190)):
            self.table.heading(col, text=title, anchor="w")
            self.table.column(col, width=width, minwidth=55, anchor="w", stretch=col in ("type", "id"))
        self.table.grid(sticky="nsew")
        table_scrollbars(listing, self.table)
        self.table.bind("<<TreeviewSelect>>", lambda _: self._controls())
        self.table.bind("<Double-1>", lambda _: self.open_activity())
        self.activity_empty = ttk.Label(self.table, text="No recent account activity", style="Panel.TLabel")
        ttk.Label(body, textvariable=self.activity_note, style="Muted.TLabel").grid(row=6, column=0, sticky="w", pady=(5, 0))
        self._controls()

    @staticmethod
    def _status_label(parent, variable, row):
        label = ttk.Label(parent, textvariable=variable, style="Muted.TLabel", justify="left")
        label.grid(row=row, column=0, sticky="ew", pady=(3, 1))
        label.bind("<Configure>", lambda event: label.configure(wraplength=max(180, event.width)))
        def show(*_):
            if variable.get():
                label.grid()
            else:
                label.grid_remove()
        variable.trace_add("write", show)
        show()

    def _controls(self):
        idle = not (self.busy or self.cancel.is_set())
        if self.pending.get() or self.last_transfer:
            self.pending_actions.grid()
        else:
            self.pending_actions.grid_remove()
        enabled = {
            self.selector: self.address.get() and self.busy not in ("transaction", "files"),
            self.address_menu: self.address.get() and self.busy not in ("transaction", "files"),
            self.copy_button: self.address.get(),
            self.address_explorer: self.address.get(),
            self.send_button: self.ready and self.busy not in ("transaction", "files") and not self.pending.get(),
            self.resume_button: idle and self.ready and self.pending.get(),
            self.forget_button: idle and self.ready and self.pending.get(),
            self.transaction_button: self.last_transfer,
            self.recent_button: idle and self.head is not None,
            self.older_button: idle and self.ready and self.cursor is not None,
            self.item_button: self.table.selection(),
        }
        for button, active in enabled.items():
            button.state(["!disabled"] if active else ["disabled"])
        for button, visible in ((self.older_button, self.cursor is not None), (self.item_button, self.table.selection())):
            if visible:
                button.grid()
            else:
                button.grid_remove()
        if self.activity_head and not self.table.get_children():
            self.activity_empty.place(relx=0.5, rely=0.55, anchor="center")
        else:
            self.activity_empty.place_forget()

    def _task(self, name, work, done):
        if self.busy or self.cancel.is_set():
            return False
        self.busy = name
        generation = self.read_generation
        self._controls()

        def run():
            try:
                value = work()
            except Exception as exc:
                self.replies.put((generation, done, None, str(exc) or type(exc).__name__))
            else:
                self.replies.put((generation, done, value, None))

        threading.Thread(target=run, name="wallet-" + name, daemon=True).start()
        return True

    def _poll(self):
        try:
            generation, done, value, error = self.replies.get_nowait()
        except queue.Empty:
            pass
        else:
            if generation != self.read_generation:
                self.after(0, self._poll)
                return
            name, self.busy = self.busy, None
            if not self.cancel.is_set():
                if error:
                    self.feedback.set(error)
                    if name == "activity":
                        self.activity_note.set("Reload recent activity from the selected chain.")
                        self.cursor = None
                    if name == "transaction":
                        self.refresh()
                else:
                    done(value)
                self._controls()
        if self.busy or not self.cancel.is_set():
            self.after(100, self._poll)

    def _refresh_visible(self):
        if self.cancel.is_set():
            return
        if self.winfo_ismapped():
            self.refresh()
        self.after(12000, self._refresh_visible)

    def on_show(self):
        self.refresh()

    def shutdown(self):
        self.cancel.set()
        self.activity_cancel.set()

    def _discard_reads(self):
        if self.busy in ("balance", "activity", "addresses"):
            self.activity_cancel.set()
            self.read_generation += 1
            self.busy = None

    def reset(self, *, same_wallet=False):
        self._discard_reads()
        if not same_wallet:
            self.address.set("")
            self.selector.set("")
            self.selector.configure(values=())
            self.feedback.set("")
        self.spendable.set("—")
        self.held.set("—")
        self.pending.set("")
        self.head = self.activity_head = self.cursor = self.free = None
        if not same_wallet:
            self.last_transfer = None
        self.connection.set("Reading the wallet from the selected connection…")
        self.ready = False
        self.table.delete(*self.table.get_children())
        self.activity_note.set("Load activity from your selected node.")
        self.refresh()

    def _market(self):
        return BountyMarket(self.window.network, "", self.window.account_directory, wallet_rpc=self.window.wallet_rpc.get())

    def refresh(self):
        directory = self.window.account_directory
        network = self.window.network
        url = self.window.wallet_rpc.get()
        if not self.address.get():
            accounts = self.window.accounts
            def loaded(result):
                addresses, selected = result
                self.selector.configure(values=addresses)
                self.selector.set(selected)
                self.address.set(selected)
                self.refresh()
            self._task("addresses", lambda: (accounts.addresses(), "0x" + settings.local_wallet(directory)[0]), loaded)
            return
        address = self.address.get()

        def read():
            pending = pending_transaction(directory, network.chain_id)
            try:
                node = BountyMarket(network, "", directory, wallet_rpc=url).wallet_node
                return address, pending, account_state(node, address), None
            except (OSError, ValueError, KeyError, RuntimeError) as exc:
                return address, pending, None, str(exc)

        def display(value):
            address, pending, state, error = value
            self.address.set(address)
            self.pending.set(pending)
            self.ready = False
            if error is not None:
                self.head = self.free = None
                self.spendable.set("—")
                self.held.set("—")
                self.connection.set(f"Wallet RPC unavailable at {url}. {error}")
                return
            self.head, health, balance = state
            self.ready = health.get("isSyncing") is False
            self.free = balance["free"]
            self.spendable.set(coins(self.free))
            self.held.set(coins(balance["held"]))
            state = "Connected" if self.ready else "Node syncing"
            self.connection.set(f"{state} · Block {self.head['height']:,} · {health['peers']} peers")
            if self.ready and self.activity_head is None and self.winfo_ismapped():
                self.load_activity()

        self._task("balance", read, display)

    def copy_address(self):
        if self.address.get():
            self.clipboard_clear()
            self.clipboard_append(self.address.get())
            self.feedback.set("Receiving address copied.")

    def open_address(self):
        if self.address.get():
            webbrowser.open(self.explorer + "/address/" + self.address.get())

    def send_dialog(self):
        if not self.ready or self.busy in ("transaction", "files") or self.pending.get():
            return
        sender = self.address.get()
        dialog = tk.Toplevel(self)
        dialog.title("Send test VNTE")
        dialog.transient(self.root)
        dialog.grab_set()
        form = ttk.Frame(dialog, padding=16)
        form.pack(fill="both", expand=True)
        form.columnconfigure(0, weight=1)
        recipient = tk.StringVar(dialog)
        amount = tk.StringVar(dialog)
        note = tk.StringVar(dialog, "The wallet approves an SDK fee of up to 1 test VNTE.")
        ttk.Label(form, text=f"From {sender}", wraplength=390).grid(row=0, sticky="w", pady=(0, 10))
        for row, title, field in ((1, "Recipient address", recipient), (3, "Amount in test VNTE", amount)):
            ttk.Label(form, text=title).grid(row=row, sticky="w", pady=(0, 4))
            widget = ttk.Entry(form, textvariable=field, width=48)
            widget.grid(row=row + 1, sticky="ew", pady=(0, 10))
            if row == 1:
                widget.focus_set()
        ttk.Label(form, textvariable=note, wraplength=390).grid(row=5, sticky="w", pady=(0, 8))

        def confirm():
            try:
                destination = receiving_address(recipient.get())
                atoms = parse_coins(amount.get().strip(), 8)
                if self.free is None or self.free <= atoms:
                    raise ValueError("The wallet needs enough spendable test VNTE for the amount and fee.")
            except ValueError as exc:
                note.set(str(exc))
                return
            if messagebox.askokcancel(
                "Confirm transfer",
                f"Send {coins(atoms)} test VNTE\nFrom {sender}\nTo {destination}\n\n"
                f"Maximum SDK fee   1 test VNTE\nMaximum total   {coins(atoms + FEE)} test VNTE",
                parent=dialog,
            ) and self.transact("send", destination=destination, amount=coins(atoms), expected_address=sender):
                dialog.destroy()

        buttons = ttk.Frame(form)
        buttons.grid(row=6, sticky="e")
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="left", padx=(0, 8))
        ttk.Button(buttons, text="Review transfer", style="Go.TButton", command=confirm).pack(side="left")
        dialog.bind("<Escape>", lambda _: dialog.destroy())

    def transact(self, action, **fields):
        if self.busy in ("transaction", "files") or self.window.market_wallet_busy(self.window.account_directory):
            self.feedback.set("A wallet operation is already running.")
            return False
        self._discard_reads()
        market = self._market()
        self.feedback.set("Waiting for the selected chain. You can keep mining.")

        def done(result):
            if action == "forget":
                self.feedback.set("Pending retry cleared.")
            else:
                self.last_transfer = result["transaction"]
                self.feedback.set(f"Included in block {result['height']:,}.")
            self.refresh()

        return self._task("transaction", lambda: market.transact(action, cancel=self.cancel, **fields), done)

    def forget(self):
        ident = self.pending.get()
        if ident and messagebox.askokcancel(
            "Clear pending retry",
            f"Clear the local retry for\n{ident}?\n\nA transaction already broadcast can still be included.",
            parent=self.root,
        ):
            self.transact("forget", transaction=ident)

    def open_last_transfer(self):
        if self.last_transfer:
            webbrowser.open(self.explorer + "/tx/" + self.last_transfer)

    def load_activity(self, *, older=False):
        head = self.activity_head if older else self.head
        if head is None or self.busy:
            return
        node = self._market().wallet_node
        address = self.address.get()
        cursor = self.cursor if older else None
        if older and cursor is None:
            return

        def display(result):
            rows, self.cursor = result
            self.activity_head = head
            self.table.delete(*self.table.get_children())
            start = cursor[0] if cursor else head["height"]
            end = self.cursor[0] + 1 if self.cursor else min(1, start)
            for height, label, amount, ident, kind in rows:
                self.table.insert("", "end", iid=f"{kind}/{ident}", values=(
                    f"{height:,}", label, coins(int(amount)) if amount is not None else "—", ident[:14] + "…"))
            count = len(rows)
            self.activity_note.set(f"{count} account events in blocks {end:,}–{start:,}.")

        cancel = self.activity_cancel = threading.Event()
        if self._task("activity", lambda: activity_page(node, address, head, cursor, cancel), display):
            self.activity_note.set("Reading activity from the selected branch…")

    def open_activity(self):
        selection = self.table.selection()
        if selection:
            webbrowser.open(self.explorer + "/" + selection[0])

    def _can_change_files(self):
        if self.window.thread or self.window.waiting_solo or self.busy in ("transaction", "files") or self.window.market_busy():
            self.feedback.set("Stop mining and let the wallet and bounty actions finish first.")
            return False
        self._discard_reads()
        return True

    def _new_location(self, title):
        parent = filedialog.askdirectory(parent=self.root, title=title)
        return Path(parent) / ("vanite-wallet-" + uuid4().hex[:10]) if parent else None

    def _activate(self, directory, address):
        self.window.select_wallet(directory)
        self.feedback.set(f"Opened the wallet containing {address}.")

    def select_wallet(self):
        if self._can_change_files():
            folder = filedialog.askdirectory(parent=self.root, title="Open an existing Vanite wallet folder")
            if folder:
                directory = Path(folder)
                self._task("files", lambda: open_wallet(directory), lambda address: self._activate(directory, address))

    def new_wallet(self):
        if self._can_change_files():
            directory = self._new_location("Choose where to create the wallet folder")
            if directory is not None:
                self._task("files", lambda: create_wallet(directory), lambda address: self._activate(directory, address))

    def _choose_or_add(self, get_address):
        self._discard_reads()
        accounts = self.window.accounts
        def work():
            address = get_address(accounts)
            return address, accounts.select(address)
        def selected(result):
            address, directory = result
            self.window.account_directory = directory
            self.window.sync_mining_account()
            self.reset()
            note = f"Selected wallet address {address}."
            if self.window.directory != directory:
                note += " Current mining and bounty work stays with its original address."
            self.feedback.set(note)
        return self._task("files", work, selected)

    def refresh_choices(self):
        try:
            self.selector.configure(values=self.window.accounts.addresses())
        except (ValueError, OSError) as exc:
            self.feedback.set(str(exc))

    def choose_address(self, _=None):
        selected = self.selector.get()
        self.selector.set(self.address.get())
        if selected and selected != self.address.get():
            self._choose_or_add(lambda _: selected)

    def new_address(self):
        self._choose_or_add(lambda accounts: accounts.add())

    def import_key(self):
        key = simpledialog.askstring("Import private key", "Private key (64 hex digits)", show="*", parent=self.root)
        if key is not None:
            self._choose_or_add(lambda accounts: accounts.add(import_secret(key)))

    def import_key_file(self):
        source = filedialog.askopenfilename(parent=self.root, title="Import a Vanite private key",
                                            filetypes=[("Vanite key", "*.hex *.json *.txt"), ("All files", "*")])
        if source:
            self._choose_or_add(lambda accounts: accounts.add(read_secret(source)))

    def export_key(self):
        address = self.address.get()
        if not address or not messagebox.askokcancel("Export private key",
                f"Export the private key for {address}?\n\nAnyone with this file can spend funds from this address.",
                parent=self.root):
            return
        destination = filedialog.asksaveasfilename(parent=self.root, title="Save private key to a new file",
                        initialfile=f"vanite-{address}.hex", defaultextension=".hex", filetypes=[("Private key", "*.hex")])
        if destination:
            self._discard_reads()
            accounts = self.window.accounts
            self._task("files", lambda: accounts.export(address, destination),
                       lambda _: self.feedback.set(f"Private key for {address} saved to {destination}."))

    def import_legacy(self):
        if self._can_change_files():
            source = filedialog.askopenfilename(parent=self.root, title="Choose the genesis-named v2 wallet",
                                               filetypes=[("Legacy v2 wallet", "0x*.json")])
            if source:
                directory = self._new_location("Choose where to create the imported v2 wallet")
                if directory is not None:
                    self._task("files", lambda: import_v2(source, directory, PUBLIC_V2),
                               lambda result: self._activate(directory, result["address"]))

    def backup(self):
        if not self._can_change_files():
            return
        path = filedialog.asksaveasfilename(parent=self.root, title="Save an encrypted wallet backup",
                                            initialfile="vanite-wallet.vnte-backup", defaultextension=".vnte-backup",
                                            filetypes=[("Vanite wallet backup", "*.vnte-backup")])
        if not path:
            return
        first = simpledialog.askstring("Backup password", "Delivered keys are included. Unfinished personal searches stay on this computer. Enter at least 12 characters.", show="*", parent=self.root)
        if first is None:
            return
        repeat = simpledialog.askstring("Confirm backup password", "Re-enter your backup password.", show="*", parent=self.root)
        if repeat is None:
            return
        if first != repeat:
            self.feedback.set("The backup passwords differ.")
            return
        directory, chain = self.window.accounts.directory, self.window.network.chain_id.hex()
        self._task("files", lambda: backup_wallet(directory, chain, path, first),
                   lambda _: self.feedback.set(f"Encrypted backup saved to {path}"))

    def restore(self):
        if not self._can_change_files():
            return
        source = filedialog.askopenfilename(parent=self.root, title="Open an encrypted wallet backup",
                                           filetypes=[("Vanite wallet backup", "*.vnte-backup")])
        if not source:
            return
        password = simpledialog.askstring("Backup password", "Enter the backup password.", show="*", parent=self.root)
        if password is None:
            return
        directory = self._new_location("Choose where to restore the wallet folder")
        if directory is not None:
            chain = self.window.network.chain_id.hex()
            self._task("files", lambda: restore_wallet(source, directory, chain, password),
                       lambda address: self._activate(directory, address))
