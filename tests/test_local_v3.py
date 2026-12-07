"""Run against a disposable v3 node on loopback with VANITE_V3_INTEGRATION=1."""
from dataclasses import replace
import json
import os
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from vanite import keys, protocol, settings, wallet_files
from vanite.bounty_market import Bounty, BountyMarket, SearchTarget
from vanite.ledger import Wallet
from vanite.mining_session import Options, run_session
from vanite.sdk_mining import LOCAL_V3, SdkMiningNode
from vanite.wallet_accounts import WalletAccounts


@unittest.skipUnless(os.environ.get("VANITE_V3_INTEGRATION") == "1", "requires a disposable local v3 node")
class LocalV3Test(unittest.TestCase):
    def test_auto_claim_recovers_after_a_lost_submission_reply(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            accounts = WalletAccounts(root / "wallet-profile")
            buyer = BountyMarket(LOCAL_V3, "", accounts.directory)
            second = accounts.add()
            finder = BountyMarket(LOCAL_V3, "", accounts.select(second))
            buyer_address = settings.local_wallet(buyer.directory)[0]
            finder_address = "0x" + settings.local_wallet(finder.directory)[0]
            node = SdkMiningNode(LOCAL_V3.default_rpc, LOCAL_V3.chain_id, buyer_address)

            def mine(*_):
                template = node.template(None, time.time_ns())
                header = template.header()
                counter = next(i for i in range(10000) if int.from_bytes(protocol.candidate(header, i)[3], "big") <= header.target)
                self.assertTrue(node.submit(replace(template, counter=counter)))

            mine()
            with patch.object(Wallet, "pause", mine):
                buyer.transact("send", destination=finder_address, amount="2")
                opened = buyer.transact("post", kind="prefix", pattern="a", amount="3", lifetime=128)
            ident = opened["id"]
            target = SearchTarget(auto_claim=True)
            target.select(finder.searchable_listing(ident))
            stop = threading.Event()
            timeout = threading.Timer(45, stop.set)
            timeout.start()
            def on_event(event):
                if event["event"] == "bounty_match":
                    self.assertTrue(event["auto_claim"])
                    stop.set()
            try:
                run_session(LOCAL_V3, finder.directory, Options(backend="cpu", recipient=buyer_address), stop, on_event, target)
            finally:
                timeout.cancel()
            self.assertEqual(list(finder.queued_claims()), [ident])
            mine()
            mine()
            before = node.rpc("vanity_account", finder_address, None)
            with patch.object(Wallet, "pause", side_effect=ConnectionResetError("lost connection")), \
                    self.assertRaises(ConnectionResetError):
                finder.transact("auto_claim", ident=ident)
            journal = finder.vault / ("0x" + LOCAL_V3.chain_id.hex() + ".json")
            signed = json.loads(journal.read_bytes())["pending"]
            self.assertIn(signed["wire"], node.rpc("author_pendingExtrinsics"))
            accounts.select(accounts.primary())
            self.assertFalse(list(buyer.queued_claims()))
            finder = BountyMarket(LOCAL_V3, "", WalletAccounts(accounts.directory).account(second))
            with patch.object(Wallet, "wire", side_effect=AssertionError("signed a second time")), \
                    patch.object(Wallet, "pause", mine):
                self.assertEqual(finder.transact("auto_claim", ident=ident)["state"]["finder"], finder_address)
                self.assertIsNone(finder.transact("auto_claim", ident=ident))
            after = node.rpc("vanity_account", finder_address, None)
            self.assertEqual(after["nonce"], before["nonce"] + 1)
            fee = before["free"] + opened["amount"] - after["free"]
            self.assertTrue(0 < fee <= 100_000_000)
            self.assertNotIn("pending", json.loads(journal.read_bytes()))
            self.assertEqual(list(finder.queued_claims()), [])
            self.assertTrue(finder.match_file(ident).is_file())

    def test_signed_payment_bounty_claim_and_archived_recovery(self):
        with TemporaryDirectory() as temp:
            buyer = BountyMarket(LOCAL_V3, "https://unused.invalid", Path(temp) / "buyer")
            finder = BountyMarket(LOCAL_V3, "https://unused.invalid", Path(temp) / "finder")
            buyer_address = settings.local_wallet(buyer.directory)[0]
            finder_address = settings.local_wallet(finder.directory)[0]
            node = SdkMiningNode(LOCAL_V3.default_rpc, LOCAL_V3.chain_id, buyer_address)

            def mine(*_):
                template = node.template(None, 1)
                for counter in range(10000):
                    if int.from_bytes(protocol.candidate(template.header(), counter)[3], "big") <= template.header().target:
                        self.assertTrue(node.submit(replace(template, counter=counter)))
                        return
                self.fail("Unexpected target for the local rehearsal chain")

            buyer.node.rpc = finder.node.rpc = lambda *_: self.fail("wallet consulted the listing RPC")
            mine()
            with patch.object(Wallet, "pause", mine):
                payment = buyer.transact("send", destination="0x" + finder_address, amount="2")
                self.assertGreater(payment["fee"], 0)
                self.assertEqual(node.rpc("vanity_account", "0x" + finder_address, None)["free"], 200_000_000)
                with patch.object(Wallet, "pause", side_effect=ValueError("paused opening")), \
                        self.assertRaisesRegex(ValueError, "paused opening"):
                    buyer.transact("post", kind="prefix", pattern="a", amount="3", lifetime=32)
                opening_id, = buyer.local_ids(buyers_only=True)
                mine()
                buyer.transact("resume")
                opened = buyer.transact("show", ident=opening_id)
                self.assertEqual(opened["state"]["status"], "open")
                job = Bounty.from_record(opened["id"], opened)
                target = SearchTarget()
                target.select(job)
                stop = threading.Event()
                def report(event):
                    if event["event"] == "mining_retry":
                        self.fail(event["error"])
                    if event["event"] == "bounty_match":
                        stop.set()
                deadline = threading.Timer(90, stop.set)
                deadline.start()
                try:
                    # Mine to a different block reward address and bind the bounty work to the finder wallet.
                    run_session(LOCAL_V3, finder.directory, Options(backend="cpu", recipient=buyer_address),
                                stop, report, target)
                finally:
                    deadline.cancel()
                match = json.loads(finder.match_file(job.ident).read_bytes())
                address = bytes.fromhex(match["address"])
                with self.assertRaisesRegex(ValueError, "different bounty terms"):
                    finder.transact("claim", ident=job.ident, approved=replace(job, amount=job.amount+1))
                mine()
                mine()
                # Interrupt after broadcast, then resume from the durable journal on the validating node.
                with patch.object(Wallet, "pause", side_effect=ValueError("paused test wallet")):
                    with self.assertRaisesRegex(ValueError, "paused test wallet"):
                        finder.transact("claim", ident=job.ident, approved=job)
                mine()
                resumed = finder.transact("resume")
                self.assertGreater(resumed["fee"], 0)
                paid = finder.transact("claim", ident=job.ident, approved=job)
                self.assertEqual(paid["state"]["finder"], "0x"+finder_address)
                self.assertEqual(paid["vanity_address"], "0x"+address.hex())
                self.assertEqual(node.rpc("vanity_account", "0x"+buyer_address, None)["held"], 0)
                unpaid = buyer.transact("post", kind="suffix", pattern="f", amount="1", lifetime=6, allow_short_lifetime=True)
                self.assertNotEqual(opened["buyer"], unpaid["buyer"])
                while node.tip()["height"] < max(unpaid["refund"], opened["refund"]):
                    mine()
                self.assertIsNone(node.rpc("vanity_bounty", opened["id"], None))
                self.assertIsNone(node.rpc("vanity_bounty", unpaid["id"], None))
                self.assertEqual(node.rpc("vanity_account", "0x"+buyer_address, None)["held"], 0)
                recovered = buyer.transact("recover", ident=job.ident)
                self.assertEqual(recovered["address"], "0x"+address.hex())
                final = int(json.loads(Path(recovered["saved"]).read_bytes())["private_key"], 16)
                self.assertEqual(protocol.address(keys.public_from_secret(final)), address)
                Path(recovered["saved"]).rename(Path(temp) / "moved-export.json")
                chain = LOCAL_V3.chain_id.hex()
                backup = Path(temp) / "buyer.backup"
                wallet_files.backup_wallet(buyer.directory, chain, backup, "local-test-backup")
                restored = BountyMarket(LOCAL_V3, LOCAL_V3.default_rpc, Path(temp) / "restored")
                wallet_files.restore_wallet(backup, restored.directory, chain, "local-test-backup")
                self.assertIn(job.ident, restored.local_ids(buyers_only=True))
                delivered = restored.transact("recover", ident=job.ident)
                self.assertEqual(Path(delivered["saved"]).read_bytes(), (Path(temp) / "moved-export.json").read_bytes())

                from contextlib import closing
                from web import data
                from web.chain import Index, Node, connect
                index = Index(Path(temp) / "explorer.sqlite3", Node(LOCAL_V3.default_rpc))
                with closing(connect(index.path)) as db:
                    while not index.step(db):
                        pass
                    archived = data.lookup(db, index.node, "bounty", job.ident, data.state(db))
                    self.assertEqual((archived["status"], archived["amount"]), ("paid", "300000000"))
                    row = db.execute("SELECT kind,fee FROM txs WHERE hash=?", (payment["transaction"],)).fetchone()
                    self.assertEqual((row["kind"], int(row["fee"])), ("Transfer", payment["fee"]))

    def test_two_personal_deliveries_use_independent_requests(self):
        with TemporaryDirectory() as temp:
            directory = Path(temp)
            receipts = []
            stop = threading.Event()
            def report(event):
                if event["event"] == "mining_retry":
                    self.fail(event["error"])
                if event["event"] == "vanity_match":
                    receipts.append(Path(event["receipt"]))
                    if len(receipts) == 2:
                        stop.set()
            deadline = threading.Timer(90, stop.set)
            deadline.start()
            try:
                run_session(LOCAL_V3, directory, Options(backend="cpu", prefix="a", personal_search=True), stop, report)
            finally:
                deadline.cancel()
            self.assertEqual(len(receipts), 2)
            rows = [json.loads(receipt.read_bytes()) for receipt in receipts]
            self.assertNotEqual(rows[0]["buyer_point"], rows[1]["buyer_point"])
            wallet = directory / LOCAL_V3.chain_id.hex() / "vanity" / "wallet"
            for row, receipt in zip(rows, receipts):
                export = keys.export_receipt_key(wallet, receipt)
                self.assertEqual(protocol.address(keys.public_from_secret(int(export.read_text(),16))).hex(), row["address"])
                self.assertTrue(row["address"].startswith("a"))

    @unittest.skipUnless(os.environ.get("VANITE_V3_SECOND_NODE") == "1", "requires a second rehearsal validator")
    def test_validators_sync_the_same_selected_chain(self):
        primary = SdkMiningNode(LOCAL_V3.default_rpc, LOCAL_V3.chain_id)
        secondary = SdkMiningNode(os.environ.get("VANITE_V3_SECOND_RPC", "http://127.0.0.1:9947"), LOCAL_V3.chain_id)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            anchor = primary.tip()
            follower = secondary.tip()
            if anchor["height"] > 0 and anchor["hash"] == follower["hash"]:
                self.assertEqual(anchor["work"], follower["work"])
                self.assertEqual(anchor["genesis"], follower["genesis"])
                self.assertGreaterEqual(secondary.rpc("system_health")["peers"], 1)
                return
            time.sleep(0.5)
        self.fail("The second local validator did not reach the selected tip.")
