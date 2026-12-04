"""Read SDK bounty listings and use the participant wallet for local finder and buyer actions."""
from dataclasses import dataclass
from hashlib import blake2b, sha256
import json
from pathlib import Path
import re
import secrets
import threading

from .ledger import MIN_SEARCH_BLOCKS
from . import protocol as ref
from . import settings, transport
from .ownership import FileLease
from .sdk_mining import SdkMiningNode, _compact, rpc_hash

# FRAME Twox128("Bounties") for both the pallet name and the storage map name.
STORAGE_PREFIX = "0x" + "a37f719efab16103103a0c8c2c784ce1" * 2
PAGE = 24


@dataclass(frozen=True)
class Bounty:
    ident: str
    buyer: str
    kind: str
    pattern: str
    amount: int
    opening: int
    refund: int
    status: str

    @classmethod
    def from_record(cls, ident, record):
        rpc_hash(ident)
        if not isinstance(record, dict):
            raise ValueError("This bounty is absent from the selected chain.")
        item = cls(ident, record["buyer"], record["kind"], record["pattern"], record["amount"],
                   record["opening"], record["refund"], record["state"]["status"])
        ref.decode(bytes.fromhex(item.buyer))
        for value in (item.amount, item.opening, item.refund):
            ref.uint(value, 64)
        if (item.kind not in ("prefix", "suffix") or not re.fullmatch(r"[0-9a-f]{1,40}", item.pattern)
                or item.status not in ("open", "reserved", "paid", "expired") or item.amount < 1
                or item.refund <= item.opening):
            raise ValueError("Invalid on-chain bounty record.")
        return item

    @property
    def mask(self):
        return self.pattern if self.kind == "prefix" else self.pattern.rjust(40, "?")

    def searchable(self, height):
        return self.status == "open" and self.opening <= height <= self.refund - MIN_SEARCH_BLOCKS

    def still_open(self, record, height):
        return record is not None and self == Bounty.from_record(self.ident, record) and self.searchable(height)


def coins(atoms):
    whole, remainder = divmod(atoms, 100_000_000)
    return f"{whole}.{remainder:08d}".rstrip("0").rstrip(".") if remainder else str(whole)


def desktop_sign(op, key, **args):
    """The SDK wallet's signer interface, using local libsecp256k1 on Windows."""
    if op == "encode":
        wire = bytes.fromhex(args["wire"])
        if len(wire) > 512:
            raise ValueError("Bounty transaction exceeds the runtime limit.")
        # General v5, extension version 0, Bounties::submit, SCALE bounded byte vector.
        body = b"\x45\x00\x02\x00" + _compact(len(wire)) + wire
        return "0x" + (_compact(len(body)) + body).hex()
    from coincurve import PrivateKey
    secret = PrivateKey(bytes.fromhex(key))
    public = secret.public_key.format()
    if op == "public":
        return {"public": public.hex(), "address": "0x" + ref.address(ref.decode(public)).hex()}
    if op == "sign":
        payload = bytes.fromhex(args["payload"])
        signature = secret.sign(sha256(payload).digest(), hasher=None)
        return (payload + bytes([len(signature)]) + signature).hex()
    if op == "reservation":
        ident = bytes.fromhex(args["id"])
        message = b"VanityPoW/bounty-v1/reservation\0" + bytes.fromhex(args["chain"]) + ident + bytes.fromhex(args["finder"]) + public
        proof = secret.sign_schnorr(sha256(message).digest(), aux_randomness=secrets.token_bytes(32))
        return (ident + public + proof).hex()
    raise ValueError("Unknown wallet signing operation.")


class SearchTarget:
    """The Tk thread selects jobs. Only the mining thread uses their blinded search streams."""
    def __init__(self):
        self.lock = threading.Lock()
        self.job = None

    def select(self, job):
        with self.lock:
            self.job = job

    def get(self):
        with self.lock:
            return self.job

    def finish(self, job):
        with self.lock:
            if self.job == job:
                self.job = None


