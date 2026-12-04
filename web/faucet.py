"""Durable faucet reservations shared by the explorer and its payout worker."""
from contextlib import closing
import hashlib
import hmac
import ipaddress
import secrets
import time

from .chain import ADDRESS, GENESIS, connect
from .data import PageError

AMOUNT = 100 * 100_000_000
MAX_FEE = 100_000_000
DAY = 24 * 60 * 60
ACTIVE = "status IN ('queued','signed')"
SCHEMA = """
CREATE TABLE IF NOT EXISTS faucet (
    id INTEGER PRIMARY KEY CHECK(id=1), genesis TEXT NOT NULL, salt BLOB NOT NULL,
    address TEXT, balance INTEGER NOT NULL DEFAULT 0, fee INTEGER NOT NULL DEFAULT 0,
    checked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS claims (
    id TEXT PRIMARY KEY, ip_tag BLOB, recipient TEXT NOT NULL, created INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('queued','signed','paid','failed')),
    finished INTEGER, wire TEXT, txid TEXT, nonce INTEGER, birth INTEGER, last_send INTEGER
);
CREATE INDEX IF NOT EXISTS claim_ip ON claims(ip_tag,finished);
CREATE UNIQUE INDEX IF NOT EXISTS active_ip ON claims(ip_tag) WHERE status IN ('queued','signed');
CREATE UNIQUE INDEX IF NOT EXISTS one_signed_claim ON claims(status) WHERE status='signed';
CREATE INDEX IF NOT EXISTS payout_queue ON claims(status,created);
"""


class ClaimError(PageError):
    def __init__(self, code, message, *, retry=None, receipt=None):
        super().__init__(code, message)
        self.retry = retry
        self.receipt = receipt


def client_ip(env, proxied):
    # Waitress strips forwarding headers from untrusted peers and rewrites REMOTE_ADDR
    # from the rightmost hop for the configured tunnel. Ignore user-provided IP headers.
    try:
        ip = ipaddress.ip_address(env.get("REMOTE_ADDR", ""))
        if getattr(ip, "scope_id", None):
            raise ValueError()
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if proxied:
            forwarded = env.get("HTTP_X_FORWARDED_FOR", "").split(",")[-1].strip()
            verified = ipaddress.ip_address(forwarded.strip("[]"))
            if (getattr(verified, "ipv4_mapped", None) or verified) != ip or not ip.is_global:
                raise ValueError()
        return ip.packed
    except ValueError:
        raise ClaimError(403, "The faucet could not verify your connection. Open it through the public explorer.") from None


class Faucet:
    def __init__(self, path):
        self.path = path
        with closing(connect(path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            with db:
                db.execute("INSERT OR IGNORE INTO faucet(id,genesis,salt) VALUES(1,?,?)",
                           (GENESIS, secrets.token_bytes(32)))
                row = db.execute("SELECT genesis,salt FROM faucet").fetchone()
                if row["genesis"] != GENESIS:
                    raise ValueError("Faucet database belongs to another network.")
                self.salt = row["salt"]

    def tag(self, ip):
        return hmac.digest(self.salt, b"ip\0" + ip, hashlib.sha256)

    def token(self, ip, now):
        bucket = str(int(now) // 3600).encode()
        return hmac.digest(self.salt, b"form\0" + ip + bucket, hashlib.sha256).hex()

    def valid_token(self, ip, token, now):
        return token.isascii() and any(hmac.compare_digest(token, self.token(ip, stamp))
                                       for stamp in (now, now - 3600))

    @staticmethod
    def state(db, now):
        row = dict(db.execute("SELECT address,balance,fee,checked FROM faucet").fetchone())
        reserved = db.execute("SELECT COUNT(*) FROM claims WHERE " + ACTIVE).fetchone()[0]
        row["online"] = bool(row["address"] and now - 60 <= row["checked"] <= now)
        row["funded"] = row["balance"] > (reserved + 1) * (AMOUNT + row["fee"])
        return row

    def info(self):
        with closing(connect(self.path)) as db:
            return self.state(db, int(time.time()))

    def reserve(self, ip, recipient, now):
        recipient = recipient.strip().lower()
        if not ADDRESS.fullmatch(recipient) or recipient == "0x" + "0" * 40:
            raise ClaimError(400, "Enter a receiving address beginning with 0x followed by 40 hexadecimal characters.")
        tag = self.tag(ip)
        with closing(connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute(
                "SELECT id,status,finished,recipient FROM claims WHERE ip_tag=? AND (" + ACTIVE +
                " OR (status='paid' AND finished>?)) ORDER BY created DESC LIMIT 1",
                (tag, now - DAY)).fetchone()
            if previous:
                retry = previous["finished"] + DAY - now if previous["status"] == "paid" else None
                message = ("This IP has already received its daily payout." if retry else
                           "A claim from this IP is already in progress.")
                receipt = previous["id"] if previous["recipient"] == recipient else None
                raise ClaimError(429, message, retry=retry, receipt=receipt)
            state = self.state(db, now)
            if recipient == state["address"]:
                raise ClaimError(400, "Enter your own receiving address. This is the faucet’s funding address.")
            if not state["online"]:
                raise ClaimError(503, "The faucet is connecting to its node. Try again shortly.")
            if not state["funded"]:
                raise ClaimError(503, "The faucet is waiting for funding. You can still claim after it is topped up.")
            ident = secrets.token_hex(16)
            db.execute("INSERT INTO claims(id,ip_tag,recipient,created,status) VALUES(?,?,?,?,'queued')",
                       (ident, tag, recipient, now))
            return ident

    def receipt(self, ident):
        with closing(connect(self.path)) as db:
            row = db.execute("SELECT id,recipient,status,txid,finished FROM claims WHERE id=?", (ident,)).fetchone()
            if not row:
                raise PageError(404, "This faucet receipt does not exist or has expired.")
            return dict(row)
