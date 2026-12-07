"""Locally signed payments and the on-chain bounty lifecycle."""
from dataclasses import dataclass
import json
from pathlib import Path
import re
import secrets
import time
from threading import Event
from typing import Callable
from . import protocol as ref
from .keys import publish_private, replace_private
from . import sdk_tx
from .sdk_mining import ChainNotReady, _compact, rpc_hash
DOMAIN = ref.BOUNTY_TRANSACTION_DOMAIN
TRANSFER_DOMAIN = ref.TRANSFER_DOMAIN
TOKEN_DECIMALS = 8
COIN = 10**TOKEN_DECIMALS
PARTICIPANT_CONFIRMATIONS = 3
PARTICIPANT_MARGIN = 3
MIN_SEARCH_BLOCKS = PARTICIPANT_CONFIRMATIONS + PARTICIPANT_MARGIN + 1

def parse_coins(value, decimals):
    if len(value) > 21 + decimals or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        raise ValueError("Enter a positive coin amount using decimal digits.")
    whole, _, fraction = value.partition(".")
    if len(fraction) > decimals:
        raise ValueError(f"This network accepts at most {decimals} decimal places.")
    atoms = int(whole + fraction.ljust(decimals, "0"))
    if not 0 < atoms < 1 << 64:
        raise ValueError("Amount is outside the native ledger range.")
    return atoms


def format_coins(atoms, decimals):
    whole, fraction = divmod(atoms, 10**decimals)
    return f"{whole}.{fraction:0{decimals}d}" if decimals else str(whole)


def secret():
    return f"{secrets.randbelow(ref.N - 1) + 1:064x}"


def _matching_export(path, expected, *, reuse=True):
    try:
        with path.open("rb") as stream:
            if not reuse:
                raise FileExistsError(str(path))
            existing = json.load(stream)
    except FileNotFoundError:
        return False
    if existing != expected:
        raise ValueError("The existing export differs from the verified buyer key. It was preserved.")
    return True


@dataclass(frozen=True)
class WalletContext:
    directory: Path
    rpc: Callable
    head: Callable
    signer: Callable
    confirmations: int = PARTICIPANT_CONFIRMATIONS
    margin: int = PARTICIPANT_MARGIN
    timeout: int = 300
    cancel: Event | None = None
    inclusion: Callable | None = None
    is_pending: Callable | None = None


