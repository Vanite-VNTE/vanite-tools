import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import hashlib
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from tk_window import close_window

from vanite import keys, protocol
from vanite.bounty_market import Bounty, SearchTarget
from vanite.mining_session import Options
from vanite.sdk_mining import LOCAL_V3
from vanite.wallet_activity import pending_transaction
from vanite.wallet_files import backup_wallet, create_wallet, open_wallet, restore_wallet


class DesktopLayoutTest(unittest.TestCase):
    def test_sidebar_fits_the_logo_at_different_display_scales(self):
        import tkinter as tk
        from vanite.desktop_ui import workspace

        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable ({exc})")
        root.attributes("-alpha", 0)
        self.addCleanup(close_window, root)
        self.addCleanup(root.tk.call, "tk", "scaling", root.tk.call("tk", "scaling"))
        for dpi in (96, 144, 192):
            root.tk.call("tk", "scaling", dpi / 72)
            window = tk.Toplevel(root)
            window.attributes("-alpha", 0)
            app = SimpleNamespace(root=window, network=LOCAL_V3)
            workspace(app)
            rail = app.nav.master
            brand, = rail.grid_slaves(row=0, column=0)
            mark = next(label for label in brand.winfo_children() if label.cget("image"))
            word = next(label for label in brand.winfo_children() if label.cget("text") == "Vanite")
            self.assertAlmostEqual(app.logo.width(), min(app.icon.width(), window.winfo_pixels("24p")), delta=2)
            for size in ("1120x770", "840x550", "1366x768", "1920x1080", "840x550", "1120x770"):
                with self.subTest(dpi=dpi, size=size):
                    window.geometry(size)
                    window.update()
                    self.assertTrue(word.winfo_ismapped())
                    self.assertGreaterEqual(mark.winfo_width(), mark.winfo_reqwidth())
                    self.assertGreaterEqual(word.winfo_width(), word.winfo_reqwidth())
                    self.assertLessEqual(mark.winfo_rootx() + mark.winfo_width(), word.winfo_rootx())
                    self.assertLess(word.winfo_rootx() + word.winfo_width(), rail.winfo_rootx() + rail.winfo_width())
            window.destroy()

    def test_narrow_page_wraps_actions_and_scrolls_to_keyboard_focus(self):
        import tkinter as tk
        from tkinter import ttk
        from vanite.desktop_ui import layout_toolbar, scrollable_body

        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable ({exc})")
        self.addCleanup(close_window, root)
        root.attributes("-alpha", 0)
        page = ttk.Frame(root)
        page.pack(fill="both", expand=True)
        body = scrollable_body(page)
        bar = ttk.Frame(body)
        bar.pack(fill="x")
        actions = [ttk.Button(bar, text=name, width=12) for name in ("Search", "Claim", "More actions")]
        layout_toolbar(bar, *actions)
        panel = ttk.Frame(body)
        panel.pack(fill="x")
        ttk.Frame(panel, height=250).pack()
        actions_row = ttk.Frame(panel)
        actions_row.pack(fill="x")
        last = ttk.Button(actions_row, text="Last action")
        last.pack()
        ttk.Frame(panel, height=250).pack()
        for width, wrapped in ((720, False), (230, True), (720, False)):
            root.geometry(f"{width}x150")
            root.update()
            with self.subTest(width=width):
                self.assertEqual(actions[0].winfo_y() < actions[-1].winfo_y(), wrapped)
                for button in actions:
                    self.assertLessEqual(button.winfo_x() + button.winfo_reqwidth(), bar.winfo_width())
        root.focus_force()
        root.update()
        last.focus_force()
        root.update()
        self.assertGreater(body.master.yview()[0], 0)
        self.assertGreaterEqual(last.winfo_rooty(), body.master.winfo_rooty())
        self.assertLessEqual(last.winfo_rooty() + last.winfo_height(), body.master.winfo_rooty() + body.master.winfo_height())


