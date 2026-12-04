import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from vanite import protocol, sdk_tx, settings
from vanite.bounty_market import BountyMarket, desktop_sign
from vanite.ledger import Wallet, WalletContext, secret
from vanite.sdk_mining import LOCAL_V3, PUBLIC_V2
from vanite.wallet_import import import_v2


class ParticipantTest(unittest.TestCase):
    def test_untrusted_decimals_rejected_before_local_key_use(self):
        for decimals in (9, 7, True, "8"):
            def wrong_scale(method, *args):
                if method == "vanity_issuance":
                    return {"decimals": decimals}
                return self.rpc(method, *args)
            with self.subTest(decimals=decimals):
                signer = Mock(side_effect=AssertionError("unexpected key use"))
                with self.assertRaisesRegex(ValueError, "denomination"):
                    Wallet(self.genesis, context=WalletContext(self.source, wrong_scale, self.wallet.head, signer),
                           participant_key=secret())
                signer.assert_not_called()

    def test_claim_and_resume_use_validating_node(self):
        # An unavailable local validator must stop even a retry before contacting a selected RPC.
        market = BountyMarket(LOCAL_V3, "https://remote.example", self.dest)
        for action in ("claim", "resume"):
            with self.subTest(action=action), patch.object(market.node, "rpc", side_effect=AssertionError("remote call")), \
                    patch.object(market.node, "ready") as remote, \
                    patch("vanite.sdk_mining.SdkMiningNode.ready", side_effect=ValueError("local unavailable")):
                with self.assertRaisesRegex(ValueError, "local unavailable"):
                    market.transact(action)
                remote.assert_not_called()

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "standalone"
        self.source.mkdir()
        self.dest = self.root / "imported"
        self.genesis = "0x" + LOCAL_V3.chain_id.hex()
        self.queue = []
        self.signer = Mock(wraps=desktop_sign)
        self.wallet = Wallet(self.genesis, participant_key=secret(), context=WalletContext(
            self.source, self.rpc, lambda: {"height": 10, "hash": self.genesis}, self.signer))
        self.address = self.wallet.account("participant")["address"]

    def rpc(self, method, *params):
        return {
            "state_getRuntimeVersion": {"specName": "vanite-testnet-v3", "specVersion": 3, "transactionVersion": 3},
            "vanity_issuance": {"decimals": 8},
            "vanity_account": {"free": 100_000_000_000, "nonce": 8},
            "author_pendingExtrinsics": self.queue,
        }[method]

    def test_open_requires_window_before_signing(self):
        original = self.wallet.path.read_bytes()
        for pool_count, minimum in ((0, 7), (60, 7)):
            self.queue[:] = [None] * pool_count
            with self.subTest(minimum=minimum):
                self.assertEqual(self.wallet.minimum_claim_window(), minimum)
                self.signer.reset_mock()
                with self.assertRaisesRegex(ValueError, f"at least {minimum}"):
                    self.wallet.open("prefix", "ab", self.wallet.coin, minimum - 1)
                self.signer.assert_not_called()
                self.assertEqual(self.wallet.path.read_bytes(), original)
        self.queue.clear()
        with patch.object(self.wallet, "include"), patch.object(self.wallet, "show"):
            self.wallet.open("prefix", "a", self.wallet.coin, 16)
            self.wallet.open("prefix", "b", self.wallet.coin, 6, allow_short_lifetime=True)
        self.assertEqual(len(self.wallet.jobs), 2)

    def test_repeated_postings_use_distinct_buyer_points(self):
        with patch.object(self.wallet, "include"), patch.object(self.wallet, "show"):
            for _ in range(2):
                self.wallet.open("prefix", "e", self.wallet.coin, 16)
        jobs = list(self.wallet.jobs.values())
        self.assertEqual(len(jobs), 2)
        points = [sdk_tx.decode(job["open_wire"])[4][:33].hex() for job in jobs]
        self.assertNotEqual(points[0], points[1])
        participant = self.wallet.account("participant")
        self.assertNotIn(participant["public"], points)
        with patch.object(self.wallet, "include") as submit:
            for used in (participant["secret"], jobs[0]["buyer_secret"]):
                with patch("vanite.ledger.secret", return_value=used), self.assertRaisesRegex(ValueError, "fresh key"):
                    self.wallet.open("suffix", "e", self.wallet.coin, 16)
            submit.assert_not_called()

    def paid_request(self):
        # With this test buyer key, offsets 1 and 38 both satisfy the approved prefix.
        with patch("vanite.ledger.secret", return_value=f"{5:064x}"), patch.object(self.wallet, "include"), \
                patch.object(self.wallet, "show"):
            self.wallet.open("prefix", "e", self.wallet.coin, 16)
        self.wallet.save()
        ident = self.wallet.data["latest"]
        buyer = sdk_tx.decode(self.wallet.jobs[ident]["open_wire"])[4][:33].hex()
        return ident, {"buyer": buyer, "kind": "prefix", "pattern": "e", "amount": self.wallet.coin,
                       "state": {"status": "paid", "scalar": f"{1:064x}"}}

    def test_recovery_keeps_one_address_after_export_failure_restart_and_a_different_receipt(self):
        ident, paid = self.paid_request()
        with patch.object(self.wallet, "record", return_value=paid):
            shown = self.wallet.show(ident)
            self.assertTrue(shown["buyer_key_verified"])
            self.assertNotIn(f"{6:064x}", json.dumps(shown))
            original = shown["vanity_address"]
            with patch("vanite.ledger.publish_private", side_effect=OSError("export interrupted")), \
                    self.assertRaisesRegex(OSError, "export interrupted"):
                self.wallet.recover(ident)
        saved_job = json.loads(self.wallet.path.read_bytes())["jobs"][ident]
        self.assertNotIn("buyer_secret", saved_job)
        self.assertEqual(saved_job["used_address"], original)
        export = self.source / ("buyer-" + ident[2:] + ".json")
        self.assertFalse(export.exists())

        wallet = Wallet(self.genesis, context=self.wallet.context, participant_key=self.wallet.account("participant")["secret"])
        replacement = {**paid, "state": {"status": "paid", "scalar": f"{38:064x}"}}
        with patch.object(wallet, "record", return_value=replacement):
            public = wallet.show(ident)
            self.assertTrue(public["vanity_address"].startswith("0xe"))
            self.assertNotEqual(public["vanity_address"], original)
            self.assertEqual(public["selected_address"], original)
            self.assertIs(public["buyer_key_verified"], False)
            self.assertEqual(wallet.recover(ident)["address"], original)
            self.assertEqual(json.loads(export.read_bytes()), {"address": original, "private_key": f"{6:064x}"})
            export.rename(self.root / "first-export.json")
            self.assertEqual(wallet.recover(ident)["address"], original)
            self.assertEqual(export.read_bytes(), (self.root / "first-export.json").read_bytes())
        with patch("vanite.ledger.secret", return_value=f"{5:064x}"), patch.object(wallet, "include") as submit, \
                self.assertRaisesRegex(ValueError, "fresh key"):
            wallet.open("prefix", "e", wallet.coin, 16)
        submit.assert_not_called()

    def test_earlier_v3_export_is_preserved_before_recording_a_choice(self):
        ident, paid = self.paid_request()
        export = self.source / ("buyer-" + ident[2:] + ".json")
        with patch.object(self.wallet, "record", return_value=paid):
            address = self.wallet.show(ident)["vanity_address"]
        previous = json.dumps({"address": address, "private_key": f"{6:064x}"}, indent=2).encode()
        export.write_bytes(previous)
        journal = self.wallet.path.read_bytes()
        replacement = {**paid, "state": {"status": "paid", "scalar": f"{38:064x}"}}
        with patch.object(self.wallet, "record", return_value=replacement):
            for destination in (None, self.root / "another.json"):
                with self.assertRaisesRegex(ValueError, "existing export differs"):
                    self.wallet.recover(ident, destination)
        self.assertEqual(self.wallet.path.read_bytes(), journal)
        with patch.object(self.wallet, "record", return_value=paid):
            with patch.object(self.wallet, "save", side_effect=OSError("journal interrupted")), \
                    self.assertRaisesRegex(OSError, "journal interrupted"):
                self.wallet.recover(ident)
            self.assertIn("buyer_secret", self.wallet.jobs[ident])
            self.assertEqual(self.wallet.recover(ident)["address"], address)
        self.assertEqual(export.read_bytes(), previous)
        self.assertNotIn("buyer_secret", json.loads(self.wallet.path.read_bytes())["jobs"][ident])

    def test_pruned_paid_bounty_uses_reincluded_opening_on_current_branch(self):
        with patch.object(self.wallet, "include"), patch.object(self.wallet, "show"):
            self.wallet.open("prefix", "a", self.wallet.coin, 8)
        ident = self.wallet.data["latest"]
        job = self.wallet.jobs[ident]
        job.update(open_height=11, open_block="old", refund=19)
        def archive(method, *params):
            if method == "chain_getBlockHash":
                return f"block-{params[0]}"
            if method == "chain_getBlock":
                return {"block":{"extrinsics":[job["open_wire"]] if params[0]=="block-13" else []}}
            if method == "vanity_bounty":
                return {"refund":21,"state":{"status":"paid"}} if params[1]=="block-20" else None
            self.fail(method)
        self.wallet.rpc = archive
        row = self.wallet.record(ident, {"height":100,"hash":"current"})
        self.assertEqual(row["state"]["status"], "paid")
        self.assertEqual((job["open_height"], job["refund"]), (13,21))

    def legacy_journal(self):
        from coincurve import PrivateKey
        legacy = self.root / "legacy"
        legacy.mkdir()
        account = self.wallet.account("participant")
        public = bytes.fromhex(account["public"])
        key = PrivateKey(bytes.fromhex(account["secret"]))
        buyer = secret()
        buyer_public = bytes.fromhex(desktop_sign("public", buyer)["public"])
        def encode(action, body):
            raw = (protocol.BOUNTY_TRANSACTION_DOMAIN + PUBLIC_V2.chain_id + bytes([action]) + public +
                   (100_000_000).to_bytes(8, "big") + (8).to_bytes(8, "big") + body)
            sig = key.sign(hashlib.sha256(raw).digest(), hasher=None)
            return raw + bytes([len(sig)]) + sig
        opening = encode(1, buyer_public + bytes.fromhex("02000162") + (100_000_000).to_bytes(8,"big") + (72).to_bytes(4,"big"))
        ident = "0x"+hashlib.sha256(opening).hexdigest()
        offset = secret()
        wire = encode(3, bytes.fromhex(ident[2:]+offset))
        pending = {"id":"0x"+hashlib.sha256(wire).hexdigest(),"wire":wire.hex(),"nonce":8,"height":10,"reveal":ident}
        state = {"accounts":{"participant":account},"jobs":{ident:{"buyer_secret":buyer,"open_wire":opening.hex(),"offset":offset}},
                 "latest":ident,"pending":pending}
        path = legacy / ("0x"+PUBLIC_V2.chain_id.hex()+".json")
        path.write_text(json.dumps(state))
        return path, state

    def test_import_preserves_keys_offsets_and_pending_reveal(self):
        path, state = self.legacy_journal()
        ident, pending = state["latest"], state["pending"]
        original = path.read_bytes()
        with self.assertRaisesRegex(ValueError, "import-v2"):
            settings.local_wallet(path.parent)
        self.assertFalse((path.parent / "wallet").exists())
        with self.assertRaisesRegex(ValueError, "receiving address"):
            import_v2(path, self.dest, PUBLIC_V2, "0x" + "0" * 40)
        self.assertFalse(self.dest.exists())
        result = import_v2(path, self.dest, PUBLIC_V2, self.address)
        self.assertEqual(result, {"address": self.address, "bounties": 1, "pending": pending["id"]})
        market = BountyMarket(PUBLIC_V2, PUBLIC_V2.default_rpc, self.dest)
        self.assertEqual(market.local_ids(matches_only=True), [ident])
        self.assertEqual((market.vault / path.name).read_bytes(), original)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(settings.local_wallet(self.dest)[0], self.address[2:])
        self.assertEqual(settings.local_wallet(self.dest / "wallet")[0], self.address[2:])
        self.assertEqual(import_v2(path, self.dest, PUBLIC_V2), result)
        state["pending"]["reveal"] = None
        path.write_text(json.dumps(state))
        with self.assertRaisesRegex(ValueError, "inconsistent"):
            import_v2(path, self.root / "bad", PUBLIC_V2)
        state.pop("pending")
        path.write_text(json.dumps(state))
        with self.assertRaisesRegex(ValueError, "different wallet or journal"):
            import_v2(path, self.dest, PUBLIC_V2)
        self.assertEqual((market.vault / path.name).read_bytes(), original)

    def test_import_refuses_wrong_chain_and_existing_destination(self):
        path, _ = self.legacy_journal()
        other = self.source / ("0x" + "0" * 64 + ".json")
        other.write_bytes(self.wallet.path.read_bytes())
        with self.assertRaisesRegex(ValueError, "Select the standalone"):
            import_v2(other, self.dest, PUBLIC_V2)
        existing, key = settings.local_wallet(self.dest)
        original = key.read_bytes()
        with self.assertRaisesRegex(ValueError, "different wallet"):
            import_v2(path, self.dest, PUBLIC_V2)
        self.assertEqual(settings.local_wallet(self.dest)[0], existing)
        self.assertEqual(key.read_bytes(), original)
        data = json.loads(path.read_bytes())
        data["accounts"]["participant"]["public"] = desktop_sign("public", secret())["public"]
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "inconsistent"):
            import_v2(path, self.root / "bad", PUBLIC_V2)


if __name__ == "__main__":
    unittest.main()
