import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from hashlib import blake2b
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from vanite import cli, keys, mining, mining_session, protocol
from vanite.sdk_mining import V3_NETWORK, SdkMiningNode, SdkWork


def wallet_command(*args):
    output = io.StringIO()
    with patch.object(sys, "argv", ["vanite-wallet", *map(str, args)]), redirect_stdout(output):
        cli.wallet()
    return json.loads(output.getvalue())


class FriendSearchTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.owner = self.root / "owner"
        self.finder = self.root / "finder"
        public_file = wallet_command("create-request", self.owner, "--prefix", "?")["public_request"]
        self.request = self.root / "received-request.json"
        self.request.write_bytes(Path(public_file).read_bytes())
        self.public = mining.read_public_request(self.request)["public_key"]

    def test_request_is_public_only_and_cannot_replace_an_existing_owner(self):
        secret_before = (self.owner / "buyer-key.json").read_bytes()
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            wallet_command("create-request", self.owner)
        self.assertEqual((self.owner / "buyer-key.json").read_bytes(), secret_before)
        self.request.write_bytes(secret_before)
        with self.assertRaisesRegex(ValueError, "public disposable"):
            mining.read_public_request(self.request)

    def test_friend_search_requires_a_prefix_and_excludes_bounties(self):
        for args in ([], ["--prefix", ""], ["--bounty", "0x" + "11" * 32]):
            with self.subTest(args=args), patch.object(sys, "argv", ["vanite-miner", "--public-request",
                            str(self.request), *args]), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                cli.miner()
        existing = mining_session.Options(**{"prefix": "cafe", "personal_search": True}).checked()
        self.assertEqual(existing.public_request, "")
        with patch.object(sys, "argv", ["vanite-miner", "--prefix", "ab", "--public-request", ""]), \
                redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.miner()

    def test_offline_recovery_checks_owner_prefix_and_existing_export(self):
        offset = 42
        point = protocol.add(protocol.decode(bytes.fromhex(self.public)), keys.public_from_secret(offset))
        address = protocol.address(point).hex()
        receipt = self.root / "receipt.json"
        data = {"buyer_point": self.public, "offset": f"{offset:064x}", "address": address, "pattern": address[:4]}
        receipt.write_text(json.dumps(data))
        output = wallet_command("recover-receipt", self.owner, receipt)
        self.assertEqual(output["address"], address)
        self.assertEqual(wallet_command("recover-receipt", self.owner, receipt), output)
        export = Path(output["export_file"])
        self.assertEqual(export.parent, self.owner)
        self.assertEqual(protocol.address(keys.public_from_secret(int(export.read_text(), 16))).hex(), address)
        wallet_command("create-request", self.finder, "--prefix", "?")
        with self.assertRaisesRegex(ValueError, "different public request"):
            keys.export_receipt_key(self.finder, receipt)
        self.assertFalse(list(self.finder.glob("vanity-*.hex")))
        receipt.write_text(json.dumps(dict(data, pattern="1" if address[0] == "0" else "0")))
        with self.assertRaisesRegex(ValueError, "pattern"):
            keys.export_receipt_key(self.owner, receipt)
        receipt.write_text(json.dumps(data))
        export.write_text("existing file")
        with self.assertRaisesRegex(ValueError, "preserved"):
            keys.export_receipt_key(self.owner, receipt)
        self.assertEqual(export.read_text(), "existing file")

    def test_owner_pattern_is_required_and_request_yields_one_address(self):
        folder = self.root / "strict"
        public = keys.create(folder, mask="a")["public_key"]
        base = protocol.decode(bytes.fromhex(public))
        matches = []
        wrong = None
        for offset in range(1, 256):
            address = protocol.address(protocol.add(base, keys.public_from_secret(offset))).hex()
            row = {"buyer_point": public, "address": address, "offset": f"{offset:x}"}
            if address.startswith("a"):
                matches.append(row)
            else:
                wrong = row
            if wrong and len(matches) >= 2:
                break
        self.assertGreaterEqual(len(matches), 2)
        path = self.root / "returned.json"
        for extra in ({}, {"pattern": "?"}):
            path.write_text(json.dumps({**wrong, **extra}))
            with self.assertRaisesRegex(ValueError, "approved pattern"):
                keys.export_receipt_key(folder, path)
        path.write_text(json.dumps(matches[0]))
        export = keys.export_receipt_key(folder, path)
        self.assertNotIn("private_key", json.loads((folder / "buyer-key.json").read_bytes()))
        self.assertEqual(keys.export_receipt_key(folder, path), export)
        path.write_text(json.dumps(matches[1]))
        with self.assertRaisesRegex(ValueError, "single-use"):
            keys.export_receipt_key(folder, path)
        self.assertEqual(list(folder.glob("vanity-*.hex")), [export])

    def test_desktop_chooses_only_public_files_and_returns_receipt_paths(self):
        try:
            import tkinter as tk
            from vanite import miner_gui
            window = tk.Tk()
        except ImportError:
            self.skipTest("Tk is unavailable")
        except tk.TclError:
            self.skipTest("A desktop display is unavailable")
        window.withdraw()
        from tk_window import close_window
        self.addCleanup(close_window, window)
        app = miner_gui.MinerWindow(window, V3_NETWORK, self.finder)
        with patch.object(miner_gui, "launch") as launch, \
                patch.object(sys, "argv", ["vanite-miner", "--gui", "--prefix", "cafe"]):
            cli.miner()
            self.assertEqual(launch.call_args.kwargs["overrides"]["public_request"], "")
        with patch.object(miner_gui.filedialog, "askopenfilename", return_value=str(self.request)):
            app.choose_request()
        self.assertTrue(app.personal_search.get())
        self.assertEqual(app.public_request.get(), str(self.request))
        with patch.object(miner_gui.filedialog, "askopenfilename", return_value=str(self.owner / "buyer-key.json")), \
                patch.object(miner_gui.messagebox, "showerror") as error:
            app.choose_request()
            error.assert_called_once()
        self.assertEqual(app.public_request.get(), str(self.request))
        with patch.object(miner_gui.filedialog, "askdirectory", return_value=str(self.root)), \
                patch.object(window, "clipboard_clear"), patch.object(window, "clipboard_append") as copied, \
                patch.object(miner_gui.messagebox, "showinfo"):
            app.create_request()
            owner_request = Path(copied.call_args.args[0])
        self.assertEqual(owner_request.name, "public-request.json")
        owner_point = mining.read_public_request(owner_request)["public_key"]
        point = protocol.add(protocol.decode(bytes.fromhex(owner_point)), keys.public_from_secret(13))
        address = protocol.address(point).hex()
        app.friend_receipts.mkdir(parents=True)
        receipt = app.friend_receipts / "receipt-example.json"
        receipt.write_text(json.dumps({"buyer_point": owner_point, "offset": "0d", "address": address, "pattern": address[:3]}))
        app._event({"event": "vanity_match", "receipt": str(receipt), "address": address, "pattern": address[:3]})
        self.assertTrue(app.export.instate(["disabled"]))
        self.assertTrue(app.copy_receipt.instate(["!disabled"]))
        with patch.object(window, "clipboard_clear"), patch.object(window, "clipboard_append") as copied:
            app.copy_receipt_path()
            copied.assert_called_once_with(str(receipt))
        with patch.object(miner_gui.filedialog, "askdirectory", return_value=str(owner_request.parent)), \
                patch.object(miner_gui.filedialog, "askopenfilename", return_value=str(receipt)), \
                patch.object(miner_gui.messagebox, "showinfo") as done:
            app.recover_receipt()
            done.assert_called_once()
        self.assertTrue((owner_request.parent / f"vanity-{address}.hex").is_file())

    @unittest.skipUnless(os.environ.get("VANITE_WORKER"), "set VANITE_WORKER to exercise the native worker")
    def test_worker_finds_a_friends_address_and_mines_for_the_finder(self):
        genesis = V3_NETWORK.chain_id
        tip = {"genesis": "0x" + genesis.hex(), "hash": "0x" + genesis.hex(), "height": 0}
        reward = "12" * 20
        proposals = {}
        receipts = []
        batches = []

        def rpc(node, method, *params):
            if method == "vanity_tip":
                return tip.copy()
            if method == "chain_getBlockHash":
                return tip["genesis"] if params == (0,) else tip["hash"]
            if method == "system_health":
                return {"isSyncing": False, "peers": 1}
            if method == "vanity_getWork":
                job, = params
                self.assertEqual(job["recipient"], "0x" + reward)
                self.assertNotEqual(job["base"], self.public)
                base, extra = bytes.fromhex(job["base"]), bytes.fromhex(job["extra"])
                height = tip["height"] + 1
                parent = bytes.fromhex(tip["hash"][2:])
                payload = (123).to_bytes(8, "little") + bytes.fromhex(reward) + base + extra
                header = parent + bytes([height << 2]) + bytes(64) + b"\x04\x06pow_\x35\x01" + payload
                work = protocol.Header(1, genesis, height, parent, blake2b(header, digest_size=32).digest(),
                                       123, bytes.fromhex(reward), base, extra, (1 << 160) - 1)
                block = (header + b"\x00").hex()
                result = {"preheader": work.serialize().hex(), "block": block, "target": str(work.target)}
                proposals[block] = SdkWork.parse(result)
                return result
            self.assertEqual(method, "vanity_submitWork")
            block, counter = params
            work = replace(proposals[block], counter=counter)
            tip.update(height=work.header().height, hash=work.identifier)
            return work.identifier

        run = mining_session.run_session

        def bounded_session(network, directory, options, stop, report, target):
            def inspect(event):
                if event["event"] == "mining_retry":
                    self.fail(event["error"])
                if event["event"] == "vanity_match":
                    receipts.append(Path(event["receipt"]))
                if event["event"] == "mining_batch":
                    batches.append(event)
                    if receipts or len(batches) == 3:
                        stop.set()
            return run(network, directory, options, stop, inspect, target)

        backend = os.environ.get("VANITE_TEST_BACKEND", "cpu")
        args = ["vanite-miner", "--directory", str(self.finder), "--backend", backend, "--recipient", reward,
                "--prefix", "?", "--public-request", str(self.request)]
        with patch.object(sys, "argv", args), patch.object(SdkMiningNode, "rpc", rpc), \
                patch.object(mining_session, "run_session", bounded_session):
            cli.miner()
        self.assertTrue(receipts)
        self.assertGreater(batches[-1]["blocks_accepted"], 0)
        self.assertFalse(list(self.finder.rglob("buyer-key.json")))
        self.assertEqual(receipts[0].parent, self.finder / genesis.hex() / "friend-receipts")
        result = wallet_command("recover-receipt", self.owner, receipts[0])
        self.assertTrue(protocol.mask_match(bytes.fromhex(result["address"]), "?"))
        self.assertEqual(Path(result["export_file"]).parent, self.owner)
