import json
from pathlib import Path
import tempfile
import tkinter as tk
import unittest
from unittest.mock import Mock, patch
from tk_window import close_window

from vanite.bounty_market_gui import MarketplacePane
from vanite.desktop_node import NodeState, probe, supervise
from vanite.miner_gui import MinerWindow
from vanite.pool_search import PoolSearch
from vanite.sdk_mining import LOCAL_V3, PUBLIC_V3
from vanite.wallet_gui import WalletPane


class SyncTests(unittest.TestCase):
    def test_startup_closes_its_native_child_if_desktop_exits_immediately(self):
        output = Mock()
        output.write.side_effect = BrokenPipeError()
        with tempfile.TemporaryDirectory() as directory, patch("vanite.desktop_node._stdio", side_effect=[Mock(), output]), \
                patch("vanite.desktop_node.subprocess.Popen") as launch, patch("vanite.desktop_node._stop_child") as close:
            self.assertEqual(supervise("local-v3", directory), 0)
            close.assert_called_once_with(launch.return_value)

    def test_public_node_needs_its_own_genesis_peers_and_peer_tip(self):
        def view(network, height, target, peers, syncing=False, genesis=None):
            node = Mock(url="http://127.0.0.1:9000")
            node.tip.return_value = {"height": height}
            replies = {"chain_getBlockHash": "0x" + (genesis or network.chain_id).hex(),
                       "system_health": {"peers": peers, "isSyncing": syncing},
                       "system_syncState": {"highestBlock": target}}
            node.rpc.side_effect = lambda method, *args: replies[method]
            return probe(node, network)

        self.assertEqual(view(PUBLIC_V3, 100, 100, 0).phase, "Finding peers")
        for params in ((1, 100, 2), (100, 100, 2, True), (0, 0, 1)):
            self.assertEqual(view(PUBLIC_V3, *params).phase, "Syncing")
        self.assertTrue(view(PUBLIC_V3, 100, 100, 2).ready)
        self.assertTrue(view(LOCAL_V3, 0, 0, 0).ready)
        with self.assertRaisesRegex(ValueError, "genesis"):
            view(PUBLIC_V3, 100, 100, 2, genesis=LOCAL_V3.chain_id)
        with self.assertRaisesRegex(ValueError, "sync information"):
            view(PUBLIC_V3, 100, None, 2)

    def test_bounty_recheck_stays_on_one_node_even_if_the_route_changes(self):
        nodes = [Mock(), Mock()]
        selected = Mock(ident="test-bounty")
        selected.still_open.return_value = True
        search = PoolSearch.__new__(PoolSearch)
        search.bounty_node = Mock(side_effect=nodes)
        for i, node in enumerate(nodes):
            node.tip.return_value = {"height": i, "hash": str(i)}
            self.assertTrue(search.still_open(selected))
            node.rpc.assert_called_once_with("vanity_bounty", "test-bounty", str(i))


class DesktopRouteTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError:
            self.skipTest("Tk requires a display")
        self.root.withdraw()
        self.addCleanup(close_window, self.root)
        for owner in (WalletPane, MarketplacePane):
            stub = patch.object(owner, "refresh")
            stub.start()
            self.addCleanup(stub.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.app = MinerWindow(self.root, PUBLIC_V3, Path(tmp.name) / "wallet", start_tab="node",
                               node_directory=Path(tmp.name) / "chain")
        self.url = "http://127.0.0.1:58432"
        self.managed = Mock(directory=Path(tmp.name) / "chain", running=True)
        self.app.full_node = self.managed
        self.state("Syncing")

    def state(self, phase):
        self.managed.snapshot.return_value = NodeState(phase, "", 90, 100, 2, self.url), ()
        self.app._node_tick()

    def test_wallet_and_bounties_switch_after_in_flight_transaction_then_revert(self):
        app = self.app
        saved = app.wallet_rpc.get()
        app.wallet_pane.last_transfer = "test-transfer"
        app.wallet_pane.busy = "transaction"
        self.state("Synced")
        self.assertEqual(app.node.get(), self.url)
        self.assertEqual(app.wallet_rpc.get(), saved)
        app.wallet_pane.busy = None
        self.state("Synced")
        self.assertEqual(app.marketplace.market().wallet_node.url, self.url)
        self.assertEqual(app.wallet_pane._market().wallet_node.url, self.url)
        self.assertEqual(app.wallet_pane.last_transfer, "test-transfer")
        self.managed.running = False
        self.state("Stopped unexpectedly")
        self.assertEqual(app.wallet_rpc.get(), saved)
        self.assertEqual(app.node.get(), app.saved_solo)

    def test_solo_waits_for_sync_and_persists_the_configured_fallback(self):
        app = self.app
        with patch.object(app, "_work") as work:
            app.toggle_mining()
            self.assertTrue(app.waiting_solo)
            work.assert_not_called()
            app.toggle_mining()
            self.assertFalse(app.waiting_solo)
            app.toggle_mining()
            self.state("Synced")
            app.thread.join(4)
            self.assertFalse(app.thread.is_alive())
            self.state("Synced")
            work.assert_called_once()
            options, = work.call_args.args
            self.assertEqual((options.node, options.wallet_rpc), (self.url, self.url))
        saved = json.loads(app.settings.read_bytes())
        self.assertEqual((saved["node"], saved["wallet_rpc"]), (app.saved_solo, app.saved_wallet))

    def test_switching_a_running_solo_job_drains_the_current_batch(self):
        app = self.app
        app.solo_origin = app.saved_solo
        app.thread = Mock()
        self.state("Synced")
        self.assertTrue(app.stop.is_set())
        self.assertTrue(app.waiting_solo)
        app.thread = None
        with patch.object(app, "_work") as work:
            app._node_tick()
            app.thread.join(4)
            self.assertEqual(work.call_args.args[0].node, self.url)

    def test_pool_and_custom_tls_keep_their_session_through_promotion_and_loss(self):
        app = self.app
        for mode in ("tcp", "tls", "search"):
            with self.subTest(mode=mode):
                app.mode.set(mode)
                app._mode_changed()
                endpoint = app.pool.get()
                app.thread = Mock()
                self.state("Synced")
                self.assertEqual(app.active_wallet_url, self.url)
                self.state("Finding peers")
                self.assertEqual(app.active_wallet_url, app.saved_wallet)
                self.assertEqual(app.pool.get(), endpoint)
                self.assertFalse(app.waiting_solo or app.stop.is_set())
