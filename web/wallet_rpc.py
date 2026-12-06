"""Bounded JSON-RPC gateway for locally signed Vanite wallets."""
from collections import OrderedDict
from contextlib import closing
from functools import lru_cache
from hashlib import blake2b
from http import HTTPStatus
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import threading
import time

from coincurve import PublicKey
from vanite import protocol, sdk_tx, transport
from vanite.public_rpc import PAGE, STORAGE_PREFIX
from vanite.sdk_mining import _read_compact
from . import data
from .chain import ADDRESS, GENESIS, HASH, Node, UpstreamError


class WalletUpstream(Node):
    methods = {"vanity_account", "vanity_bounty", "state_getKeysPaged", "state_getRuntimeVersion",
               "vanity_issuance", "vanity_fee", "author_pendingExtrinsics", "author_submitExtrinsic"}


class RpcError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def require(condition, message="Invalid wallet RPC parameters."):
    if not condition:
        raise RpcError(-32602, message)


def valid_hash(value):
    return isinstance(value, str) and HASH.fullmatch(value)


def height_at(db, block):
    require(valid_hash(block))
    row = db.execute("SELECT height FROM blocks WHERE hash=?", (block,)).fetchone()
    if row is None:
        raise RpcError(-32001, "Block is outside the indexed canonical chain. Refresh and retry.")
    return row[0]


def hash_at(db, number):
    require(type(number) is int and 0 <= number < 2**32)
    row = db.execute("SELECT hash FROM blocks WHERE height=?", (number,)).fetchone()
    return row[0] if row else None


def signed_wallet_call(db, wire, height):
    require(isinstance(wire, str) and re.fullmatch(r"0x(?:[0-9a-f]{2}){90,400}", wire))
    try:
        raw = bytes.fromhex(wire[2:])
        _, start = _read_compact(raw, 0)
        sender, nonce, tip, tag, body = sdk_tx.decode(wire)
        era = int.from_bytes(raw[start + 86:start + 88], "little")
        require(era & 15 == 5 and era >> 4 < 64 and nonce < 2**64 and tip == 0,
                "Use a mortal 64-block wallet transaction with zero tip.")
        if tag == 0:
            require(len(body) == 28 and int.from_bytes(body[20:], "little") > 0)
        elif tag == 1:
            size, offset = _read_compact(body, 34)
            require(len(body) == offset + size + 12 and body[33] in (1, 2)
                    and re.fullmatch(b"[0-9a-f]{1,40}", body[offset:offset+size])
                    and int.from_bytes(body[-12:-4], "little") >= 100_000_000
                    and 6 <= int.from_bytes(body[-4:], "little") <= 1440)
            PublicKey(body[:33])
        elif tag == 2:
            require(len(body) == 277)
            header = protocol.Header.parse(body[64:-8])
            require(header.version == 1 and header.chain_id.hex() == GENESIS[2:]
                    and header.extra_nonce == sdk_tx.work_tag(header.chain_id, body[:32], sender, header.base))
        else:
            raise RpcError(-32602, "This gateway accepts transfers, bounty openings and finder claims.")
        birth = height - (height - (era >> 4)) % sdk_tx.ERA_PERIOD
        require(birth >= 0)
        checkpoint = bytes.fromhex(hash_at(db, birth)[2:])
        pos = len(raw) - len(body) - 2
        extra = raw[start + 86:pos]
        payload = (raw[pos:] + extra + sdk_tx.SPEC_VERSION.to_bytes(4, "little") +
                   sdk_tx.TX_VERSION.to_bytes(4, "little") + bytes.fromhex(GENESIS[2:]) + checkpoint)
        message = sdk_tx.digest(payload) if len(payload) > 256 else payload
        pub = PublicKey.from_signature_and_message(raw[start + 21:start + 86], sdk_tx.digest(message), hasher=None)
        require(protocol.address(protocol.decode(pub.format())) == sender,
                "The signature is invalid for the signer, network or current era.")
    except RpcError:
        raise
    except (IndexError, ValueError, OverflowError) as exc:
        raise RpcError(-32602, "Invalid signed wallet transaction.") from exc
    return wire


