import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from vanite import settings
from vanite.bounty_market import BountyMarket, desktop_sign
from vanite.ledger import Wallet, WalletContext, secret
from vanite.sdk_mining import PUBLIC_V2
from vanite.wallet_import import import_v2


class ParticipantTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "standalone"
        self.source.mkdir()
        self.dest = self.root / "imported"
        self.genesis = "0x" + PUBLIC_V2.chain_id.hex()
        self.queue = []
        self.signer = Mock(wraps=desktop_sign)
        self.wallet = Wallet(self.genesis, participant_key=secret(), context=WalletContext(
            self.source, self.rpc, lambda: {"height": 10, "hash": self.genesis}, self.signer))
        self.address = self.wallet.account("participant")["address"]

    def rpc(self, method, *params):
        return {
            "state_getRuntimeVersion": {"specName": "vanitypow-sdk-dev", "specVersion": 2},
            "vanity_issuance": {"decimals": 8},
            "vanity_account": {"free": 100_000_000_000, "nonce": 8},
            "author_pendingExtrinsics": self.queue,
        }[method]

    def test_open_requires_window_before_signing(self):
        original = self.wallet.path.read_bytes()
        for pool_count, minimum in ((0, 16), (60, 26)):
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

    def test_import_preserves_keys_offsets_and_pending_reveal(self):
        with patch.object(self.wallet, "include"), patch.object(self.wallet, "show"):
            self.wallet.open("suffix", "b", self.wallet.coin, 72)
        ident = self.wallet.data["latest"]
        offset = secret()
        self.wallet.jobs[ident]["offset"] = offset
        wire = self.wallet.wire(3, "finder", bytes.fromhex(ident[2:] + offset))
        pending = {"id": "0x" + hashlib.sha256(bytes.fromhex(wire)).hexdigest(),
                   "wire": wire, "nonce": 8, "height": 10, "reveal": ident}
        self.wallet.data["pending"] = pending
        self.wallet.save()
        original = self.wallet.path.read_bytes()
        with self.assertRaisesRegex(ValueError, "import-v2"):
            settings.local_wallet(self.source)
        self.assertFalse((self.source / "wallet").exists())
        with self.assertRaisesRegex(ValueError, "receiving address"):
            import_v2(self.source, self.dest, PUBLIC_V2, "0x" + "0" * 40)
        self.assertFalse(self.dest.exists())
        result = import_v2(self.source, self.dest, PUBLIC_V2, self.address)
        self.assertEqual(result, {"address": self.address, "bounties": 1, "pending": pending["id"]})
        market = BountyMarket(PUBLIC_V2, PUBLIC_V2.default_rpc, self.dest)
        self.assertEqual(market.local_ids(matches_only=True), [ident])
        self.assertEqual((market.vault / self.wallet.path.name).read_bytes(), original)
        self.assertEqual(self.wallet.path.read_bytes(), original)
        self.assertEqual(settings.local_wallet(self.dest)[0], self.address[2:])
        self.assertEqual(settings.local_wallet(self.dest / "wallet")[0], self.address[2:])
        self.assertEqual(import_v2(self.wallet.path, self.dest, PUBLIC_V2), result)
        self.wallet.data["pending"]["reveal"] = None
        self.wallet.save()
        with self.assertRaisesRegex(ValueError, "inconsistent"):
            import_v2(self.source, self.root / "bad", PUBLIC_V2)
        self.wallet.data.pop("pending")
        self.wallet.save()
        with self.assertRaisesRegex(ValueError, "different wallet or journal"):
            import_v2(self.source, self.dest, PUBLIC_V2)
        self.assertEqual((market.vault / self.wallet.path.name).read_bytes(), original)

    def test_import_refuses_wrong_chain_and_existing_destination(self):
        other = self.source / ("0x" + "0" * 64 + ".json")
        other.write_bytes(self.wallet.path.read_bytes())
        with self.assertRaisesRegex(ValueError, "Select the standalone"):
            import_v2(other, self.dest, PUBLIC_V2)
        existing, key = settings.local_wallet(self.dest)
        original = key.read_bytes()
        with self.assertRaisesRegex(ValueError, "different wallet"):
            import_v2(self.source, self.dest, PUBLIC_V2)
        self.assertEqual(settings.local_wallet(self.dest)[0], existing)
        self.assertEqual(key.read_bytes(), original)
        data = json.loads(self.wallet.path.read_bytes())
        data["accounts"]["participant"]["public"] = desktop_sign("public", secret())["public"]
        self.wallet.path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "inconsistent"):
            import_v2(self.source, self.root / "bad", PUBLIC_V2)


if __name__ == "__main__":
    unittest.main()
