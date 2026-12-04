"""Locally signed payments and the on-chain bounty lifecycle."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import secrets
import time
from threading import Event
from typing import Callable
from . import protocol as ref
from .keys import replace_private
from . import sdk_tx
from .sdk_mining import _compact, rpc_hash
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
            raise ValueError("The local validating node is syncing.")
        record = self.record(ident, head)
        if record["state"]["status"] != "open" or head["height"] + self.inclusion_margin() >= record["refund"]:
            raise ValueError("The claim is past its safe inclusion window.")
        if self.head()["hash"] != head["hash"]:
            raise ValueError("The local chain changed. Review the bounty again.")
        return record

    def include_remote(self, wire, claim_id=None):
        xt = wire
        sender, nonce, _, tag, body = sdk_tx.decode(xt)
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
            # Walk backwards from a selected head, including replacement blocks after a reorg.
            while height >= floor and block not in seen:
                item = self.rpc("chain_getBlock", block)["block"]
                if (
                    xt in item["extrinsics"]
                    and self.rpc("chain_getBlockHash", height) == block
                ):
                    index = item["extrinsics"].index(xt)
                    outcomes = self.rpc("vanity_outcomes", block)
                    outcome = next(((ok, fee) for i, ok, fee in outcomes if i == index), None)
                    if outcome is None:
                        raise ValueError("The validating node has no dispatch outcome for this extrinsic.")
                    success, fee = outcome
                    if success:
                        if tag == 1:
                            job_id = sdk_tx.bounty_id(rpc_hash(self.genesis), sender, body, nonce)
                            if job_id in self.jobs:
                                self.jobs[job_id].update(open_height=height, open_block=block,
                                                         refund=height + int.from_bytes(body[-4:], "little"))
                    self.data.pop("pending")
                    self.save()
                    if not success:
                        raise ValueError(f"The transaction failed on chain at height {height}. SDK fee {format_coins(fee, self.decimals)} VNTE.")
                    return {"transaction": ident, "height": height, "block": block, "fee": fee}
                seen.add(block)
                block = item["header"]["parentHash"]
                height -= 1
            if head["height"] >= last:
                self.data.pop("pending")
                self.save()
                raise ValueError("The signed transaction expired without canonical inclusion. Review and submit a new transaction.")
            if not broadcast:
                if self.context.cancel and self.context.cancel.is_set():
                    raise ValueError("Wallet action paused before broadcast.")
                if pending.get("claim"):
                    record = self.check_claim(pending["claim"], head)
                    if head["height"] - record["opening"] + 1 < self.context.confirmations:
                        raise ValueError("Wait for the canonical bounty opening to confirm before retrying.")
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
                    if xt not in self.rpc("author_pendingExtrinsics"):
                        if (
                            self.rpc(
                                "vanity_account",
                                self.account("participant")["address"],
                                None,
                            )["nonce"]
                            > pending["nonce"]
                        ):
                            self.data.pop("pending")
                            self.save()
                        raise
                broadcast = True
            self.pause()
        raise ValueError(f"Timed out waiting for inclusion. Use 'resume' for {ident}.")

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

    def recover(self, ident, destination, *, reuse_verified=False):
        receipt = self.show(ident)
        if not receipt.get("buyer_key_verified"):
            raise ValueError(
                "Recovery needs the buyer's original job key and a selected paid receipt."
            )
        scalar = (
            int(self.jobs[ident]["buyer_secret"], 16)
            + int(receipt["state"]["scalar"], 16)
        ) % ref.N
        export = {"address": receipt["vanity_address"], "private_key": f"{scalar:064x}"}
        result = {"address": receipt["vanity_address"], "saved": str(destination)}
        try:
            fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            if not reuse_verified:
                raise
            if json.loads(Path(destination).read_text()) != export:
                raise ValueError("The existing export differs from the verified buyer key.")
            return result
        with os.fdopen(fd, "w") as output:
            json.dump(export, output)
            output.flush()
            os.fsync(output.fileno())
        return result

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
        buyer = bytes.fromhex(self.sign("public", key)["public"])
        body = (
            buyer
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
        if a is None and "open_wire" in job:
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
        head = self.head()
        record = self.record(ident, head)
        result = {"id": ident, "height": head["height"], **record}
        result["amount_coins"] = format_coins(record["amount"], self.decimals)
        if record["state"]["status"] == "paid":
            scalar = int(record["state"]["scalar"], 16)
            point = ref.add(
                ref.decode(bytes.fromhex(record["buyer"])), ref.multiply(scalar)
            )
            result["vanity_address"] = "0x" + ref.address(point).hex()
            buyer = self.jobs.get(ident, {}).get("buyer_secret")
            if buyer:
                combined = (int(buyer, 16) + scalar) % ref.N
                recovered = self.sign("public", f"{combined:064x}")["address"]
                own = self.jobs[ident]
                mask = own["pattern"] if own["kind"] == "prefix" else own["pattern"].rjust(40, "?")
                if recovered != result["vanity_address"] or not ref.mask_match(ref.address(point), mask):
                    raise ValueError("Buyer key does not match the delivered address.")
                result["buyer_key_verified"] = True
        return result

    def claim(self, ident, match):
        timeout = time.monotonic() + self.context.timeout
        while True:
            head = self.head()
            record = self.check_claim(ident, head)
            if head["height"] - record["opening"] + 1 >= self.context.confirmations:
                break
            if time.monotonic() >= timeout:
                raise ValueError("Timed out waiting for the bounty opening to confirm.")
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
        self.include(self.wire(2, "finder", bounty + scalar + pre + counter.to_bytes(8, "little")), ident)
        return self.show(ident)

    def refund(self, ident):
        return self.include(self.wire(3, "participant", rpc_hash(ident)))
