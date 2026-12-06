"""Explorer queries. Each page reads one snapshot of the canonical index."""
import json
import re
import time

from .chain import ADDRESS, HASH

BOUNTY_FILTERS = ("open", "claimed", "expired", "refunded", "all")


class PageError(Exception):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def rows(db, sql, args=()):
    return [dict(row) for row in db.execute(sql, args)]


def cursor(value, paired=False):
    pat = r"([0-9]{1,18}),([0-9]{1,7})" if paired else r"([0-9]{1,18})"
    match = re.fullmatch(pat, value)
    if not match:
        raise PageError(400, "The page cursor is invalid.")
    return tuple(map(int, match.groups()))


def state(db):
    tip = db.execute("SELECT height,hash FROM blocks ORDER BY height DESC LIMIT 1").fetchone()
    meta = db.execute("SELECT data FROM network").fetchone()
    if not tip or not meta:
        raise PageError(503, "The explorer is connecting to the testnet. Please try again shortly.")
    network = json.loads(meta[0])
    network.update(height=tip["height"], hash=tip["hash"])
    network["status"] = ("Node unavailable" if time.time() - network["checked"] > 45 else
                         "Indexing" if tip["height"] < network["node_height"] - 1 else
                         "Node syncing" if network["syncing"] else
                         "No peers" if network["peers"] == 0 else "Live")
    return network


def block_page(db, before=""):
    args = cursor(before) if before else ()
    result = rows(db, "SELECT * FROM blocks " + ("WHERE height<? " if args else "") +
                  "ORDER BY height DESC LIMIT 21", args)
    return {"items":result[:20], "next":str(result[19]["height"]) if len(result) > 20 else None}


TX_COLUMNS = "t.*, b.stamp"


def activity(db, before="", where="", args=(), size=20, *, source="txs"):
    conditions = [where] if where else []
    if before:
        conditions.append("(t.height,t.pos)<(?,?)")
        args += cursor(before, True)
    sql = f"SELECT {TX_COLUMNS} FROM {source} t JOIN blocks b ON b.height=t.height "
    if conditions:
        sql += "WHERE " + " AND ".join(conditions)
    result = rows(db, sql + " ORDER BY t.height DESC,t.pos DESC LIMIT ?", args + (size + 1,))
    last = result[size - 1] if len(result) > size else None
    return {"items":result[:size], "next":f"{last['height']},{last['pos']}" if last else None}


def lookup(db, node, kind, value, meta):
    value = value.lower()
    if kind == "block":
        if re.fullmatch(r"[0-9]{1,18}", value):
            sql, key = "height", int(value)
        elif HASH.fullmatch(value):
            sql, key = "hash", value
        else:
            raise PageError(400, "Enter a block height or a 32-byte block hash.")
        found = rows(db, f"SELECT * FROM blocks WHERE {sql}=?", (key,))
        if not found:
            raise PageError(404, "This block is outside the indexed canonical chain.")
        block = found[0]
        block["transactions"] = rows(db, "SELECT * FROM txs WHERE height=? ORDER BY pos", (block["height"],))
        return block
    if kind == "address":
        if not ADDRESS.fullmatch(value):
            raise PageError(400, "Enter a 20-byte Vanite address starting with 0x.")
        account = node.state("vanity_account", value, meta["hash"])
        mined = rows(db, "SELECT * FROM blocks WHERE miner=? ORDER BY height DESC LIMIT 10", (value,))
        return dict(address=value, free=str(account["free"]), held=str(account["held"]), nonce=str(account["nonce"]),
                    at=meta["height"], recent=activity(db, where="(t.sender=? OR t.recipient=?)", args=(value,value), size=10)["items"],
                    mined=mined, mined_count=db.execute("SELECT COUNT(*) FROM blocks WHERE miner=?", (value,)).fetchone()[0])
    if not HASH.fullmatch(value):
        raise PageError(400, "Enter a 32-byte hash starting with 0x.")
    if kind == "tx":
        found = rows(db, f"SELECT {TX_COLUMNS},b.hash AS block_hash FROM txs t JOIN blocks b ON b.height=t.height "
                     "WHERE t.hash=? OR t.wire_id=? ORDER BY t.height DESC,t.pos DESC LIMIT 1", (value,value))
        if not found:
            raise PageError(404, "This transaction was not found in the indexed chain.")
        return found[0]
    bounty = node.state("vanity_bounty", value, meta["hash"])
    opened = db.execute("SELECT height+lifetime AS refund, status FROM bounty_openings WHERE bounty=?",
                        (value,)).fetchone()
    if bounty is None and opened and meta["height"] >= opened["refund"]:
        anchor = db.execute("SELECT hash FROM blocks WHERE height=?", (opened["refund"] - 1,)).fetchone()
        if anchor:
            bounty = node.state("vanity_bounty", value, anchor["hash"])
    if bounty is None:
        raise PageError(404, "This bounty does not exist at the indexed block.")
    if bounty["state"]["status"] == "open" and meta["height"] >= bounty["refund"]:
        bounty = {**bounty, "state": {"status": "expired"}}
    status = bounty["state"]["status"]
    listing_status = opened["status"] if opened else ("claimed" if status == "paid" else status)
    return dict(id=value, kind=bounty["kind"], pattern=bounty["pattern"], amount=str(bounty["amount"]),
                status=status, listing_status=listing_status, opening=bounty["opening"], refund=bounty["refund"],
                funder=bounty["funder"], at=meta["height"],
                activity=activity(db, where="t.bounty=?", args=(value,), size=20)["items"])


def search(db, query):
    value = query.strip().lower()
    if re.fullmatch(r"[0-9]{1,18}", value):
        return [("Block", "/block/" + str(int(value)))]
    if not value.startswith("0x"):
        value = "0x" + value
    if ADDRESS.fullmatch(value):
        return [("Address", "/address/" + value)]
    if not HASH.fullmatch(value):
        raise PageError(400, "Enter a block height, address, transaction hash, block hash, or bounty ID.")
    links = []
    if db.execute("SELECT 1 FROM blocks WHERE hash=?", (value,)).fetchone():
        links.append(("Block", "/block/" + value))
    if db.execute("SELECT 1 FROM txs WHERE wire_id=? OR hash=?", (value,value)).fetchone():
        links.append(("Transaction", "/tx/" + value))
    if db.execute("SELECT 1 FROM txs WHERE bounty=? AND kind='Open bounty'", (value,)).fetchone():
        links.append(("Bounty", "/bounty/" + value))
    if not links:
        raise PageError(404, "No indexed block, transaction, or bounty matches this hash.")
    return links


def overview(db, meta):
    blocks = rows(db, "SELECT * FROM blocks ORDER BY height DESC LIMIT 49")
    intervals = [{"height":a["height"], "seconds":a["stamp"] - b["stamp"]} for a,b in zip(blocks,blocks[1:])]
    return {"network":meta, "blocks":blocks[:6], "intervals":list(reversed(intervals)),
            "transactions":activity(db, size=5)["items"],
            "transaction_count":db.execute("SELECT COUNT(*) FROM txs").fetchone()[0]}
