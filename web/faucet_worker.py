"""Sign fixed-amount faucet transfers on the same host as the validating node."""
from contextlib import closing
import logging
import os
from pathlib import Path
import time

from coincurve import PrivateKey
from vanite import sdk_tx
from vanite.ownership import FileLease
from vanite.sdk_mining import V3_NETWORK, rpc_hash
from .chain import ADDRESS, GENESIS, READ_METHODS, Node, UpstreamError, connect
from .faucet import AMOUNT, DAY, MAX_FEE, Faucet


class SigningNode(Node):
    methods = READ_METHODS | {"state_getRuntimeVersion", "vanity_fee", "author_submitExtrinsic"}


def wallet_key(path, expected):
    """Create the key once, in a private volume. Never replace a missing funded key."""
    with closing(connect(path)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS wallet(id INTEGER PRIMARY KEY CHECK(id=1), secret BLOB NOT NULL)")
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT secret FROM wallet WHERE id=1").fetchone()
        if row is None:
            if expected:
                raise RuntimeError("Restore the original faucet key volume.")
            key = PrivateKey().secret
            db.execute("INSERT INTO wallet VALUES(1,?)", (key,))
        else:
            key = row[0]
        secret = key.hex()
        address = sdk_tx.local_sign("public", secret)["address"]
        if expected and address != expected:
            raise RuntimeError("The faucet wallet differs from the address recorded in the claim database.")
        return secret, address


def transfer_call(recipient):
    if not ADDRESS.fullmatch(recipient) or recipient == "0x" + "0" * 40:
        raise ValueError("Invalid payout recipient.")
    return b"\x02\x00" + bytes.fromhex(recipient[2:]) + AMOUNT.to_bytes(8, "little")


class Payouts:
    def __init__(self, store, key_path, node):
        self.store = store
        self.rpc = node.rpc
        with closing(connect(store.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            expected = db.execute("SELECT address FROM faucet").fetchone()[0]
            self.key, self.address = wallet_key(key_path, expected)
            db.execute("UPDATE faucet SET address=?,checked=0 WHERE id=1", (self.address,))
        self.sender = bytes.fromhex(self.address[2:])

    def outcome(self, claim, head):
        """Follow one branch and require its observed tip to still be canonical."""
        last = min(head["height"], claim["birth"] + sdk_tx.ERA_PERIOD)
        if last < claim["birth"]:
            return None
        at = self.rpc("chain_getBlockHash", last)
        for height in range(last, claim["birth"] - 1, -1):
            block = self.rpc("chain_getBlock", at)["block"]
            if int(block["header"]["number"], 16) != height:
                raise UpstreamError("Inconsistent block height.")
            if claim["wire"] in block["extrinsics"]:
                pos = block["extrinsics"].index(claim["wire"])
                outcomes = {i: ok for i, ok, _ in self.rpc("vanity_outcomes", at)}
                if type(outcomes.get(pos)) is not bool:
                    raise UpstreamError("The node has no dispatch outcome yet.")
                if self.rpc("chain_getBlockHash", head["height"]) != head["hash"]:
                    raise UpstreamError("The selected chain changed.")
                return height, outcomes[pos]
            at = block["header"]["parentHash"]
        if self.rpc("chain_getBlockHash", head["height"]) != head["hash"]:
            raise UpstreamError("The selected chain changed.")
        return None

    def settle(self, db, claim, head, account, now):
        nonce = int(account["nonce"])
        expired = head["height"] >= claim["birth"] + sdk_tx.ERA_PERIOD
        if nonce > claim["nonce"] or expired:
            found = self.outcome(claim, head)
            if found:
                height, success = found
                if head["height"] < height + 2:
                    return
                with db:
                    db.execute("UPDATE claims SET status=?,finished=? WHERE id=?",
                               ("paid" if success else "failed", now, claim["id"]))
                return
            if expired:
                if head["height"] >= claim["birth"] + sdk_tx.ERA_PERIOD + 2:
                    with db:
                        db.execute("UPDATE claims SET status='failed',finished=? WHERE id=?", (now, claim["id"]))
                return
        if nonce != claim["nonce"] or now - (claim["last_send"] or 0) < 20:
            return
        sender, signed_nonce, tip, tag, body = sdk_tx.decode(claim["wire"])
        if (sender != self.sender or signed_nonce != nonce or tip or tag != 0 or
                body != transfer_call(claim["recipient"])[2:] or claim["recipient"] == self.address):
            raise ValueError("The pending transfer differs from its faucet reservation.")
        # A timeout after broadcast is ambiguous. Save the wire before sending and only replay those bytes.
        with db:
            db.execute("UPDATE claims SET last_send=? WHERE id=?", (now, claim["id"]))
        txid = self.rpc("author_submitExtrinsic", claim["wire"])
        if txid != claim["txid"]:
            raise UpstreamError("Unexpected submission acknowledgment.")

    def tick(self, now=None):
        now = int(time.time()) if now is None else now
        head = self.rpc("vanity_tip")
        if head["genesis"] != GENESIS or self.rpc("chain_getBlockHash", 0) != GENESIS:
            raise UpstreamError("Faucet node is on a different chain.")
        rpc_hash(head["hash"])
        health = self.rpc("system_health")
        if health["isSyncing"] is not False or not health["peers"]:
            raise UpstreamError("Faucet node is waiting for sync or peers.")
        version = self.rpc("state_getRuntimeVersion", head["hash"])
        if (version["specName"], version["specVersion"], version["transactionVersion"]) != (
                "vanite-testnet-v3", sdk_tx.SPEC_VERSION, sdk_tx.TX_VERSION):
            raise UpstreamError("Faucet node has an unsupported runtime.")
        if self.rpc("vanity_issuance", 0, head["hash"])["decimals"] != 8:
            raise UpstreamError("Faucet node has an unsupported denomination.")
        account = self.rpc("vanity_account", self.address, head["hash"])
        free, nonce = int(account["free"]), int(account["nonce"])
        # Fee queries decode the fixed-size signature without verifying it. This sample cannot be spent.
        sample = sdk_tx.sign(transfer_call(self.address), None, self.sender, V3_NETWORK.chain_id,
                             head, nonce, lambda *args, **kwargs: "00" * 65)
        fee = self.rpc("vanity_fee", sample, head["hash"])
        if type(fee) is not int or not 0 < fee <= MAX_FEE:
            raise UpstreamError("Faucet fee quote is outside the wallet limit.")
        with closing(connect(self.store.path)) as db:
            with db:
                db.execute("UPDATE faucet SET balance=?,fee=?,checked=? WHERE id=1", (free, fee, now))
                db.execute("UPDATE claims SET ip_tag=NULL WHERE ip_tag IS NOT NULL AND finished<=?", (now - DAY,))
                db.execute("DELETE FROM claims WHERE finished<=?", (now - 7 * DAY,))
            claim = db.execute("SELECT * FROM claims WHERE status='signed'").fetchone()
            if claim is None:
                claim = db.execute("SELECT * FROM claims WHERE status='queued' ORDER BY created,rowid LIMIT 1").fetchone()
                if claim is None:
                    return
                if free <= AMOUNT + fee or claim["recipient"] == self.address:
                    with db:
                        db.execute("UPDATE claims SET status='failed',finished=? WHERE id=?", (now, claim["id"]))
                    return
                call = transfer_call(claim["recipient"])
                wire = sdk_tx.sign(call, self.key, self.sender, V3_NETWORK.chain_id, head, nonce, sdk_tx.local_sign)
                txid = "0x" + sdk_tx.digest(bytes.fromhex(wire[2:])).hex()
                with db:
                    db.execute("UPDATE claims SET status='signed',wire=?,txid=?,nonce=?,birth=? WHERE id=?",
                               (wire, txid, nonce, head["height"], claim["id"]))
                claim = db.execute("SELECT * FROM claims WHERE id=?", (claim["id"],)).fetchone()
            self.settle(db, claim, head, account, now)


def main():
    os.umask(0o077)
    store = Faucet(Path(os.environ["VANITE_FAUCET_DB"]))
    key_path = Path(os.environ["VANITE_FAUCET_KEY_DB"])
    with FileLease(key_path):
        worker = Payouts(store, key_path, SigningNode(os.environ["VANITE_RPC"]))
        print("Faucet funding address", worker.address, flush=True)
        while True:
            try:
                worker.tick()
            except (UpstreamError, OSError, ValueError, KeyError, TypeError) as exc:
                # Do not put keys, IPs, signed payloads or RPC response bodies in operator logs.
                logging.warning("Faucet worker will retry (%s).", type(exc).__name__)
            time.sleep(5)


if __name__ == "__main__":
    main()
