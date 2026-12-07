from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import Mock, patch
from tk_window import close_window

from vanite import keys, protocol, settings
from vanite.bounty_market import Bounty, BountyMarket
from vanite.miner_gui import MinerWindow, save_options
from vanite.mining_session import Options
from vanite.sdk_mining import LOCAL_V3
from vanite.wallet_accounts import WalletAccounts, import_secret, open_wallet, read_secret
from vanite.wallet_activity import pending_transaction
from vanite.wallet_files import backup_wallet, restore_wallet


class WalletAccountsTest(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name)
        self.accounts = WalletAccounts(self.base / "profile")
        self.original = self.accounts.primary()
        self.chain = LOCAL_V3.chain_id

    def test_keys_round_trip_without_replacing_an_account_or_existing_export(self):
        primary_key = settings.local_wallet(self.accounts.directory)[1]
        original_bytes = primary_key.read_bytes()
        self.assertEqual(self.accounts.addresses(), [self.original])
        second = self.accounts.add()
        exported = self.base / "address.hex"
        self.assertEqual(self.accounts.export(second, exported), second)
        secret = read_secret(exported)
        self.assertEqual(second, "0x" + protocol.address(keys.public_from_secret(secret)).hex())
        self.assertEqual(import_secret(" 0X" + exported.read_text().strip().upper()), secret)
        with ThreadPoolExecutor(max_workers=2) as workers:
            self.assertEqual(list(workers.map(self.accounts.add, (secret, secret))), [second, second])
        self.assertEqual(self.accounts.add(read_secret(primary_key)), self.original)
        self.assertEqual(self.accounts.addresses(), [self.original, second])
        self.assertEqual(primary_key.read_bytes(), original_bytes)
        with self.assertRaises(FileExistsError):
            self.accounts.export(self.original, exported)
        self.assertEqual(read_secret(exported), secret)
        if os.name != "nt":
            self.assertEqual(exported.stat().st_mode & 0o077, 0)
        self.assertEqual(WalletAccounts(self.base / "other").add(secret), second)

    def test_invalid_or_mismatched_key_is_rejected_before_import(self):
        key = "01".zfill(64)
        for value in ("", "0x1234", "00" * 32, f"{protocol.N:064x}", "q" * 64,
                      json.dumps({"private_key": key, "address": self.original}),
                      json.dumps({"private_key": key, "public_key": "03" + "00" * 32}),
                      json.dumps({"private_key": key, "purpose": "direct-v3"})):
            with self.subTest(), self.assertRaisesRegex(ValueError, "private scalar"):
                self.accounts.add(import_secret(value))
        with self.assertRaisesRegex(ValueError, "does not belong"):
            self.accounts.select("0x" + "12" * 20)
        self.assertEqual(self.accounts.addresses(), [self.original])

    def test_backup_restores_all_accounts_selected_address_and_separate_journals(self):
        second = self.accounts.add()
        for address, digit in ((self.original, "4"), (second, "8")):
            directory = self.accounts.account(address)
            vault = settings.wallet_directory(directory) / "bounties" / self.chain.hex()
            vault.mkdir(parents=True)
            (vault / ("0x" + self.chain.hex() + ".json")).write_text(json.dumps({"pending": {"id": "0x" + digit * 64}}))
        self.accounts.select(second)
        archive = self.base / "all.vnte-backup"
        password = "disposable multi address test"
        self.assertEqual(backup_wallet(self.accounts.directory, self.chain.hex(), archive, password), self.original)
        restored = WalletAccounts(self.base / "restored")
        restore_wallet(archive, restored.directory, self.chain.hex(), password)
        self.assertEqual(restored.addresses(), [self.original, second])
        self.assertEqual(open_wallet(restored.active_directory()), second)
        for address, digit in ((self.original, "4"), (second, "8")):
            self.assertEqual(pending_transaction(restored.account(address), self.chain), "0x" + digit * 64)
            target = self.base / (address + ".hex")
            restored.export(address, target)
            self.assertEqual(self.accounts.add(read_secret(target)), address)

    def display(self):
        import tkinter as tk
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk requires a display ({exc})")
        root.withdraw()
        self.addCleanup(close_window, root)
        return root

    def test_queued_finder_resumes_while_another_address_has_auto_claim_off(self):
        root = self.display()
        secondary = self.accounts.add()
        selected = self.accounts.select(secondary)
        finder_rpc, spending_rpc = ("http://127.0.0.1:12001", "http://127.0.0.1:12002")
        for directory, rpc, enabled in ((self.accounts.directory, finder_rpc, True), (selected, spending_rpc, False)):
            save_options(directory / self.chain.hex() / "desktop-miner.json", Options(wallet_rpc=rpc, auto_claim=enabled))
        job = Bounty("0x" + "21" * 32, protocol.encode(protocol.G).hex(), "prefix", "a", 300_000_000, 10, 42, "open")
        market = BountyMarket(LOCAL_V3, "", self.accounts.directory, wallet_rpc=finder_rpc)
        market.save_match(job, 12, "a" * 40, bytes(205), 4, auto_claim=True)
        window = MinerWindow(root, LOCAL_V3, self.accounts.directory, start_tab="miner", node_directory=self.base / "node")
        pane = window.marketplace
        key = (self.accounts.directory, job.ident)
        self.assertFalse(pane.auto_claim.get())
        self.assertEqual(window.directory, selected)
        self.assertEqual(list(pane.claim_queue), [key])
        def pay(signer, action, *, ident, cancel):
            self.assertEqual((action, ident, signer.directory, signer.wallet_node.url),
                             ("auto_claim", job.ident, self.accounts.directory, finder_rpc))
            return {"state": {"finder": self.original}}
        window.wallet_pane.busy = "transaction"
        with patch.object(BountyMarket, "transact", pay), patch.object(pane, "refresh"):
            pane.start_queued_claim()
            self.assertTrue(window.market_wallet_busy(self.accounts.directory))
            self.assertFalse(window.market_wallet_busy(selected))
            kind, value, error, done, _ = pane.replies.get(timeout=5)
            self.assertIsNone(error)
            pane.busy.remove(kind)
            done(value)
        self.assertFalse(pane.claim_queue)
        self.assertIn(self.original[:10], pane.wallet_status.get())
        window.wallet_pane.shutdown()
        pane.shutdown()

    def test_wallet_switch_discards_stale_balance_and_keeps_running_finder(self):
        root = self.display()
        secondary = self.accounts.add()
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def balance(node, address):
            if address == self.original:
                started.set()
                release.wait(8)
            atoms = 100_000_000 if address == self.original else 200_000_000
            return {"height": 10}, {"isSyncing": False, "peers": 1}, {"free": atoms, "held": 0}
        def wait(check):
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                root.update()
                if check():
                    return
                time.sleep(.01)
            self.fail("Wallet GUI did not reach the expected state")
        with patch("vanite.wallet_gui.account_state", side_effect=balance):
            window = MinerWindow(root, LOCAL_V3, self.accounts.directory, start_tab="wallet",
                                 node_directory=self.base / "node")
            pane = window.wallet_pane
            pane.refresh()
            wait(started.is_set)
            window.thread = Mock()
            pane.selector.set(secondary)
            pane.choose_address()
            wait(lambda: pane.ready and pane.address.get() == secondary)
            self.assertEqual(pane.spendable.get(), "2")
            self.assertEqual(pane._market().directory, self.accounts.account(secondary))
            self.assertEqual(window.marketplace.market().directory, self.accounts.directory)
            release.set()
            wait(lambda: pane.replies.empty() and pane.busy is None)
            self.assertEqual(pane.spendable.get(), "2")
            window.thread = None
            window.sync_mining_account()
            self.assertEqual(window.marketplace.market().directory, self.accounts.account(secondary))
            self.assertEqual(open_wallet(WalletAccounts(self.accounts.directory).active_directory()), secondary)
            pane.cancel.set()
            window.marketplace.shutdown()
