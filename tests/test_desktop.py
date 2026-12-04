import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from vanite.bounty_market import Bounty
from vanite.mining_session import Options
from vanite.sdk_mining import PUBLIC_V2
from vanite.wallet_activity import pending_transaction
from vanite.wallet_files import backup_wallet, create_wallet, open_wallet, restore_wallet


class DesktopWalletTest(unittest.TestCase):
    def test_vanity_key_import_and_encrypted_backup_preserve_pending_and_matches(self):
        chain = PUBLIC_V2.chain_id.hex()
        pending = "0x" + "89" * 32
        password = "disposable backup example"
        with TemporaryDirectory() as scratch:
            area = Path(scratch)
            source = area / "vanity.hex"
            source.write_text(f"{42:064x}\n", encoding="ascii")
            directory = area / "original"
            address = create_wallet(directory, key_file=source)
            vault = directory / "wallet" / "bounties" / chain
            vault.mkdir(parents=True)
            (vault / f"0x{chain}.json").write_text(json.dumps({"pending": {"id": pending}}), encoding="utf-8")
            matches = directory / chain / "friend-receipts"
            matches.mkdir(parents=True)
            (matches / "receipt-a1.json").write_text('{"address":"fixture"}', encoding="utf-8")

            archive = area / "wallet.vnte-backup"
            self.assertEqual(backup_wallet(directory, chain, archive, password), address)
            self.assertNotIn(source.read_bytes().strip(), archive.read_bytes())
            restored = area / "restored"
            with self.assertRaisesRegex(ValueError, "password"):
                restore_wallet(archive, restored, chain, "incorrect backup password")
            self.assertFalse(restored.exists())
            self.assertEqual(restore_wallet(archive, restored, chain, password), address)
            self.assertEqual(open_wallet(restored), address)
            self.assertEqual(pending_transaction(restored, PUBLIC_V2.chain_id), pending)
            self.assertEqual((restored / chain / "friend-receipts" / "receipt-a1.json").read_bytes(),
                             (matches / "receipt-a1.json").read_bytes())
            with self.assertRaisesRegex(ValueError, "already exists"):
                restore_wallet(archive, restored, chain, password)

    def test_suffix_uses_same_40_digit_mask_for_the_worker(self):
        self.assertEqual(Options(prefix="beef", personal_search=True, match_kind="suffix").checked().mask,
                         "?" * 36 + "beef")
        self.assertEqual(Options(prefix="cafe", personal_search=True).checked().mask, "cafe")
        with self.assertRaisesRegex(ValueError, "vanity pattern"):
            Options(prefix="", personal_search=True).checked()

    def test_bounty_view_skips_closed_pages_and_keeps_closed_lookup_available(self):
        import tkinter as tk
        from vanite.bounty_market_gui import MarketplacePane

        try:
            root = tk.Tk()
        except tk.TclError:
            self.skipTest("A display is required for Tk integration.")
        root.withdraw()
        head = {"height": 30, "hash": "0x" + "61" * 32}
        jobs = {
            status: Bounty("0x" + f"{pos:064x}", "", "prefix", "caf", 200_000_000, 1, 720, status)
            for pos, status in enumerate(("paid", "expired", "open", "reserved"), 1)
        }
        closed = [jobs["paid"], jobs["expired"]]
        active = [jobs["open"], jobs["reserved"]]
        node = SimpleNamespace(tip=lambda: head, rpc=lambda method, ident, _: {"free": 0})
        market = SimpleNamespace(
            node=node, directory=Path("."),
            local_ids=lambda **kw: [],
            page=lambda head, cursor: (head or {"height": 30, "hash": "0x" + "61" * 32},
                                       active if cursor else closed, None if cursor else "next"),
        )

        def settle(pane):
            deadline = time.monotonic() + 4
            while pane.busy and time.monotonic() < deadline:
                root.update()
                time.sleep(0.01)
            self.assertFalse(pane.busy)

        try:
            app = SimpleNamespace(node=tk.StringVar(root, "http://127.0.0.1:9944"), network=PUBLIC_V2)
            pane = MarketplacePane(root, app)
            with patch.object(pane, "market", return_value=market), \
                 patch("vanite.bounty_market_gui.settings.local_wallet", return_value=("11" * 20, None)):
                pane.refresh()
                settle(pane)
                self.assertEqual(set(pane.jobs), {job.ident for job in active})
                pane.include_closed.set(True)
                pane.refresh()
                settle(pane)
                self.assertEqual(set(pane.jobs), {job.ident for job in closed})
                pane.refresh(more=True)
                settle(pane)
                self.assertEqual(set(pane.jobs), {job.ident for job in active})
            pane.shutdown()
        finally:
            root.destroy()
