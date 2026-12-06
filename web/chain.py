"""Canonical block index and a narrowly scoped reader for the Vanite public testnet."""
import http.client
import json
import logging
import re
import sqlite3
import threading
import time
from contextlib import closing
from functools import lru_cache
from urllib.parse import urlsplit

from vanite.chain_records import GENESIS_TIME, decode_block, decode_tx  # also used by the explorer's fixtures
from vanite.sdk_mining import V3_NETWORK

GENESIS = "0x" + V3_NETWORK.chain_id.hex()
HASH = re.compile(r"0x[0-9a-f]{64}")
ADDRESS = re.compile(r"0x[0-9a-f]{40}")
READ_METHODS = {"vanity_tip", "chain_getBlockHash", "chain_getBlock", "system_health",
                "vanity_outcomes", "vanity_issuance", "vanity_account", "vanity_bounty"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS blocks(
 height INTEGER PRIMARY KEY, hash TEXT UNIQUE NOT NULL, parent TEXT NOT NULL, stamp INTEGER NOT NULL,
 miner TEXT, root TEXT NOT NULL, extrinsics_root TEXT NOT NULL, tx_count INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS mined ON blocks(miner,height);
CREATE TABLE IF NOT EXISTS txs(
 height INTEGER NOT NULL REFERENCES blocks(height) ON DELETE CASCADE, pos INTEGER NOT NULL,
 hash TEXT NOT NULL, wire_id TEXT, kind TEXT NOT NULL, sender TEXT, recipient TEXT,
 amount TEXT, fee TEXT, nonce TEXT, bounty TEXT, pattern TEXT, lifetime INTEGER,
 PRIMARY KEY(height,pos));
CREATE INDEX IF NOT EXISTS extrinsic_hash ON txs(hash);
CREATE INDEX IF NOT EXISTS wire_hash ON txs(wire_id);
CREATE INDEX IF NOT EXISTS senders ON txs(sender,height,pos);
CREATE INDEX IF NOT EXISTS recipients ON txs(recipient,height,pos);
CREATE INDEX IF NOT EXISTS bounty_activity ON txs(bounty,height,pos);
CREATE INDEX IF NOT EXISTS bounty_actions ON txs(bounty,kind) WHERE bounty IS NOT NULL;
CREATE INDEX IF NOT EXISTS action_types ON txs(kind,height,pos);
CREATE VIEW IF NOT EXISTS bounty_openings AS
SELECT opening.*,
       CASE
         WHEN EXISTS (SELECT 1 FROM txs action WHERE action.bounty=opening.bounty
                      AND action.kind='Claim bounty') THEN 'claimed'
         WHEN EXISTS (SELECT 1 FROM txs action WHERE action.bounty=opening.bounty
                      AND action.kind='Refund bounty') THEN 'refunded'
         WHEN opening.height + opening.lifetime <= (SELECT MAX(height) FROM blocks) THEN 'expired'
         ELSE 'open'
       END AS status
FROM txs opening WHERE opening.kind='Open bounty';
CREATE TABLE IF NOT EXISTS network(id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL);
"""

class UpstreamError(Exception):
    pass


class Node:
    methods = READ_METHODS

    def __init__(self, address):
        url = urlsplit(address)
        if url.scheme != "http" or not url.hostname or url.path not in ("", "/") or url.query or url.username or url.password:
            raise ValueError("VANITE_RPC must be a private HTTP origin")
        self.host, self.port = url.hostname, url.port or 80
        self.slots = threading.BoundedSemaphore(4)
        self.budget_lock = threading.Lock()
        self.credit = 24
        self.replenished = time.monotonic()

    def rpc(self, method, *params):
        if method not in self.methods:
            raise ValueError("Unsupported read method")
        if not self.slots.acquire(timeout=2):
            raise UpstreamError("The node is busy.")
        conn = http.client.HTTPConnection(self.host, self.port, timeout=5)
        try:
            body = json.dumps(dict(jsonrpc="2.0", id=1, method=method, params=params)).encode()
            conn.request("POST", "/", body, {"Content-Type":"application/json", "Host":f"127.0.0.1:{self.port}"})
            res = conn.getresponse()
            data = res.read(2300001)
            if res.status != 200 or len(data) > 2300000:
                raise UpstreamError("The node did not return a usable response.")
            msg = json.loads(data)
            if msg.get("id") != 1 or msg.get("jsonrpc") != "2.0" or "result" not in msg:
                raise UpstreamError("The node could not serve this request.")
            return msg["result"]
        except (OSError, ValueError, http.client.HTTPException) as exc:
            raise UpstreamError("The node is temporarily unavailable.") from exc
        finally:
            conn.close()
            self.slots.release()

    @lru_cache(maxsize=2048)
    def state(self, method, key, head):
        with self.budget_lock:
            now = time.monotonic()
            self.credit = min(24, self.credit + (now - self.replenished) * 1.5)
            self.replenished = now
            if self.credit < 1:
                raise UpstreamError("The explorer is serving many lookups. Try again shortly.")
            self.credit -= 1
        return self.rpc(method, key, head)


def connect(path):
    conn = sqlite3.connect(path, timeout=4)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


class Index:
    def __init__(self, path, node):
        self.path, self.node = path, node
        with closing(connect(path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            first = db.execute("SELECT hash FROM blocks WHERE height=0").fetchone()
            if first and first[0] != GENESIS:
                raise ValueError("Database belongs to another network")

    def align(self, db, tip):
        """Find the common ancestor, including when the upstream head becomes shorter."""
        last = db.execute("SELECT height,hash FROM blocks ORDER BY height DESC LIMIT 1").fetchone()
        if not last:
            return -1
        low, high = 0, min(last["height"], tip["height"])
        if high == last["height"] and self.node.rpc("chain_getBlockHash", high) == last["hash"]:
            return high
        while low < high:
            mid = (low + high + 1) // 2
            local = db.execute("SELECT hash FROM blocks WHERE height=?", (mid,)).fetchone()[0]
            if self.node.rpc("chain_getBlockHash", mid) == local:
                low = mid
            else:
                high = mid - 1
        with db:
            db.execute("DELETE FROM blocks WHERE height>?", (low,))
        return low

    def step(self, db):
        tip = self.node.rpc("vanity_tip")
        if tip["genesis"] != GENESIS:
            raise UpstreamError("The upstream node is on a different network.")
        height = self.align(db, tip)
        end = min(height + 16, tip["height"])
        if end > height:
            head = self.node.rpc("chain_getBlockHash", end)
            current, rows = head, []
            for number in range(end, height, -1):
                found = self.node.rpc("chain_getBlock", current)
                if not found:
                    return False
                outcomes = self.node.rpc("vanity_outcomes", current) if found["block"]["extrinsics"] else []
                row, transactions = decode_block(current, found["block"], outcomes=outcomes)
                if row[0] != number:
                    raise ValueError("Unexpected block height")
                rows.append((row, transactions))
                current = row[2]
            previous = db.execute("SELECT hash FROM blocks WHERE height=?", (height,)).fetchone()
            if (previous and previous[0] != current) or (height < 0 and rows[-1][0][1] != GENESIS):
                return False
            if self.node.rpc("chain_getBlockHash", end) != head:
                return False
            with db:
                for row, transactions in reversed(rows):
                    db.execute("INSERT INTO blocks VALUES(?,?,?,?,?,?,?,?)", row)
                    db.executemany("INSERT INTO txs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", transactions)
        prior = db.execute("SELECT data FROM network").fetchone()
        if not prior or time.time() - json.loads(prior[0])["checked"] >= 5:
            health = self.node.rpc("system_health")
            issuance = self.node.rpc("vanity_issuance", tip["height"], tip["hash"])
            state = dict(node_height=tip["height"], node_hash=tip["hash"], peers=health["peers"],
                         syncing=health["isSyncing"], checked=int(time.time()), issuance=issuance, genesis=GENESIS)
            with db:
                db.execute("INSERT OR REPLACE INTO network VALUES(1,?)", (json.dumps(state),))
        return end >= tip["height"]

    def run(self):
        with closing(connect(self.path)) as db:
            while True:
                try:
                    caught_up = self.step(db)
                    time.sleep(5 if caught_up else 2.2)
                except (UpstreamError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
                    logging.warning("Indexer will retry: %s", exc)
                    time.sleep(4)
