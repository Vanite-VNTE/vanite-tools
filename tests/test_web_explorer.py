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
from web import network, pages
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


def bounty_opening(pattern, lifetime=6):
    body = (protocol.encode(protocol.G) + b"\x01" + _compact(len(pattern)) + pattern.encode("ascii")
            + (500000000).to_bytes(8, "little") + lifetime.to_bytes(4, "little"))
    raw = signed(bytes([2, 1]) + body)
    sender, nonce, _, _, _ = sdk_tx.decode(raw)
    return raw, sdk_tx.bounty_id(V3_NETWORK.chain_id, sender, body, nonce)


def bounty_action(tag, opening):
    return signed(bytes([2, tag]) + bytes.fromhex(opening[2:]))


class Chain:
    def __init__(self):
        self.hashes, self.blocks, self.failed = [], {}, {}
        self.add(GENESIS)

    def add(self, block_hash, txs=(), *, stamp=None, failed=()):
        n = len(self.hashes)
        stamp = GENESIS_TIME + n * 60 if stamp is None else stamp
        job = stamp.to_bytes(8,"little") + bytes.fromhex("cd"*20) + protocol.encode(protocol.G) + bytes(16)
        logs = ["0x"+(b"\x06pow_"+_compact(len(job))+job).hex()] if n else []
        self.blocks[block_hash] = {"header":{"number":hex(n),"parentHash":self.hashes[-1] if n else "0x"+"00"*32,
             "digest":{"logs":logs},"stateRoot":ident("state"),"extrinsicsRoot":ident("ext")},"extrinsics":list(txs)}
        self.hashes.append(block_hash)
        self.failed[block_hash] = set(failed)

    def rpc(self, method, *args):
        if method == "vanity_tip":
            return {"genesis":GENESIS,"height":len(self.hashes)-1,"hash":self.hashes[-1]}
        if method == "chain_getBlockHash":
            return self.hashes[args[0]] if 0 <= args[0] < len(self.hashes) else None
        if method == "chain_getBlock":
            return {"block":self.blocks[args[0]]}
        if method == "vanity_outcomes":
            return [(i, i not in self.failed[args[0]], 1234) for i, _ in enumerate(self.blocks[args[0]]["extrinsics"])]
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

    def test_network_difficulty_and_hash_units(self):
        for delta, target in ((-600, 500000), (-1, 998855), (0, 1000000), (1, 1001159), (600, 2000000)):
            self.assertEqual(network.block_target(0, 1000 + delta, genesis_time=1000, initial=1000000), target)
        self.assertEqual(network.block_target(0, (1 << 64) - 1), network.MAX_TARGET)
        self.assertEqual(network.block_target((1 << 64) - 1, GENESIS_TIME), 1)
        for value, expected in ((0, "0.00 H"), (999995, "1.00 MH"), (123456789, "123.46 MH"),
                                (30000000000, "30.00 GH"), (1234560000000, "1.23 TH")):
            self.assertEqual(pages.hash_measure(value), expected)
            self.assertEqual(pages.hash_measure(value, rate=True), expected + "/s")
        self.assertEqual(pages.hash_measure(99000000, rate=True, scale_for=2000000000), "0.10 GH/s")

    def test_network_window_uses_work_over_actual_elapsed_time(self):
        for n in range(3, 75):
            self.node.add(ident(str(n)), stamp=GENESIS_TIME + n * 60 + n % 7)
        while not self.index.step(self.db):
            pass
        values = json.loads(self.fetch("/api/network?blocks=60")["body"])
        observed = self.db.execute("SELECT height,stamp FROM blocks WHERE height>=14 ORDER BY height").fetchall()
        work = sum(network.difficulty(b["height"], b["stamp"]) for b in observed[:-1])
        elapsed = observed[-1]["stamp"] - observed[0]["stamp"]
        self.assertEqual((values["block_count"], values["work"], values["elapsed_seconds"]), (60, str(work), elapsed))
        self.assertEqual(values["hashrate"], work / elapsed)
        self.assertEqual(values["mean_difficulty"], work / 60)
        self.assertNotAlmostEqual(values["hashrate"], sum(s["hashrate"] for s in values["samples"]) / 60, places=10)
        self.assertEqual(values["hash"], self.node.hashes[-1])
        partial = json.loads(self.fetch("/api/network?blocks=1440")["body"])
        self.assertEqual(partial["block_count"], 74)
        self.assertLessEqual(len(partial["samples"]), 60)
        self.assertEqual(sum(int(s["work"]) for s in partial["samples"]), int(partial["work"]))
        html = self.fetch("/network?blocks=60")["body"]
        self.assertIn(b'href="/network" aria-current="page"', html)
        self.assertIn(b'Network hashrate', html)
        self.assertIn(b'Average mining difficulty', html)
        self.assertIn(b'View chart data', html)
        for query in ("blocks=61", "blocks=60&blocks=360"):
            self.assertEqual(self.fetch("/api/network?" + query)["status"], 400)
        self.node.hashes.pop()
        self.node.add(ident("other-tip"), stamp=GENESIS_TIME + 75 * 60)
        self.index.step(self.db)
        replacement = json.loads(self.fetch("/api/network?blocks=60")["body"])
        self.assertEqual(replacement["hash"], ident("other-tip"))
        self.assertNotEqual(replacement["hashrate"], values["hashrate"])

    def test_network_at_genesis(self):
        self.node.hashes = [GENESIS]
        self.index.step(self.db)
        values = json.loads(self.fetch("/api/network")["body"])
        self.assertEqual((values["block_count"], values["work"], values["samples"]), (0, "0", []))
        self.assertIsNone(values["hashrate"])
        self.assertIsNone(values["mean_difficulty"])
        self.assertEqual(int(values["next_difficulty"]), (1 << 160) // (network.INITIAL_TARGET + 1))
        self.assertIn(b"first mined block", self.fetch("/network")["body"])

    def test_reorg_and_shorter_chain_remove_disconnected_transactions(self):
        self.node.hashes = [GENESIS]
        self.node.add(ident("replacement"))
        self.index.step(self.db)
        self.assertEqual(self.fetch("/api/tx/"+self.native)["status"],404)
        self.assertEqual(self.fetch("/api/block/"+ident("two"))["status"],404)
        self.assertEqual(json.loads(self.fetch("/api/block/1")["body"])["hash"],ident("replacement"))
        self.assertEqual(self.fetch("/api/block/0")["status"],200)

    def test_bounty_opening_id_is_both_a_transaction_and_a_bounty(self):
        encoded, opening = bounty_opening("abc", 1000)
        self.node.add(ident("opening"), [encoded])
        self.index.step(self.db)
        choices = json.loads(self.fetch("/api/search?q="+opening)["body"])
        self.assertEqual({m["type"] for m in choices["matches"]},{"Transaction","Bounty"})
        job, = json.loads(self.fetch("/api/bounties")["body"])["items"]
        self.assertEqual((job["pattern"],job["bounty"],job["lifetime"]),("abc",opening,1000))
        for tag, name in [(2,"Claim bounty"),(3,"Refund bounty")]:
            row = decode_tx(4,0,signed(bytes([2,tag])+bytes.fromhex(opening[2:])))
            self.assertEqual((row[4],row[10]),(name,opening))

    def test_bounty_status_at_deadline_and_after_reorg(self):
        entries = [bounty_opening(pattern, lifetime) for pattern, lifetime in
                   [("abc", 6), ("def", 6), ("fab", 6), ("bcd", 20), ("bad", 20)]]
        expires, claimed, refunded, active, failed = [opening for _, opening in entries]
        self.node.add(ident("openings"), [raw for raw, _ in entries], failed=[4])
        self.node.add(ident("claims"), [bounty_action(2, claimed), bounty_action(2, expires)], failed=[1])
        for height in range(5, 9):
            self.node.add(ident(str(height)))
        self.index.step(self.db)

        def statuses():
            return {t["bounty"]: t["status"] for t in json.loads(self.fetch("/api/bounties")["body"])["items"]}

        before = {expires: "open", claimed: "claimed", refunded: "open", active: "open"}
        self.assertEqual(statuses(), before)
        self.node.add(ident("deadline"), [bounty_action(3, refunded), bounty_action(3, claimed)])
        self.index.step(self.db)
        self.assertEqual(statuses(), {expires: "expired", claimed: "claimed", refunded: "refunded", active: "open"})
        html = self.fetch("/bounties")["body"]
        self.assertIn(b'<th scope="col">Status</th>', html)
        self.assertIn(b'href="/bounties" aria-current="page">Open</a>', html)
        self.assertIn(active.encode(), html)
        for opening in (expires, claimed, refunded, failed):
            self.assertNotIn(opening.encode(), html)
        for status, opening in (("claimed", claimed), ("expired", expires), ("refunded", refunded)):
            item, = json.loads(self.fetch("/api/bounties?status=" + status)["body"])["items"]
            self.assertEqual((item["bounty"], item["status"]), (opening, status))
        self.assertIn(b"No refunded bounties", self.fetch("/bounties?status=refunded&before=0,0")["body"])

        def archived_state(method, key, head):
            self.assertEqual((method, key), ("vanity_bounty", claimed))
            if head != self.node.hashes[8]:
                return None
            return dict(kind="prefix", pattern="def", amount=500000000, opening=3, refund=9,
                        funder="0x" + "aa"*20, state={"status": "paid"})

        self.node.state = archived_state
        detail = json.loads(self.fetch("/api/bounty/" + claimed)["body"])
        self.assertEqual((detail["status"], detail["listing_status"]), ("paid", "claimed"))
        self.assertIn(b'>Claimed</span>', self.fetch("/bounty/" + claimed)["body"])
        self.node.hashes.pop()
        self.index.step(self.db)
        self.assertEqual(statuses(), before)

    def test_bounty_filter_paginates_matching_rows(self):
        entries = [bounty_opening(f"{i:02x}") for i in range(43)]
        self.node.add(ident("openings"), [raw for raw, _ in entries])
        claimed = [opening for _, opening in entries[::2]]
        self.node.add(ident("claims"), [bounty_action(2, opening) for opening in claimed])
        self.index.step(self.db)
        for status, expected in (("open", [opening for _, opening in entries[1::2]]), ("claimed", claimed)):
            path = "/api/bounties?status=" + status
            first = json.loads(self.fetch(path)["body"])
            self.assertEqual(len(first["items"]), 20)
            older = json.loads(self.fetch(path + "&before=" + first["next"])["body"])
            self.assertEqual([row["bounty"] for row in first["items"] + older["items"]], expected[::-1])
            self.assertIsNone(older["next"])
        html = self.fetch("/bounties?status=claimed")["body"]
        self.assertIn(b'href="/bounties?status=claimed&amp;before=', html)
        self.assertIn(b'href="/bounties?status=claimed" class="">Newest</a>', html)
        for query in ("status=invalid", "status=open&status=expired"):
            self.assertEqual(self.fetch("/bounties?" + query)["status"], 400)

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