class Limits:
    def __init__(self, capacity, rate):
        self.capacity, self.rate = capacity, rate
        self.clients = OrderedDict()
        self.lock = threading.Lock()

    def accept(self, peer):
        now = time.monotonic()
        with self.lock:
            while self.clients and next(iter(self.clients.values()))[1] < now - 120:
                self.clients.popitem(last=False)
            if peer not in self.clients and len(self.clients) >= 4096:
                return False
            left, last = self.clients.pop(peer, (self.capacity, now))
            left = min(self.capacity, left + (now - last) * self.rate)
            self.clients[peer] = (max(0, left - 1), now)
            return left >= 1


class WalletGateway:
    read_arity = {"vanity_tip": (0,), "system_health": (0,), "chain_getBlockHash": (0, 1),
                  "state_getRuntimeVersion": (0, 1), "vanity_account": (1, 2), "vanity_bounty": (1, 2),
                  "vanity_issuance": (2,), "vanity_listBounties": (2,), "state_getKeysPaged": (4,),
                  "vanity_transactionInclusion": (2,), "vanity_accountActivity": (3,)}
    write_arity = {"vanity_fee": (2,), "author_submitExtrinsic": (1,), "vanity_transactionPending": (1,)}

    def __init__(self, index, upstream, proxy=None):
        self.index = Path(index).resolve().as_uri() + "?mode=ro"
        self.node = upstream
        self.proxy = str(ipaddress.ip_address(proxy)) if proxy else None
        self.read_limit, self.write_limit = Limits(80, 8), Limits(12, 1)
        self.upstream_limit = Limits(80, 20)

    def upstream(self, method, *args):
        if not self.upstream_limit.accept("node"):
            raise RpcError(-32005, "The gateway is busy. Retry shortly.")
        return self.node.rpc(method, *args)

    @lru_cache(maxsize=2048)
    def immutable(self, method, *args):
        return self.upstream(method, *args)

    def public_keys(self, head, size, cursor):
        require(type(size) is int and 1 <= size <= PAGE+1)
        require(cursor is None or isinstance(cursor, str) and re.fullmatch(STORAGE_PREFIX + "[0-9a-f]{96}", cursor))
        keys = self.immutable("state_getKeysPaged", STORAGE_PREFIX, size, cursor, head)
        if not isinstance(keys, list) or len(keys) > size:
            raise UpstreamError("Invalid bounty storage page.")
        last = cursor or STORAGE_PREFIX
        for key in keys:
            if not isinstance(key, str) or not re.fullmatch(STORAGE_PREFIX + "[0-9a-f]{96}", key) or key <= last:
                raise UpstreamError("Invalid bounty storage key.")
            raw = bytes.fromhex(key[len(STORAGE_PREFIX):])
            if blake2b(raw[16:], digest_size=16).digest() != raw[:16]:
                raise UpstreamError("Invalid bounty storage identifier.")
            last = key
        return keys

    def bounty(self, db, ident, block, height):
        record = self.immutable("vanity_bounty", ident, block)
        if record is None:
            opened = db.execute("SELECT height+lifetime FROM txs WHERE kind='Open bounty' AND bounty=? AND height<=?",
                                (ident, height)).fetchone()
            if opened and height >= opened[0]:
                record = self.immutable("vanity_bounty", ident, hash_at(db, opened[0]-1))
                if record and record["state"]["status"] == "open":
                    return {**record, "state": {"status": "expired"}}
        return record

    def read(self, db, meta, method, args):
        head = {k: meta[k] for k in ("height", "hash", "genesis")}
        if method == "vanity_tip":
            return head
        if method == "system_health":
            return {"isSyncing": meta["syncing"], "peers": meta["peers"]}
        if method == "chain_getBlockHash":
            return hash_at(db, args[0]) if args else head["hash"]
        if method == "vanity_issuance":
            require(type(args[0]) is int and args == [0, GENESIS])
            return self.immutable(method, 0, GENESIS)
        if method == "state_getKeysPaged":
            prefix, count, cursor, block = args
            require(prefix == STORAGE_PREFIX)
            height_at(db, block)
            return self.public_keys(block, count, cursor)
        if method == "vanity_listBounties":
            block, cursor = args
            if block is not None:
                head.update(height=height_at(db, block), hash=block)
            keys = self.public_keys(head["hash"], PAGE+1, cursor)
            items = []
            for key in keys[:PAGE]:
                ident = "0x" + key[-64:]
                items.append({"id": ident, "record": self.immutable("vanity_bounty", ident, head["hash"])})
            return {"head": head, "items": items, "next": keys[PAGE-1] if len(keys) > PAGE else None}
        if method == "vanity_accountActivity":
            address, block, end = args
            require(isinstance(address, str) and ADDRESS.fullmatch(address))
            height = height_at(db, block)
            require(type(end) is int and 0 <= end <= height)
            first = max(1, end - 31)
            rows = db.execute("""SELECT height,kind,amount,wire_id,'tx',pos,sender,recipient FROM txs
                                 WHERE height BETWEEN ? AND ? AND (sender=? OR recipient=?)
                                 UNION ALL SELECT height,'Mined block',NULL,hash,'block',-1,NULL,NULL FROM blocks
                                 WHERE height BETWEEN ? AND ? AND miner=? ORDER BY 1 DESC,6 DESC LIMIT 513""",
                              (first,end,address,address,first,end,address)).fetchall()
            # On a busy range return whole blocks; the caller can then page from the next height.
            next_height = first-1
            if len(rows) > 512:
                next_height = rows[-1][0]
                if next_height == end:
                    raise RpcError(-32004, "This block has too many wallet events. View it in the explorer.")
                rows = [r for r in rows if r[0] > next_height]
            result = []
            for h, label, amount, ident, kind, _, sender, recipient in rows:
                if label == "Transfer":
                    label = "Sent to self" if sender == recipient else "Sent" if sender == address else "Received"
                result.append([h,label,amount,ident,kind])
            return {"items": result, "next": [next_height, hash_at(db, next_height)] if next_height else None}
        if method == "state_getRuntimeVersion":
            block = args[0] if args else head["hash"]
            height_at(db, block)
            return self.immutable(method, block)
        key = args[0]
        block = args[1] if len(args) == 2 and args[1] is not None else head["hash"]
        height = height_at(db, block)
        if method == "vanity_account":
            require(isinstance(key, str) and ADDRESS.fullmatch(key))
            return self.immutable(method, key, block)
        require(valid_hash(key))
        if method == "vanity_bounty":
            return self.bounty(db, key, block, height)
        row = db.execute("""SELECT t.height,b.hash,t.kind,t.fee FROM txs t JOIN blocks b ON b.height=t.height
                            WHERE t.hash=? AND t.height<=?""", (key, height)).fetchone()
        if not row or row[3] is None:
            return None
        return {"transaction": key, "height": row[0], "block": row[1], "success": not row[2].startswith("Failed "),
                "fee": int(row[3])}

    def dispatch(self, db, meta, method, args):
        if method not in self.read_arity and method not in self.write_arity:
            raise RpcError(-32601, "Method is not available on the public wallet RPC.")
        require(isinstance(args, list) and len(args) in (self.read_arity.get(method) or self.write_arity[method]))
        if method in self.read_arity:
            return self.read(db, meta, method, args)
        if method == "vanity_transactionPending":
            require(valid_hash(args[0]))
            return any("0x" + sdk_tx.digest(bytes.fromhex(xt[2:])).hex() == args[0]
                       for xt in self.upstream("author_pendingExtrinsics"))
        wire = signed_wallet_call(db, args[0], meta["height"])
        if method == "vanity_fee":
            height_at(db, args[1])
            return self.upstream(method, wire, args[1])
        return self.upstream(method, wire)

    def client(self, env):
        peer = env.get("REMOTE_ADDR", "")
        if self.proxy and peer == self.proxy:
            peer = env.get("HTTP_CF_CONNECTING_IP", peer)
        try:
            ip = ipaddress.ip_address(peer)
            ip = getattr(ip, "ipv4_mapped", None) or ip
            return str(ipaddress.ip_network((ip,64), strict=False)) if ip.version == 6 else str(ip)
        except ValueError:
            return "unknown"

    def __call__(self, env, start):
        path, verb = env["PATH_INFO"], env["REQUEST_METHOD"]
        code, ident, body = 200, None, None
        try:
            if path not in ("/", "/healthz", "/readyz"):
                raise data.PageError(404, "Unknown wallet RPC path.")
            if verb != ("POST" if path == "/" else "GET"):
                raise data.PageError(405, "Use JSON-RPC POST / or GET /readyz.")
            if path == "/healthz":
                body = {"service": "vanite-wallet-rpc"}
            else:
                if path == "/":
                    client = self.client(env)
                    if not self.read_limit.accept(client):
                        raise data.PageError(429, "Too many requests. Retry shortly.")
                    length = env.get("CONTENT_LENGTH","")
                    if env.get("CONTENT_TYPE","").partition(";")[0].strip().lower() != "application/json":
                        raise data.PageError(415, "Use application/json.")
                    if not length.isdecimal() or not 0 < int(length) <= 2048:
                        raise data.PageError(413, "Supply a JSON request of at most 2048 bytes.")
                    try:
                        msg = transport.decode(env["wsgi.input"].read(int(length)))
                    except (ValueError, RecursionError) as exc:
                        raise RpcError(-32700, "Invalid JSON.") from exc
                    if not (isinstance(msg, dict) and msg.get("jsonrpc") == "2.0" and
                            type(msg.get("id")) in (str,int) and isinstance(msg.get("method"), str)):
                        raise RpcError(-32600, "Expected a single identified JSON-RPC 2.0 request.")
                    ident, method = msg["id"], msg["method"]
                    if method in self.write_arity and not self.write_limit.accept(client):
                        raise data.PageError(429, "Transaction request limit reached. Retry shortly.")
                with closing(sqlite3.connect(self.index, uri=True, timeout=2)) as db:
                    db.row_factory = sqlite3.Row
                    db.execute("BEGIN")
                    meta = data.state(db)
                    if meta["status"] != "Live" or meta.get("genesis") != GENESIS:
                        raise data.PageError(503, "Waiting for a synced public chain index.")
                    body = ({k: meta[k] for k in ("height","genesis","status")} if path == "/readyz" else
                            {"jsonrpc": "2.0", "id": ident, "result": self.dispatch(db, meta, method, msg.get("params", []))})
        except (data.PageError, RpcError, UpstreamError, sqlite3.Error) as exc:
            code = exc.code if isinstance(exc, data.PageError) else 503 if isinstance(exc, sqlite3.Error) else 200
            body = {"jsonrpc": "2.0", "id": ident, "error": {"code": exc.code if isinstance(exc, RpcError) else -32000,
                    "message": "Chain index unavailable." if isinstance(exc, sqlite3.Error) else str(exc)}}
        except Exception:
            logging.exception("Wallet RPC request failed")
            code, body = 500, {"jsonrpc":"2.0", "id":ident, "error":{"code":-32603, "message":"Internal wallet RPC error."}}
        encoded = json.dumps(body, separators=(",", ":")).encode()
        headers = [("Content-Type","application/json"), ("Cache-Control","no-store"),
                   ("X-Content-Type-Options","nosniff"), ("Content-Length",str(len(encoded)))]
        if code in (429,503):
            headers.append(("Retry-After","5"))
        start(f"{code} {HTTPStatus(code).phrase}", headers)
        return [encoded]


def main():
    from waitress import serve
    app = WalletGateway(os.environ["VANITE_INDEX"], WalletUpstream(os.environ["VANITE_RPC"]),
                        os.getenv("VANITE_TRUSTED_PROXY"))
    serve(app, host="0.0.0.0", port=8080, threads=6, connection_limit=96, channel_timeout=15,
          max_request_header_size=12288, max_request_body_size=2048, ident="Vanite Wallet RPC")


if __name__ == "__main__":
    main()