class DesktopWalletTest(unittest.TestCase):
    def test_vanity_key_import_and_encrypted_backup_preserve_pending_and_matches(self):
        chain = LOCAL_V3.chain_id.hex()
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
            if os.name == "posix":
                self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
            if os.name == "nt":
                import csv
                import subprocess
                owner = subprocess.check_output(["whoami", "/user", "/fo", "csv", "/nh"], text=True)
                sid = next(csv.reader(owner.splitlines()))[1]
                descriptor = area / "archive-acl.txt"
                subprocess.run(["icacls", str(archive), "/save", str(descriptor)], capture_output=True, check=True)
                dacl = descriptor.read_text(encoding="utf-16-le").splitlines()[1]
                self.assertRegex(dacl, rf"^D:P[A-Z]*\(A;;FA;;;{sid}\)$")
            original = archive.read_bytes()
            with self.assertRaises(FileExistsError):
                backup_wallet(directory, chain, archive, password)
            self.assertEqual(archive.read_bytes(), original)
            restored = area / "restored"
            with self.assertRaisesRegex(ValueError, "password"):
                restore_wallet(archive, restored, chain, "incorrect backup password")
            self.assertFalse(restored.exists())
            self.assertEqual(restore_wallet(archive, restored, chain, password), address)
            self.assertEqual(open_wallet(restored), address)
            self.assertEqual(pending_transaction(restored, LOCAL_V3.chain_id), pending)
            self.assertEqual((restored / chain / "friend-receipts" / "receipt-a1.json").read_bytes(),
                             (matches / "receipt-a1.json").read_bytes())
            with self.assertRaisesRegex(ValueError, "already exists"):
                restore_wallet(archive, restored, chain, password)

    def test_portable_backup_carries_only_bound_direct_keys(self):
        with TemporaryDirectory() as scratch:
            area = Path(scratch)
            owner = area / "owner"
            create_wallet(owner)
            chain = LOCAL_V3.chain_id.hex()
            root = owner / chain / "vanity" / "wallet"
            completed, public = keys.personal_request(root, "?")
            unused, _ = keys.personal_request(root, "?")
            # A CLI request can also occupy this older supported location.
            keys.create(area / "older", mask="?")
            for name in ("buyer-key.json", "public-request.json"):
                (root / name).write_bytes((area / "older" / name).read_bytes())
            offset = 17
            point = protocol.add(protocol.decode(bytes.fromhex(public["public_key"])), keys.public_from_secret(offset))
            addr = protocol.address(point).hex()
            (root / "receipts").mkdir()
            name = hashlib.sha256(bytes.fromhex(public["public_key"])).hexdigest()
            receipt = root / "receipts" / f"receipt-{name}.json"
            receipt.write_text(json.dumps({"buyer_point":public["public_key"],"offset":"11","address":addr}))
            archive = area / "backup"
            password = "disposable archive fixture"
            backup_wallet(owner, chain, archive, password)
            restored = area / "restored"
            restore_wallet(archive, restored, chain, password)
            copy = restored / chain / "vanity" / "wallet"
            self.assertFalse((copy / unused.relative_to(root) / "buyer-key.json").exists())
            self.assertFalse((copy / "buyer-key.json").exists())
            self.assertIn("private_key", json.loads((root / "buyer-key.json").read_bytes()))
            recovered = keys.export_receipt_key(copy, copy / "receipts" / receipt.name)
            self.assertEqual(protocol.address(keys.public_from_secret(int(recovered.read_text(),16))).hex(), addr)
            with self.assertRaisesRegex(ValueError, "valid private scalar"):
                create_wallet(area / "bad", key_file=unused / "buyer-key.json")
            with self.assertRaisesRegex(ValueError, "single-use"):
                open_wallet(unused)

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
            for pos, status in enumerate(("paid", "expired", "open"), 1)
        }
        closed = [jobs["paid"], jobs["expired"]]
        active = [jobs["open"]]
        node = SimpleNamespace(tip=lambda: head, rpc=lambda method, ident, _: {"free": 0})
        market = SimpleNamespace(
            node=node, wallet_node=node, directory=Path("."),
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
            app = SimpleNamespace(search_target=SearchTarget(), auto_claim_directories=lambda: (), node=tk.StringVar(root, LOCAL_V3.default_rpc),
                                  wallet_rpc=tk.StringVar(root, LOCAL_V3.default_rpc), network=LOCAL_V3)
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
            close_window(root)
