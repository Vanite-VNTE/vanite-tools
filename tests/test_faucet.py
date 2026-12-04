from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import BytesIO
import ipaddress
from pathlib import Path
import tempfile
import time
import unittest
from urllib.parse import urlencode

from vanite import sdk_tx
from web.chain import GENESIS, UpstreamError, connect
from web.faucet import AMOUNT, DAY, ClaimError, Faucet, client_ip
from web.faucet_worker import Payouts
from web.server import Explorer

DEST = "0x" + "ab" * 20
OTHER = "0x" + "cd" * 20


class TestNode:
    def __init__(self):
        self.free = 0
        self.height = self.nonce = 0
        self.submitted = []
        self.blocks = {}
        self.drop_ack = False

    def rpc(self, name, *args):
        if name == "vanity_tip":
            return {"height": self.height, "hash": self.block_hash(self.height), "genesis": GENESIS}
        if name == "chain_getBlockHash":
            return self.block_hash(args[0])
        if name == "system_health":
            return {"peers": 1, "isSyncing": False}
        if name == "state_getRuntimeVersion":
            return {"specName": "vanite-testnet-v3", "specVersion": 3, "transactionVersion": 3}
        if name == "vanity_issuance":
            return {"decimals": 8}
        if name == "vanity_account":
            return {"free": self.free, "nonce": self.nonce}
        if name == "vanity_fee":
            return 123
        if name == "author_submitExtrinsic":
            self.submitted.append(args[0])
            if self.drop_ack:
                raise UpstreamError("Lost acknowledgment.")
            return "0x" + sdk_tx.digest(bytes.fromhex(args[0][2:])).hex()
        n = 0 if args[0] == GENESIS else int(args[0], 16)
        if name == "chain_getBlock":
            return {"block": {"header": {"number": hex(n), "parentHash": self.block_hash(max(0,n-1))},
                              "extrinsics": self.blocks.get(n, [])}}
        if name == "vanity_outcomes":
            return [(0, True, 123)]
        raise AssertionError(name)

    @staticmethod
    def block_hash(n):
        return GENESIS if n == 0 else f"0x{n:064x}"


class FaucetTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Faucet(self.root / "claims.db")
        self.node = TestNode()
        self.worker = Payouts(self.store, self.root / "key.db", self.node)
        self.now = int(time.time())
        self.ip = ipaddress.ip_address("1.2.3.4").packed
        self.worker.tick(self.now)

    def fund(self):
        self.node.free = AMOUNT * 5
        self.worker.tick(self.now)

    def test_durable_quota_and_exact_24_hours(self):
        with self.assertRaises(ClaimError) as empty:
            self.store.reserve(self.ip, DEST, self.now)
        self.assertEqual(empty.exception.code, 503)
        self.fund()
        def claim(_):
            try:
                return self.store.reserve(self.ip, DEST, self.now)
            except ClaimError as error:
                return error.code
        with ThreadPoolExecutor(max_workers=6) as threads:
            requests = list(threads.map(claim, range(10)))
        self.assertEqual(requests.count(429), 9)
        receipt, = [value for value in requests if value != 429]
        self.node.drop_ack = True
        with self.assertRaises(UpstreamError):
            self.worker.tick(self.now)
        self.node.drop_ack = False
        again = Payouts(Faucet(self.store.path), self.root / "key.db", self.node)
        self.assertEqual(again.address, self.worker.address)
        again.tick(self.now + 21)
        first, retry = self.node.submitted
        self.assertEqual(first, retry)
        sender, nonce, tip, tag, body = sdk_tx.decode(first)
        self.assertEqual(("0x" + sender.hex(), nonce, tip, tag), (again.address, 0, 0, 0))
        self.assertEqual((body[:20].hex(), int.from_bytes(body[20:], "little")), (DEST[2:], AMOUNT))
        self.node.blocks[1] = [first]
        self.node.nonce, self.node.height = 1, 3
        paid_at = self.now + 30
        again.tick(paid_at)
        self.assertEqual(self.store.receipt(receipt)["status"], "paid")
        with self.assertRaises(ClaimError) as limited:
            self.store.reserve(self.ip, OTHER, paid_at + DAY - 1)
        self.assertEqual((limited.exception.code, limited.exception.retry, limited.exception.receipt), (429, 1, None))
        again.tick(paid_at + DAY)
        self.assertNotEqual(self.store.reserve(self.ip, OTHER, paid_at + DAY), receipt)
        self.assertNotEqual(self.store.reserve(b"second IP", OTHER, paid_at + DAY), receipt)

    def test_unconfirmed_or_expired_payment(self):
        self.fund()
        receipt = self.store.reserve(self.ip, DEST, self.now)
        self.worker.tick(self.now)
        self.node.blocks[1] = self.node.submitted.copy()
        self.node.nonce = self.node.height = 1
        self.worker.tick(self.now + 1)
        self.assertEqual(self.store.receipt(receipt)["status"], "signed")
        self.node.blocks.clear()
        self.node.height, self.node.nonce = sdk_tx.ERA_PERIOD + 2, 0
        self.worker.tick(self.now + 50)
        self.assertEqual(self.store.receipt(receipt)["status"], "failed")
        self.store.reserve(self.ip, DEST, self.now + 51)
        with self.assertRaisesRegex(RuntimeError, "Restore"):
            Payouts(self.store, self.root / "missing.db", self.node)

    def test_form_requires_connection_token_and_resolved_peer(self):
        self.fund()
        app = Explorer(None, self.store)
        def post(token, forwarded):
            body = urlencode({"address": DEST, "token": token}).encode()
            env = {"PATH_INFO": "/faucet", "REMOTE_ADDR": "1.2.3.4", "HTTP_X_FORWARDED_FOR": forwarded,
                   "REQUEST_METHOD": "POST", "CONTENT_TYPE": "application/x-www-form-urlencoded",
                   "CONTENT_LENGTH": str(len(body)), "wsgi.input": BytesIO(body)}
            response = []
            app(env, lambda status, headers: response.extend([int(status.split()[0]), dict(headers)]))
            return response
        token = self.store.token(self.ip, self.now)
        self.assertEqual(post("invalid", "")[0], 403)
        self.assertEqual(post(token, "")[0], 303)
        self.assertEqual(post(token, "5.6.7.8")[0], 429)
        self.assertEqual(client_ip({"REMOTE_ADDR": "::ffff:1.2.3.4"}, False), self.ip)
        self.assertEqual(client_ip({"REMOTE_ADDR": "1.2.3.4", "HTTP_X_FORWARDED_FOR": "1.2.3.4"}, True), self.ip)
        with self.assertRaises(ClaimError):
            client_ip({"REMOTE_ADDR": "172.20.0.3"}, True)
        with closing(connect(self.store.path)) as db:
            row = db.execute("SELECT ip_tag FROM claims").fetchone()
            self.assertEqual(len(row[0]), 32)