class BountyMarket:
    def __init__(self, network, url, directory):
        self.node = SdkMiningNode(url, network.chain_id)
        self.directory = Path(directory)
        self.vault = settings.wallet_directory(self.directory) / "bounties" / network.chain_id.hex()

    def listing(self, ident, head):
        ident = "0x" + rpc_hash(ident).hex()
        return Bounty.from_record(ident, self.node.rpc("vanity_bounty", ident, head["hash"]))

    def searchable_listing(self, ident):
        head = self.node.tip()
        job = self.listing(ident, head)
        if not job.searchable(head["height"]):
            raise ValueError("The bounty is closed or too near its refund height.")
        return job

    def page(self, head=None, cursor=None):
        if head is None:
            head = self.node.tip()
        elif self.node.rpc("chain_getBlockHash", head["height"]) != head["hash"]:
            raise ValueError("The selected chain changed. Refresh the marketplace.")
        keys = self.node.rpc("state_getKeysPaged", STORAGE_PREFIX, PAGE + 1, cursor, head["hash"])
        if not isinstance(keys, list) or len(keys) > PAGE + 1:
            raise ValueError("Invalid bounty storage page.")
        jobs = []
        last = cursor or STORAGE_PREFIX
        for key in keys[:PAGE]:
            if not isinstance(key, str) or not key.startswith(STORAGE_PREFIX) or len(key) != len(STORAGE_PREFIX) + 96 or key <= last:
                raise ValueError("Invalid bounty storage key.")
            raw = bytes.fromhex(key[len(STORAGE_PREFIX):])
            if blake2b(raw[16:], digest_size=16).digest() != raw[:16]:
                raise ValueError("Bounty ID does not match the storage key.")
            jobs.append(self.listing("0x" + raw[16:].hex(), head))
            last = key
        return head, jobs, last if len(keys) > PAGE else None

    def match_file(self, ident):
        return self.vault / ("match-" + rpc_hash(ident).hex() + ".json")

    def save_match(self, job, offset, address):
        # The scalar stays in the owner's wallet tree, out of personal vanity receipts.
        settings.local_wallet(self.directory)
        self.vault.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self.match_file(job.ident)
        with FileLease(path, wait=3):
            if not path.exists():
                from .mining import _atomic_json
                _atomic_json(path, {"offset": f"{offset:064x}", "address": address})

    def local_ids(self, *, matches_only=False):
        ids = {"0x" + p.stem[6:] for p in self.vault.glob("match-*.json")}
        state = self.vault / ("0x" + self.node.chain_id.hex() + ".json")
        if state.exists():
            jobs = json.loads(state.read_bytes())["jobs"]
            ids.update(ident for ident, job in jobs.items() if not matches_only or job.get("offset"))
        return sorted(ids)

    def transact(self, action, *, ident=None, cancel=None, **fields):
        from .ledger import Wallet, WalletContext, parse_coins
        self.node.ready()
        genesis = "0x" + self.node.chain_id.hex()
        # Check the local extrinsic encoding on harmless bytes before signing anything.
        version = self.node.rpc("state_getRuntimeVersion", self.node.tip()["hash"])
        if (version["specName"] != "vanitypow-sdk-dev" or version["specVersion"] != 2
                or version["transactionVersion"] != 1
                or self.node.rpc("vanity_encodeTransaction", "00") != desktop_sign("encode", None, wire="00")):
            raise ValueError("This runtime uses a different transaction format.")
        address, key_file = settings.local_wallet(self.directory)
        if fields.get("expected_address", "0x" + address) != "0x" + address:
            raise ValueError("The selected wallet changed. Review the new receiving address before sending.")
        self.vault.mkdir(mode=0o700, parents=True, exist_ok=True)
        def wallet_rpc(method, *params):
            try:
                return self.node.rpc(method, *params)
            except ValueError:
                if method == "author_submitExtrinsic":
                    raise ValueError("The node rejected the signed transaction. Check pending actions and the wallet balance.") from None
                raise
        context = WalletContext(self.vault, wallet_rpc, self.node.tip, desktop_sign, cancel=cancel)
        with FileLease(self.vault / "transactions", busy_message="Another wallet action is already running."):
            local_key = transport.decode(key_file.read_bytes())["private_key"]
            wallet = Wallet(genesis, context=context, participant_key=local_key)
            if wallet.account("participant")["address"] != "0x" + address:
                raise ValueError("The marketplace wallet belongs to a different local account.")
            pending = wallet.data.get("pending")
            if action in ("inspect_pending", "forget"):
                if not pending:
                    raise ValueError("There is no pending signed transaction.")
                if action == "inspect_pending":
                    return {"transaction": pending["id"]}
                if pending["id"] != fields["transaction"]:
                    raise ValueError("The pending transaction changed. Review it again.")
                wallet.data.pop("pending")
                wallet.save()
                return {"transaction": pending["id"]}
            if action == "resume":
                if not pending:
                    raise ValueError("There is no pending signed transaction.")
                return wallet.include_remote(pending["wire"], pending.get("reveal"))
            if action == "status":
                return wallet.status()
            if action == "recover":
                return wallet.recover(wallet.ident(ident), self.vault / ("buyer-" + rpc_hash(ident).hex() + ".json"),
                                      reuse_verified=True)
            if pending:
                raise ValueError("Use Resume transaction before starting another wallet action.")
            if action == "send":
                return wallet.send(fields["destination"], parse_coins(fields["amount"], wallet.decimals))
            if action == "post":
                return wallet.open(fields["kind"], fields["pattern"], parse_coins(fields["amount"], wallet.decimals),
                                   fields["lifetime"], allow_short_lifetime=fields.get("allow_short_lifetime", False))
            if action != "claim":
                raise ValueError("Unknown marketplace action.")
            ident = wallet.ident(ident)
            record = wallet.record(ident, self.node.tip())
            if record["state"]["status"] == "paid":
                return self._paid_receipt(wallet.show(ident), address)
            if record["state"]["status"] == "expired":
                raise ValueError("The bounty expired and its reward was refunded.")
            offset = wallet.jobs.get(ident, {}).get("offset")
            if not offset:
                match = self.match_file(ident)
                if not match.is_file():
                    raise ValueError("Search this bounty to save a matching offset first.")
                offset = json.loads(match.read_bytes())["offset"]
            fees = 2 if record["state"]["status"] == "open" else 1
            balance = wallet_rpc("vanity_account", "0x" + address, None)
            if balance["free"] < fees * wallet.coin:
                raise ValueError(f"Fund the local finder wallet 0x{address} with {fees} test VNTE for fees.")
            wallet.reserve(ident, found_offset=offset)
            return self._paid_receipt(wallet.reveal(ident, advance=True), address)

    @staticmethod
    def _paid_receipt(receipt, address):
        state = receipt["state"]
        if state["status"] != "paid" or state["finder"] != "0x" + address:
            raise ValueError("The selected chain has not paid this finder wallet.")
        return receipt