class Wallet:
    def __init__(self, genesis, *, context, participant_key):
        self.context = context
        self.rpc, self.head, self.sign = self.context.rpc, self.context.head, self.context.signer
        self.genesis = genesis
        version = self.rpc("state_getRuntimeVersion", genesis)
        if (version.get("specName"), version.get("specVersion"), version.get("transactionVersion")) != ("vanite-testnet-v3", 3, 3):
            raise ValueError("Unrecognized Vanite genesis runtime")
        reported = self.rpc("vanity_issuance", 0, genesis).get("decimals")
        if type(reported) is not int or reported != TOKEN_DECIMALS:
            raise ValueError("Unexpected VNTE denomination. Check the validating node.")
        self.decimals = TOKEN_DECIMALS
        self.coin = COIN
        self.path = self.context.directory / (genesis + ".json")
        if self.path.exists():
            self.data = json.loads(self.path.read_text())
        else:
            accounts = {"participant": {"secret": participant_key, **self.sign("public", participant_key)}}
            self.data = {
                "accounts": accounts,
                "jobs": {},
                "latest": None,
            }
            self.save()
        self.accounts = self.data["accounts"]
        self.jobs = self.data["jobs"]

    def inclusion_margin(self):
        # Valid claims have reserved operational capacity independent of the normal transfer queue.
        return self.context.margin

    def minimum_claim_window(self):
        return self.context.confirmations + self.inclusion_margin() + 1

    def pause(self):
        if self.context.cancel is None:
            time.sleep(0.5)
        elif self.context.cancel.wait(0.5):
            raise ValueError("Wallet action paused. Pending work was saved.")

    def account(self, role):
        return self.accounts["participant"]

    def save(self):
        replace_private(self.path, json.dumps(self.data).encode())

    def status(self):
        head = self.head()
        accounts = {
            role: {
                "address": a["address"],
                **self.rpc("vanity_account", a["address"], head["hash"]),
            }
            for role, a in self.accounts.items()
        }
        for balance in accounts.values():
            for field in ("free", "held"):
                balance[field + "_coins"] = format_coins(balance[field], self.decimals)
        return {
            "tip": head,
            "token_decimals": self.decimals,
            "peers": {"node": self.rpc("system_health")["peers"]},
            "accounts": accounts,
            "latest": self.data["latest"],
            "bounties": list(self.jobs),
            "pending": self.data.get("pending", {}).get("id"),
        }

    def wire(self, tag, role, body, *, head=None):
        account = self.account(role)
        head = head or self.head()
        balance = self.rpc("vanity_account", account["address"], head["hash"])
        return sdk_tx.sign(bytes([2, tag]) + body, account["secret"], bytes.fromhex(account["address"][2:]),
                           rpc_hash(self.genesis), head, balance["nonce"], self.sign)

    def include(self, wire, claim_id=None):
        return self.include_remote(wire, claim_id)

    def check_claim(self, ident, head):
        health = self.rpc("system_health")
        if health.get("isSyncing") is not False:
            raise ChainNotReady("The validating node is syncing.")
        record = self.record(ident, head)
        if record["state"]["status"] != "open" or head["height"] + self.inclusion_margin() >= record["refund"]:
            raise ValueError("The claim is past its safe inclusion window.")
        if self.head()["hash"] != head["hash"]:
            raise ChainNotReady("The chain advanced during validation. Check the bounty at the new tip.")
        return record

    def _inclusion(self, xt, ident, height, block, floor, seen):
        if self.context.inclusion:
            result = self.context.inclusion(ident, block)
            if result is not None:
                if result["transaction"] != ident or type(result["success"]) is not bool:
                    raise ValueError("Invalid wallet transaction inclusion.")
                ref.uint(result["height"], 64)
                ref.uint(result["fee"], 64)
                rpc_hash(result["block"])
                if not floor <= result["height"] <= height:
                    raise ValueError("The transaction is outside its signed block window.")
            return result
        while height >= floor and block not in seen:
            item = self.rpc("chain_getBlock", block)["block"]
            if xt in item["extrinsics"] and self.rpc("chain_getBlockHash", height) == block:
                pos = item["extrinsics"].index(xt)
                for index, ok, fee in self.rpc("vanity_outcomes", block):
                    if index == pos:
                        return {"height": height, "block": block, "success": ok, "fee": fee}
                raise ValueError("The validating node has no dispatch outcome for this extrinsic.")
            seen.add(block)
            block = item["header"]["parentHash"]
            height -= 1
        return None

    def include_remote(self, wire, claim_id=None, *, verify_terms=None):
        xt = wire
        sender, nonce, _, tag, body = sdk_tx.decode(xt)
        if self.context.inclusion and tag not in (0, 1, 2):
            raise ValueError("This action requires your own validating node in Wallet RPC settings.")
        head = self.head()
        ident = "0x" + sdk_tx.digest(bytes.fromhex(wire[2:])).hex()
        pending = self.data.get("pending")
        if pending and pending["id"] != ident:
            raise ValueError(
                "Resume the pending transaction before signing another one."
            )
        if not pending:
            pending = {"id": ident, "wire": wire, "height": head["height"], "nonce": nonce, "claim": claim_id}
            self.data["pending"] = pending
            self.save()
        seen = set()
        broadcast = False
        end = time.monotonic() + self.context.timeout
        while time.monotonic() < end:
            head = self.head()
            height, block = head["height"], head["hash"]
            floor = max(0, min(height, pending["height"]) - 2)
            last = pending["height"] + sdk_tx.ERA_PERIOD
            if height > last:
                height, block = last, self.rpc("chain_getBlockHash", last)
            included = self._inclusion(xt, ident, height, block, floor, seen)
            if included:
                height, block, fee = included["height"], included["block"], included["fee"]
                if included["success"] and tag == 1:
                    job_id = sdk_tx.bounty_id(rpc_hash(self.genesis), sender, body, nonce)
                    if job_id in self.jobs:
                        self.jobs[job_id].update(open_height=height, open_block=block,
                                                 refund=height + int.from_bytes(body[-4:], "little"))
                self.data.pop("pending")
                self.save()
                if not included["success"]:
                    raise ValueError(f"The transaction failed on chain at height {height}. SDK fee {format_coins(fee, self.decimals)} VNTE.")
                return {"transaction": ident, "height": height, "block": block, "fee": fee}
            if head["height"] >= last:
                self.data.pop("pending")
                self.save()
                raise ValueError("The signed transaction expired without canonical inclusion. Review and submit a new transaction.")
            if not broadcast:
                if self.context.cancel and self.context.cancel.is_set():
                    raise ValueError("Wallet action paused before broadcast.")
                if pending.get("claim"):
                    record = self.check_claim(pending["claim"], head)
                    if verify_terms:
                        verify_terms(record)
                    if head["height"] - record["opening"] + 1 < self.context.confirmations:
                        raise ChainNotReady("Waiting for the canonical bounty opening to confirm.")
                fee = self.rpc("vanity_fee", xt, head["hash"])
                if type(fee) is not int or not 0 < fee <= self.coin:
                    raise ValueError("The validating node's SDK fee exceeds the approved one-VNTE limit.")
                principal = 0
                if tag == 0:
                    principal = int.from_bytes(body[20:28], "little")
                elif tag == 1:
                    principal = int.from_bytes(body[-12:-4], "little")
                free = self.rpc("vanity_account", self.account("participant")["address"], head["hash"])["free"]
                if free <= principal + fee:
                    raise ValueError("Insufficient spendable VNTE for the amount, quoted SDK fee and account deposit.")

                try:
                    self.rpc("author_submitExtrinsic", xt)
                except ValueError:
                    # An acknowledgement may have been lost. Only clear a spent nonce after
                    # inspecting the selected chain. Each claim retry also rechecks its deadline.
                    in_pool = self.context.is_pending(xt) if self.context.is_pending else xt in self.rpc("author_pendingExtrinsics")
                    if not in_pool:
                        # The acknowledgement and indexing can race. Recheck canonical inclusion before clearing a spent nonce.
                        if (
                            self.rpc(
                                "vanity_account",
                                self.account("participant")["address"],
                                None,
                            )["nonce"]
                            > pending["nonce"]
                        ):
                            observed = self.head()
                            if self._inclusion(xt, ident, observed["height"], observed["hash"], floor, set()):
                                continue
                            self.data.pop("pending")
                            self.save()
                        raise
                broadcast = True
            self.pause()
        raise ChainNotReady(f"Timed out waiting for inclusion. Use 'resume' for {ident}.")

    def send(self, destination, amount):
        if (
            not re.fullmatch("0x[0-9a-fA-F]{40}", destination)
            or not 0 < amount < 1 << 64
        ):
            raise ValueError("Provide a 20-byte destination and a positive u64 amount.")
        account = self.account("participant")
        balance = self.rpc("vanity_account", account["address"], self.head()["hash"])
        if amount >= balance["free"]:
            raise ValueError("Insufficient spendable test VNTE.")
        return self.include_remote(self.wire(0, "participant", bytes.fromhex(destination[2:]) + amount.to_bytes(8, "little")))

    def recover(self, ident, destination=None, *, reuse_verified=False):
        job = self.jobs.get(ident, {})
        selected = None
        if "used_offset" in job:
            # Funds may already be at this address even if the paying branch later changes.
            export = {"address": job["used_address"], "private_key": job["recovered_key"]}
            if self.sign("public", export["private_key"])["address"] != export["address"]:
                raise ValueError("The saved bounty key does not match its selected address.")
        else:
            receipt, key = self._receipt_and_key(ident)
            if key is None:
                raise ValueError("Recovery needs the buyer's original job key and a selected paid receipt.")
            export = {"address": receipt["vanity_address"], "private_key": key}
            selected = dict(job, buyer_public=receipt["buyer"], used_offset=receipt["state"]["scalar"],
                            used_address=export["address"], recovered_key=key)
            del selected["buyer_secret"]
        standard = self.path.with_name("buyer-" + rpc_hash(ident).hex() + ".json")
        if destination is None:
            destination, reuse_verified = standard, True
        else:
            destination = Path(destination)
        if selected is not None and destination != standard:
            # Older v3 wallets recorded the first delivery only in the standard export.
            _matching_export(standard, export)
        exists = _matching_export(destination, export, reuse=reuse_verified)

        if selected is not None:
            self.jobs[ident] = selected
            try:
                self.save()  # Commit the choice before publishing a spending key.
            except BaseException:
                self.jobs[ident] = job
                raise
        if not exists:
            publish_private(destination, json.dumps(export).encode(), replace=False)
        return {"address": export["address"], "saved": str(destination)}

    def open(self, kind, pattern, amount, lifetime, *, allow_short_lifetime=False):
        if kind not in ("prefix", "suffix"):
            raise ValueError("Choose a prefix or suffix bounty.")
        if not re.fullmatch("[0-9a-f]{1,40}", pattern):
            raise ValueError("Use 1 to 40 lowercase hex digits for the pattern.")
        if not self.coin <= amount < 1 << 64 or not 6 <= lifetime <= 1440:
            raise ValueError(
                "Use at least one VNTE and a lifetime of 6 to 1440 blocks."
            )
        if not allow_short_lifetime:
            minimum = self.minimum_claim_window()
            if lifetime < minimum:
                raise ValueError(f"Reference finders need at least {minimum} remaining blocks. "
                                 "Choose a longer lifetime to leave time for searching.")
        free = self.rpc("vanity_account", self.account("buyer")["address"], None)["free"]
        if free <= amount:
            raise ValueError(
                "The buyer needs enough test VNTE for the bounty and opening fee."
            )
        key = secret()
        buyer_public = self.sign("public", key)["public"]
        if buyer_public == self.account("participant")["public"] or any(
            key in (job.get("buyer_secret"), job.get("recovered_key")) or job.get("buyer_public") == buyer_public
            for job in self.jobs.values()
        ):
            raise ValueError("The generated buyer key is already in this wallet. Try posting again with a fresh key.")
        body = (
            bytes.fromhex(buyer_public)
            + bytes([1 if kind == "prefix" else 2])
            + _compact(len(pattern))
            + pattern.encode()
            + amount.to_bytes(8, "little")
            + lifetime.to_bytes(4, "little")
        )
        head = self.head()
        wire = self.wire(1, "buyer", body, head=head)
        sender, nonce, _, _, _ = sdk_tx.decode(wire)
        ident = sdk_tx.bounty_id(rpc_hash(self.genesis), sender, body, nonce)
        self.jobs[ident] = {"buyer_secret": key, "open_wire": wire, "birth": head["height"],
                            "pattern": pattern, "kind": kind}
        self.data["latest"] = ident
        # include persists the buyer key and the exact pending extrinsic in one journal replacement.
        self.include(wire)
        return self.show(ident)

    def ident(self, value):
        value = self.data["latest"] if value == "latest" else value
        if not value or not re.fullmatch("0x[0-9a-fA-F]{64}", value):
            raise ValueError(
                "Give a bounty ID, or open a bounty before using 'latest'."
            )
        return value.lower()

    def record(self, ident, head):
        a = self.rpc("vanity_bounty", ident, head["hash"])
        job = self.jobs.get(ident, {})
        refund = job.get("refund")
        if a is None and "open_wire" in job and self.context.inclusion is None:
            opening = job.get("open_height")
            if opening is None or self.rpc("chain_getBlockHash", opening) != job.get("open_block"):
                # The same mortal opening can reappear at a different height after a reorg.
                refund = None
                for number in range(job["birth"], min(head["height"] + 1, job["birth"] + sdk_tx.ERA_PERIOD)):
                    at = self.rpc("chain_getBlockHash", number)
                    if at and job["open_wire"] in self.rpc("chain_getBlock", at)["block"]["extrinsics"]:
                        _, _, _, _, body = sdk_tx.decode(job["open_wire"])
                        refund = number + int.from_bytes(body[-4:], "little")
                        job.update(open_height=number, open_block=at, refund=refund)
                        self.save()
                        break
        if a is None and refund and head["height"] >= refund:
            # The last eligible block retains every paid receipt, including the scalar.
            at = self.rpc("chain_getBlockHash", refund - 1)
            if at:
                a = self.rpc("vanity_bounty", ident, at)
        if a and a["state"]["status"] == "open" and head["height"] >= a["refund"]:
            a = {**a, "state": {"status": "expired"}}
        if a is None:
            raise ValueError(f"Bounty {ident} is absent at height {head['height']}.")
        return a

    def show(self, ident):
        receipt, _ = self._receipt_and_key(ident)
        return receipt

    def _receipt_and_key(self, ident):
        head = self.head()
        record = self.record(ident, head)
        result = {"id": ident, "height": head["height"], **record}
        result["amount_coins"] = format_coins(record["amount"], self.decimals)
        job = self.jobs.get(ident, {})
        if "used_address" in job:
            result["selected_address"] = job["used_address"]
        if record["state"]["status"] != "paid":
            return result, None
        scalar = int(record["state"]["scalar"], 16)
        point = ref.add(ref.decode(bytes.fromhex(record["buyer"])), ref.multiply(scalar))
        address = ref.address(point)
        result["vanity_address"] = "0x" + address.hex()
        if "used_offset" in job:
            if int(job["used_offset"], 16) != scalar:
                result["buyer_key_verified"] = False
                return result, None
            key = job["recovered_key"]
        elif "buyer_secret" in job:
            combined = (int(job["buyer_secret"], 16) + scalar) % ref.N
            key = f"{combined:064x}"
        else:
            return result, None
        mask = job["pattern"] if job["kind"] == "prefix" else job["pattern"].rjust(40, "?")
        if self.sign("public", key)["address"] != result["vanity_address"] or not ref.mask_match(address, mask):
            raise ValueError("Buyer key does not match the delivered address.")
        result["buyer_key_verified"] = True
        return result, key

    def claim(self, ident, match, *, before_submit=None, verify_terms=None):
        timeout = time.monotonic() + self.context.timeout
        while True:
            head = self.head()
            record = self.check_claim(ident, head)
            if verify_terms:
                verify_terms(record)
            if head["height"] - record["opening"] + 1 >= self.context.confirmations:
                break
            if time.monotonic() >= timeout:
                raise ChainNotReady("Timed out waiting for the bounty opening to confirm.")
            self.pause()
        pre = ref.unhex(match["preheader"], 205)
        header = ref.Header.parse(pre)
        sender = bytes.fromhex(self.account("finder")["address"][2:])
        bounty = rpc_hash(ident)
        chain = rpc_hash(self.genesis)
        counter = match["counter"]
        scalar = ref.unhex(match["offset"], 32)
        offset = int.from_bytes(scalar, "big")
        if not 0 < offset < ref.N or header.version != 1 or header.chain_id != chain or header.extra_nonce != sdk_tx.work_tag(chain, bounty, sender, header.base):
            raise ValueError("The saved work belongs to a different finder, bounty or network.")
        _, _, mined, address = ref.candidate(header, counter)
        owned = ref.add(ref.decode(ref.unhex(record["buyer"], 33)), ref.multiply(offset))
        mask = record["pattern"] if record["kind"] == "prefix" else record["pattern"].rjust(40, "?")
        if owned != mined or address.hex() != match["address"] or not ref.mask_match(address, mask):
            raise ValueError("The saved work does not solve the approved bounty.")
        wire = self.wire(2, "finder", bounty + scalar + pre + counter.to_bytes(8, "little"))
        if before_submit:
            before_submit()
        self.include_remote(wire, ident, verify_terms=verify_terms)
        return self.show(ident)

    def refund(self, ident):
        return self.include(self.wire(3, "participant", rpc_hash(ident)))
