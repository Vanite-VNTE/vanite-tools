import io
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock

from vanite import protocol, sdk_tx
from vanite.public_rpc import PUBLIC_RPC, PublicWalletNode, STORAGE_PREFIX, wallet_connection, wallet_origin
from vanite.sdk_mining import LOCAL_V3, PUBLIC_V3, V3_NETWORK, _compact
from web.chain import GENESIS, SCHEMA, connect
from web.wallet_rpc import WalletGateway


class WalletRpcTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "index.sqlite3"
        self.head = {"hash": GENESIS, "height": 0}
        db = connect(self.path)
        with db:
            db.executescript(SCHEMA)
            db.execute("INSERT INTO blocks VALUES(?,?,?,?,?,?,?,?)", (0,GENESIS,"",0,None,"","",0))
            meta = dict(node_height=0, genesis=GENESIS, peers=2, syncing=False, checked=time.time())
            db.execute("INSERT INTO network VALUES(1,?)", (json.dumps(meta),))
        db.close()
        self.node = Mock()
        self.app = WalletGateway(self.path, self.node)
        self.key = "01".zfill(64)
        self.sender = bytes.fromhex(sdk_tx.local_sign("public", self.key)["address"][2:])

    def send(self, method, *params):
        body = json.dumps({"jsonrpc":"2.0", "id":7, "method":method, "params":params}).encode()
        env = {"PATH_INFO":"/", "REQUEST_METHOD":"POST", "REMOTE_ADDR":"127.0.0.1", "CONTENT_TYPE":"application/json",
               "CONTENT_LENGTH":str(len(body)), "wsgi.input":io.BytesIO(body)}
        return json.loads(b"".join(self.app(env, lambda *_: None)))

    def sign(self, call, chain=V3_NETWORK.chain_id):
        return sdk_tx.sign(call, self.key, self.sender, chain, self.head, 2**40, sdk_tx.local_sign)

    def test_signed_calls_and_network_binding(self):
        base = protocol.encode(protocol.G)
        bounty = bytes(32)
        work_tag = sdk_tx.work_tag(V3_NETWORK.chain_id, bounty, self.sender, base)
        header = protocol.Header(1,V3_NETWORK.chain_id,1,bytes(32),bytes(32),1,bytes(20),base,work_tag,1)
        transfer = b"\x02\x00" + self.sender + (1).to_bytes(8,"little")
        opening = b"\x02\x01" + base + b"\x01" + _compact(1) + b"f" + (100_000_000).to_bytes(8,"little") + (64).to_bytes(4,"little")
        claim = b"\x02\x02" + bounty + (1).to_bytes(32,"big") + header.serialize() + bytes(8)
        self.node.rpc.return_value = 120
        for call in (transfer, opening, claim):
            wire = self.sign(call)
            self.assertEqual(self.send("vanity_fee", wire, GENESIS)["result"], 120)
            self.assertEqual(self.send("author_submitExtrinsic", wire)["result"], 120)
            self.node.rpc.assert_called_with("author_submitExtrinsic", wire)
        for wire in (self.sign(transfer, bytes(32)), self.sign(b"\x02\x03" + bounty), self.sign(transfer+b"\x00")):
            self.assertEqual(self.send("author_submitExtrinsic", wire)["error"]["code"], -32602)
        self.assertEqual(self.node.rpc.call_count, 6)

    def test_reads_and_method_limits(self):
        self.assertEqual(self.send("vanity_tip")["result"], {**self.head,"genesis":GENESIS})
        self.assertEqual(self.send("chain_getBlockHash", 0)["result"], GENESIS)
        self.node.rpc.return_value = []
        self.assertEqual(self.send("vanity_listBounties", None, None)["result"]["items"], [])
        for method in ("author_pendingExtrinsics", "state_getStorage", "rpc_unlisted"):
            self.assertEqual(self.send(method)["error"]["code"], -32601)
        for params in (("0x00",24,None,GENESIS),(STORAGE_PREFIX,500,None,GENESIS)):
            self.assertEqual(self.send("state_getKeysPaged", *params)["error"]["code"], -32602)
        self.assertEqual(self.node.rpc.call_count, 1)

    def test_wallet_defaults_and_local_override(self):
        self.assertIsInstance(wallet_connection(PUBLIC_V3), PublicWalletNode)
        self.assertEqual(wallet_connection(PUBLIC_V3).url, PUBLIC_RPC)
        self.assertEqual(wallet_connection(LOCAL_V3).url, LOCAL_V3.default_rpc)
        self.assertNotIsInstance(wallet_connection(PUBLIC_V3, PUBLIC_V3.default_rpc), PublicWalletNode)
        with self.assertRaises(ValueError):
            wallet_origin("http://remote.example")

    def test_public_claim_can_retry_connection_and_gateway_backpressure(self):
        node = PublicWalletNode(PUBLIC_RPC, PUBLIC_V3.chain_id, request=Mock())
        node.request.side_effect = TimeoutError("lost reply")
        with self.assertRaisesRegex(ConnectionError, "lost reply"):
            node.rpc("vanity_tip")
        node.request.side_effect = None
        for code in (-32001, -32005, -32602):
            node.request.return_value = {"jsonrpc": "2.0", "id": 1, "error": {"code": code, "message": "RPC error"}}
            with self.subTest(code=code), self.assertRaises(ValueError if code == -32602 else ConnectionError):
                node.rpc("vanity_tip")
