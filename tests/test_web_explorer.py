import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlsplit

from vanite import protocol
from vanite.sdk_mining import PUBLIC_V2, _compact
from web.chain import GENESIS, GENESIS_TIME, Index, connect, decode_tx
from web.server import Explorer


def ident(label):
    return "0x" + hashlib.sha256(label.encode()).hexdigest()


def transfer():
    key = protocol.encode(protocol.G)
    wire = (protocol.TRANSFER_DOMAIN + PUBLIC_V2.chain_id + key + bytes.fromhex("ef"*20) +
            (99_123_456).to_bytes(8,"big") + (100_000_000).to_bytes(8,"big") + bytes(8))
    body = bytes.fromhex("45000200") + _compact(len(wire)) + wire
    return "0x" + (_compact(len(body)) + body).hex(), "0x"+hashlib.sha256(wire).hexdigest()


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
        self.db = connect(self.index.path)
        self.addCleanup(self.db.close)
        self.raw, self.native = transfer()
        self.node.add(ident("one"), [self.raw])
        self.node.add(ident("two"))
        self.index.step(self.db)

    def fetch(self, url, method="GET"):
        parts = urlsplit(url)
        reply = {}
        def begin(status, headers):
            reply.update(status=int(status.split()[0]), headers=dict(headers))
        reply["body"] = b"".join(Explorer(self.index)({"PATH_INFO":parts.path,"QUERY_STRING":parts.query,"REQUEST_METHOD":method},begin))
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
        signed = (protocol.BOUNTY_TRANSACTION_DOMAIN + PUBLIC_V2.chain_id + b"\x01" + key +
                  (100000000).to_bytes(8,"big") + bytes(8) + key + b"\x01\x00\x03abc" +
                  (500000000).to_bytes(8,"big") + (1000).to_bytes(4,"big"))
        body = bytes.fromhex("45000200") + _compact(len(signed)) + signed
        encoded = "0x" + (_compact(len(body)) + body).hex()
        self.node.add(ident("opening"), [encoded])
        self.index.step(self.db)
        opening = "0x"+hashlib.sha256(signed).hexdigest()
        choices = json.loads(self.fetch("/api/search?q="+opening)["body"])
        self.assertEqual({m["type"] for m in choices["matches"]},{"Transaction","Bounty"})
        job, = json.loads(self.fetch("/api/bounties")["body"])["items"]
        self.assertEqual((job["pattern"],job["bounty"],job["lifetime"]),("abc",opening,1000))
        for tag, name in [(2,"Reserve bounty"),(3,"Reveal bounty")]:
            wire = protocol.BOUNTY_TRANSACTION_DOMAIN+PUBLIC_V2.chain_id+bytes([tag])+key+bytes(16)+bytes.fromhex(opening[2:])
            call = bytes.fromhex("45000200")+_compact(len(wire))+wire
            row = decode_tx(4,0,"0x"+(_compact(len(call))+call).hex())
            self.assertEqual((row[4],row[10]),(name,opening))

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
