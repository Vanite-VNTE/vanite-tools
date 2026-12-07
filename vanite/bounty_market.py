"""Read SDK bounty listings and use the participant wallet for local finder and buyer actions."""
from dataclasses import asdict, dataclass
from hashlib import blake2b
import json
from pathlib import Path
import re
import threading

from .ledger import MIN_SEARCH_BLOCKS
from . import protocol as ref
from . import settings, transport
from .ownership import FileLease
from .public_rpc import PAGE, STORAGE_PREFIX, PublicWalletNode, wallet_connection
from .sdk_mining import ChainNotReady, SdkMiningNode, rpc_hash
from . import sdk_tx
from .sdk_tx import local_sign as desktop_sign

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
                or item.status not in ("open", "paid", "expired") or item.amount < 1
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


class SearchTarget:
    """The Tk thread selects jobs. Only the mining thread uses their blinded search streams."""
    def __init__(self, *, auto_claim=False):
        self.lock = threading.Lock()
        self.job = None
        self.auto_claim = threading.Event()
        if auto_claim:
            self.auto_claim.set()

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


class ClaimDeferred(ValueError):
    """An automatic claim can retry with its existing authorization."""

    def __init__(self, message, *, retry_seconds=15):
        super().__init__(message)
        self.retry_seconds = retry_seconds


