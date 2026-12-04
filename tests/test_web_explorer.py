import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlsplit

from vanite import protocol, sdk_tx
from vanite.bounty_market import desktop_sign
from vanite.sdk_mining import V3_NETWORK, _compact
from web.chain import GENESIS, GENESIS_TIME, Index, connect, decode_tx
from web.server import Explorer


def ident(label):
    return "0x" + hashlib.sha256(label.encode()).hexdigest()


def signed(call):
    key = "01".zfill(64)
    sender = bytes.fromhex(desktop_sign("public", key)["address"][2:])
    return sdk_tx.sign(call, key, sender, V3_NETWORK.chain_id, {"height": 0, "hash": GENESIS}, 0, desktop_sign)


def transfer():
    raw = signed(bytes([2,0]) + bytes.fromhex("ef"*20) + (99_123_456).to_bytes(8,"little"))
    return raw, "0x" + sdk_tx.digest(bytes.fromhex(raw[2:])).hex()


class Chain:
    def __init__(self):
        self.hashes, self.blocks = [], {}
        self.add(GENESIS)

    def add(self, block_hash, txs=()):
        n = len(self.hashes)
        job = (GENESIS_TIME+n*60).to_bytes(8,"little") + bytes.fromhex("cd"*20) + protocol.encode(protocol.G) + bytes(16)
        logs = ["0x"+(b"\x06pow_"+_compact(len(job))+job).hex()] if n else []
        self.blocks[block_hash] = {"header":{"number":hex(n),"parentHash":self.hashes[-1] if n else "0x"+"00"*32,
             "digest":{"logs":logs},"stateRoot":ident("state"),"extrinsicsRoot":ident("ext")},"extrinsics":list(txs)}
        self.hashes.append(block_hash)

    def rpc(self, method, *args):
        if method == "vanity_tip":
            return {"genesis":GENESIS,"height":len(self.hashes)-1,"hash":self.hashes[-1]}
        if method == "chain_getBlockHash":
            return self.hashes[args[0]] if 0 <= args[0] < len(self.hashes) else None
        if method == "chain_getBlock":
            return {"block":self.blocks[args[0]]}
        if method == "vanity_outcomes":
            return [(i, True, 1234) for i, _ in enumerate(self.blocks[args[0]]["extrinsics"])]
        if method == "system_health":
            return {"peers":1,"isSyncing":False}
        if method == "vanity_issuance":
            return {"total_issuance":"10000000000"}
        raise AssertionError(method)

    def state(self, method, key, head):
        assert head in self.hashes
        if method == "vanity_account":
            return {"free":9_007_199_254_740_993,"held":0,"nonce":1}
        return None


class WebExplorerTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.node = Chain()
        self.index = Index(Path(temp.name)/"chain.sqlite3", self.node)
        self.explorer = Explorer(self.index)
        self.db = connect(self.index.path)
        self.addCleanup(self.db.close)
        self.raw, self.native = transfer()
        self.node.add(ident("one"), [self.raw])
        self.node.add(ident("two"))
        self.index.step(self.db)

    def fetch(self, url, method="GET", peer="127.0.0.1", forwarded=""):
        parts = urlsplit(url)
        reply = {}
        def begin(status, headers):
            reply.update(status=int(status.split()[0]), headers=dict(headers))
        reply["body"] = b"".join(self.explorer({"REMOTE_ADDR":peer,"HTTP_X_FORWARDED_FOR":forwarded,"PATH_INFO":parts.path,"QUERY_STRING":parts.query,"REQUEST_METHOD":method},begin))
        return reply

    def test_transaction_aliases_and_precision(self):
        tx = json.loads(self.fetch("/api/tx/"+self.native)["body"])
        self.assertEqual((tx["kind"],tx["amount"],tx["recipient"]),("Transfer","99123456","0x"+"ef"*20))
        self.assertEqual(json.loads(self.fetch("/api/tx/"+tx["hash"])["body"]), tx)
        self.assertEqual(self.fetch("/search?q="+self.native)["headers"]["Location"],"/tx/"+self.native)
        self.assertEqual(json.loads(self.fetch("/api/address/"+tx["recipient"])["body"])["free"],"9007199254740993")

    def test_reorg_and_shorter_chain_remove_disconnected_transactions(self):
        self.node.hashes = [GENESIS]
        self.node.add(ident("replacement"))
        self.index.step(self.db)
        self.assertEqual(self.fetch("/api/tx/"+self.native)["status"],404)
        self.assertEqual(self.fetch("/api/block/"+ident("two"))["status"],404)
        self.assertEqual(json.loads(self.fetch("/api/block/1")["body"])["hash"],ident("replacement"))
        self.assertEqual(self.fetch("/api/block/0")["status"],200)

    def test_bounty_opening_id_is_both_a_transaction_and_a_bounty(self):
        key = protocol.encode(protocol.G)
        body = key + bytes([1]) + _compact(3) + b"abc" + (500000000).to_bytes(8,"little") + (1000).to_bytes(4,"little")
        encoded = signed(bytes([2,1]) + body)
        self.node.add(ident("opening"), [encoded])
        self.index.step(self.db)
        sender, nonce, _, _, _ = sdk_tx.decode(encoded)
        opening = sdk_tx.bounty_id(V3_NETWORK.chain_id, sender, body, nonce)
        choices = json.loads(self.fetch("/api/search?q="+opening)["body"])
        self.assertEqual({m["type"] for m in choices["matches"]},{"Transaction","Bounty"})
        job, = json.loads(self.fetch("/api/bounties")["body"])["items"]
        self.assertEqual((job["pattern"],job["bounty"],job["lifetime"]),("abc",opening,1000))
        for tag, name in [(2,"Claim bounty"),(3,"Refund bounty")]:
            row = decode_tx(4,0,signed(bytes([2,tag])+bytes.fromhex(opening[2:])))
            self.assertEqual((row[4],row[10]),(name,opening))

    def test_state_lookup_allowance_is_per_client(self):
        for i in range(6):
            self.assertEqual(self.fetch(f"/api/address/0x{i:040x}", peer="192.0.2.1")["status"], 200)
        for path in ["/address/0x"+"ef"*20, "/api//address/0x"+"ef"*20, "/api//bounty/0x"+"ab"*32]:
            self.assertEqual(self.fetch(path, peer="192.0.2.1", forwarded="192.0.2.3")["status"], 429)
        self.assertEqual(self.fetch("/api/address/0x"+"ab"*20, peer="192.0.2.2")["status"], 200)
        self.assertEqual(self.fetch("/api/block/0", peer="192.0.2.1")["status"], 200)

    def test_pagination_search_and_read_only_surface(self):
        for i in range(3,27):
            self.node.add(ident(str(i)))
        while not self.index.step(self.db):
            pass
        page = json.loads(self.fetch("/api/blocks")["body"])
        older = json.loads(self.fetch("/api/blocks?before="+page["next"])["body"])
        numbers = [b["height"] for b in page["items"]+older["items"]]
        self.assertEqual(numbers,list(range(26,-1,-1)))
        self.assertEqual(self.fetch("/api/blocks?before=bad")["status"],400)
        self.assertEqual(self.fetch("/search?q=123")["headers"]["Location"],"/block/123")
        self.assertEqual(self.fetch("/api/rpc")["status"],404)
        self.assertEqual(self.fetch("/","POST")["status"],405)
        home = self.fetch("/")
        self.assertIn(b"Block intervals",home["body"])
        self.assertIn(b"Latest transactions",home["body"])
        self.assertEqual(self.fetch("/","HEAD")["body"],b"")

if __name__ == "__main__":
    unittest.main()
