from dataclasses import asdict
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import ANY, Mock, patch
from tk_window import close_window

from vanite import cli, protocol, sdk_tx
from vanite.bounty_market import Bounty, BountyMarket, ClaimDeferred, SearchTarget
from vanite.ledger import Wallet
from vanite.mining_session import Options
from vanite.sdk_mining import ChainNotReady, LOCAL_V3


class AutoClaimTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.market = BountyMarket(LOCAL_V3, "", Path(directory.name))
        self.market.wallet_node = Mock()
        self.job = Bounty("0x" + "24" * 32, protocol.encode(protocol.G).hex(), "prefix", "a",
                          300_000_000, 10, 42, "open")
        self.address = protocol.address(protocol.G).hex()
        self.wallet = Mock()
        self.wallet.record.return_value = {**asdict(self.job), "state": {"status": "open"}}
        self.paid = {"id": self.job.ident, "state": {"status": "paid", "finder": "0x" + self.address}}
        self.wallet.show.return_value = self.paid

    def save(self, enabled):
        return self.market.save_match(self.job, 12, "a" * 40, bytes(205), 4, auto_claim=enabled)

    def attempt(self, pending=None):
        return self.market._auto_claim(self.wallet, self.job.ident, self.address, pending, None)

    def wire(self, tag=2):
        return sdk_tx.sign(bytes([2, tag]) + bytes.fromhex(self.job.ident[2:]), "01".zfill(64),
                           bytes.fromhex(self.address), LOCAL_V3.chain_id, {"height": 10, "hash": "0x" + "01"*32},
                           0, sdk_tx.local_sign)

    def test_existing_manual_match_stays_manual(self):
        self.assertFalse(Options().checked().auto_claim)
        with self.assertRaises(ValueError):
            Options(auto_claim="false").checked()
        self.assertFalse(self.save(False))
        self.assertFalse(self.save(True))
        self.assertEqual(list(self.market.queued_claims()), [])
        self.assertIsNone(self.attempt())
        self.wallet.claim.assert_not_called()

    def test_changed_terms_and_competing_finder_preserve_proof(self):
        self.assertTrue(self.save(True))
        self.wallet.record.return_value["amount"] += 1
        with self.assertRaisesRegex(ValueError, "different bounty terms"):
            self.attempt()
        self.assertEqual(list(self.market.queued_claims()), [])
        saved = json.loads(self.market.match_file(self.job.ident).read_bytes())
        self.assertEqual(int(saved["offset"], 16), 12)
        self.assertNotIn("auto_claim_started", saved)
        self.wallet.claim.assert_not_called()
        self.wallet.record.return_value["state"] = {"status": "paid"}
        self.wallet.show.return_value = {"state": {"status": "paid", "finder": "0x" + "62" * 20}}
        with self.assertRaisesRegex(ValueError, "has not paid this finder"):
            self.market._claim(self.wallet, self.job.ident, self.address, None, self.job)
        self.wallet.claim.assert_not_called()

    def test_restart_resumes_exact_signature_and_consumes_queue_only_once(self):
        self.save(True)
        def interrupted(ident, proof, *, before_submit, verify_terms):
            before_submit()
            raise ConnectionResetError("lost submission reply")
        self.wallet.claim.side_effect = interrupted
        with self.assertRaises(ConnectionResetError):
            self.attempt()
        self.market = BountyMarket(LOCAL_V3, "", self.market.directory)
        self.market.wallet_node = Mock()
        self.assertEqual(list(self.market.queued_claims()), [self.job.ident])
        wire = self.wire()
        self.assertEqual(self.attempt({"wire": wire, "claim": self.job.ident}), self.paid)
        self.wallet.include_remote.assert_called_once_with(wire, self.job.ident, verify_terms=ANY)
        self.assertIsNone(self.attempt())
        self.wallet.claim.assert_called_once()
        self.assertEqual(list(self.market.queued_claims()), [])

    def test_tip_advance_retries_without_consuming_match(self):
        self.save(True)
        self.wallet.rpc.return_value = {"isSyncing": False}
        self.wallet.inclusion_margin.return_value = 3
        self.wallet.head.return_value = {"height": 21, "hash": "new"}
        def validate(*args, **kwargs):
            return Wallet.check_claim(self.wallet, self.job.ident, {"height": 20, "hash": "previous"})
        self.wallet.claim.side_effect = validate
        with self.assertRaises(ClaimDeferred) as retry:
            self.attempt()
        self.assertEqual(retry.exception.retry_seconds, 1)
        self.assertNotIn("auto_claim_started", json.loads(self.market.match_file(self.job.ident).read_bytes()))
        self.assertEqual(list(self.market.queued_claims()), [self.job.ident])
        self.wallet.claim.side_effect = None
        self.wallet.claim.return_value = self.paid
        self.assertEqual(self.attempt(), self.paid)
        self.assertEqual(list(self.market.queued_claims()), [])

    def test_rebroadcast_waits_for_sync_and_rechecks_approved_terms(self):
        self.save(True)
        wire = self.wire()
        pending = {"wire": wire, "claim": self.job.ident}
        self.wallet.include_remote.side_effect = ChainNotReady("Waiting for confirmations")
        with self.assertRaises(ClaimDeferred):
            self.attempt(pending)
        self.assertEqual(list(self.market.queued_claims()), [self.job.ident])
        def changed_terms(wire, ident, *, verify_terms):
            verify_terms({**self.wallet.record.return_value, "refund": 43})
        self.wallet.include_remote.side_effect = changed_terms
        with self.assertRaisesRegex(ValueError, "different bounty terms"):
            self.attempt(pending)
        self.wallet.claim.assert_not_called()
        self.assertEqual(list(self.market.queued_claims()), [])

    def test_pending_wire_must_belong_to_the_selected_claim(self):
        self.save(True)
        with self.assertRaisesRegex(ValueError, "does not match this finder and bounty"):
            self.attempt({"wire": self.wire(tag=0), "claim": self.job.ident})
        self.wallet.include_remote.assert_not_called()

    def test_interrupted_attempt_with_no_pending_signature_needs_review(self):
        self.save(True)
        path = self.market.match_file(self.job.ident)
        match = json.loads(path.read_bytes())
        path.write_text(json.dumps(dict(match, auto_claim_started=True)))
        with self.assertRaisesRegex(ValueError, "before signing again"):
            self.attempt()
        self.wallet.claim.assert_not_called()

    def test_cli_keeps_mining_during_claim_and_ignores_duplicate_notifications(self):
        entered, mined, finished = (threading.Event() for _ in range(3))
        def transact(action, *, ident, cancel):
            self.assertEqual((action, ident), ("auto_claim", self.job.ident))
            entered.set()
            self.assertTrue(mined.wait(3))
            return self.paid
        market = Mock()
        market.transact.side_effect = transact
        def mine(report):
            match = {"event": "bounty_match", "id": self.job.ident, "auto_claim": True}
            report({**match, "auto_claim": False})
            report(match)
            self.assertTrue(entered.wait(3))
            report(match)
            mined.set()
            self.assertTrue(finished.wait(3))
        def report(event):
            if event["event"] == "auto_claim_paid":
                finished.set()
        cli._mine_with_auto_claim(mine, report, market, self.job.ident, False, threading.Event())
        market.transact.assert_called_once()

    def test_desktop_queues_while_wallet_busy_and_respects_the_toggle(self):
        import tkinter as tk
        from vanite.bounty_market_gui import MarketplacePane
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable ({exc})")
        self.addCleanup(close_window, root)
        root.withdraw()
        target = SearchTarget()
        directory = self.market.directory
        app = SimpleNamespace(directory=directory, account_directory=directory, search_target=target, wallet_pane=SimpleNamespace(busy="transaction"),
                              auto_claim_directories=lambda: [directory] if target.auto_claim.is_set() else [])
        app.set_auto_claim = lambda enabled: target.auto_claim.set() if enabled else target.auto_claim.clear()
        market = Mock()
        market.queued_claims.return_value = [self.job.ident]
        market.transact.return_value = self.paid
        queued = {"event": "bounty_match", "id": self.job.ident, "auto_claim": True}
        with patch.object(MarketplacePane, "market", return_value=market):
            pane = MarketplacePane(root, app)
            with patch.object(pane, "refresh"):
                pane.mining_event(queued)
                self.assertFalse(pane.claim_queue)
                pane.auto_claim.set(True)
                pane.toggle_auto_claim()
                pane.mining_event(queued)
                pane.mining_event(queued)
                market.transact.assert_not_called()
                self.assertEqual(list(pane.claim_queue), [(directory, self.job.ident)])
                app.wallet_pane.busy = None
                pane.start_queued_claim()
                kind, value, error, success, _ = pane.replies.get(timeout=3)
                self.assertIsNone(error)
                pane.busy.remove(kind)
                success(value)
                self.assertFalse(pane.claim_queue)
                self.assertIn("confirmed", pane.wallet_status.get())
                pane.auto_claim.set(False)
                pane.toggle_auto_claim()
                pane.mining_event(queued)
                market.transact.assert_called_once()
            pane.shutdown()