class BountyMarket:
    def __init__(self, network, url, directory, *, wallet_rpc=""):
        self.wallet_node = wallet_connection(network, wallet_rpc)
        # A mining or listing URL never chooses where signed transactions are sent.
        self.node = (self.wallet_node if not url or url == self.wallet_node.url
                     else SdkMiningNode(url, network.chain_id))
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
        if isinstance(self.node, PublicWalletNode):
            page = self.node.bounty_page(head, cursor)
            return page["head"], [Bounty.from_record(i["id"], i["record"]) for i in page["items"]], page["next"]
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

    def save_match(self, job, offset, address, preheader, counter, *, auto_claim=False):
        # The scalar stays in the owner's wallet tree, out of personal vanity receipts.
        settings.local_wallet(self.directory)
        self.vault.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self.match_file(job.ident)
        with FileLease(path, wait=3):
            if path.exists():
                return False
            from .mining import _atomic_json
            match = {"offset": f"{offset:064x}", "address": address,
                     "preheader": preheader.hex(), "counter": counter}
            if auto_claim:
                match["auto_claim"] = asdict(job)
            _atomic_json(path, match)
            return auto_claim

    def queued_claims(self):
        for path in sorted(self.vault.glob("match-*.json")):
            if not re.fullmatch(r"match-[0-9a-f]{64}", path.stem):
                continue
            try:
                match = json.loads(path.read_bytes())
            except (FileNotFoundError, ValueError):
                continue
            if isinstance(match, dict) and isinstance(match.get("auto_claim"), dict):
                yield "0x" + path.stem[6:]

    def local_ids(self, *, matches_only=False, buyers_only=False):
        ids = set() if buyers_only else {"0x" + p.stem[6:] for p in self.vault.glob("match-*.json")}
        state = self.vault / ("0x" + self.node.chain_id.hex() + ".json")
        if state.exists():
            jobs = json.loads(state.read_bytes())["jobs"]
            ids.update(ident for ident, job in jobs.items() if (not buyers_only or job.get("buyer_secret") or job.get("recovered_key"))
                       and (not matches_only or job.get("offset")))
        return sorted(ids)

    def transact(self, action, *, ident=None, cancel=None, **fields):
        from .ledger import Wallet, WalletContext, parse_coins
        node = self.wallet_node
        try:
            node.ready()
        except ChainNotReady as exc:
            if action == "auto_claim":
                raise ClaimDeferred(str(exc), retry_seconds=1) from exc
            raise
        genesis = "0x" + node.chain_id.hex()
        version = node.rpc("state_getRuntimeVersion", node.tip()["hash"])
        if (version.get("specName"), version.get("specVersion"), version.get("transactionVersion")) != ("vanite-testnet-v3", 3, 3):
            raise ValueError("This runtime uses a different transaction format.")
        address, key_file = settings.local_wallet(self.directory)
        if fields.get("expected_address", "0x" + address) != "0x" + address:
            raise ValueError("The selected wallet changed. Review the new receiving address before sending.")
        self.vault.mkdir(mode=0o700, parents=True, exist_ok=True)
        def wallet_rpc(method, *params):
            try:
                return node.rpc(method, *params)
            except ValueError:
                if method == "author_submitExtrinsic":
                    raise ValueError("The node rejected the signed transaction. Check pending actions and the wallet balance.") from None
                raise
        public = isinstance(node, PublicWalletNode)
        context = WalletContext(self.vault, wallet_rpc, node.tip, desktop_sign, cancel=cancel,
                                inclusion=node.inclusion if public else None, is_pending=node.pending if public else None)
        try:
            lease = FileLease(self.vault / "transactions", busy_message="Another wallet action is already running.")
        except ValueError as exc:
            raise ClaimDeferred(str(exc)) from exc
        with lease:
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
                return wallet.include_remote(pending["wire"], pending.get("claim"))
            if action == "status":
                return wallet.status()
            if action == "show":
                return wallet.show(wallet.ident(ident))
            if action == "recover":
                return wallet.recover(wallet.ident(ident))
            if action in ("claim", "auto_claim"):
                ident = wallet.ident(ident)
                if pending and pending.get("claim") != ident:
                    raise ClaimDeferred("Finish the pending wallet transaction or use Resume pending in Wallet.")
                if action == "auto_claim":
                    return self._auto_claim(wallet, ident, address, pending, cancel)
                return self._claim(wallet, ident, address, pending, fields.get("approved"))
            if pending:
                raise ValueError("Use Resume transaction before starting another wallet action.")
            if action == "send":
                return wallet.send(fields["destination"], parse_coins(fields["amount"], wallet.decimals))
            if action == "post":
                return wallet.open(fields["kind"], fields["pattern"], parse_coins(fields["amount"], wallet.decimals),
                                   fields["lifetime"], allow_short_lifetime=fields.get("allow_short_lifetime", False))
            if action == "refund":
                return wallet.refund(wallet.ident(ident))
            raise ValueError("Unknown marketplace action.")

    def _claim(self, wallet, ident, address, pending, approved, *, resume_only=False, before_submit=None):
        def verify_terms(record):
            if approved is not None and Bounty.from_record(ident, record) != approved:
                raise ValueError("The validating node reports different bounty terms. Review them before claiming.")

        if pending:
            sender, _, _, tag, body = sdk_tx.decode(pending["wire"])
            if sender.hex() != address or tag != 2 or body[:32] != rpc_hash(ident):
                raise ValueError("The pending transaction does not match this finder and bounty.")
            wallet.include_remote(pending["wire"], ident, verify_terms=verify_terms)
            return self._paid_receipt(wallet.show(ident), address)
        record = wallet.record(ident, self.wallet_node.tip())
        if record["state"]["status"] == "paid":
            return self._paid_receipt(wallet.show(ident), address)
        if record["state"]["status"] == "expired":
            raise ValueError("The bounty expired and its reward was refunded.")
        verify_terms(record)
        if resume_only:
            raise ValueError("The previous automatic claim was interrupted. Review the saved match before signing again.")
        match = self.match_file(ident)
        if not match.is_file():
            raise ValueError("Search this bounty to save a finder-bound match first.")
        receipt = wallet.claim(ident, json.loads(match.read_bytes()), before_submit=before_submit,
                               verify_terms=verify_terms)
        return self._paid_receipt(receipt, address)

    def _auto_claim(self, wallet, ident, address, pending, cancel):
        from .mining import _atomic_json
        path = self.match_file(ident)
        try:
            match = json.loads(path.read_bytes())
        except FileNotFoundError:
            return None
        if "auto_claim" not in match:
            return None
        approved = Bounty(**match["auto_claim"])
        # After an interruption we may confirm payment or resume the exact signed
        # transaction. Creating another signature requires the manual claim action.
        resume_only = match.get("auto_claim_started", False)

        def record_attempt():
            match["auto_claim_started"] = True
            _atomic_json(path, match)

        def finish():
            del match["auto_claim"]
            match.pop("auto_claim_started", None)
            _atomic_json(path, match)

        try:
            receipt = self._claim(wallet, ident, address, pending, approved, resume_only=resume_only,
                                  before_submit=record_attempt)
        except ChainNotReady as exc:
            raise ClaimDeferred(str(exc), retry_seconds=1) from exc
        except ValueError:
            if not (cancel and cancel.is_set()):
                finish()
            raise
        finish()
        return receipt

    @staticmethod
    def _paid_receipt(receipt, address):
        state = receipt["state"]
        if state["status"] != "paid" or state["finder"] != "0x" + address:
            raise ValueError("The selected chain has not paid this finder wallet.")
        return receipt
