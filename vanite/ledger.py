"""Locally signed payments and the on-chain bounty lifecycle."""
from dataclasses import dataclass
import hashlib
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
DOMAIN = b"VanityPoW/bounty-v1/transaction\0"
TRANSFER_DOMAIN = b"VanityPoW/labchain-v1/transaction\0"
PARTICIPANT_CONFIRMATIONS = 3
PARTICIPANT_MARGIN = 12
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
        if version["specName"] != "vanitypow-sdk-dev" or version["specVersion"] != 2:
            raise ValueError("Unrecognized Vanite genesis runtime")
        self.decimals = self.rpc("vanity_issuance", 0, genesis)["decimals"]
        self.coin = 10**self.decimals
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
        # Leave extra inclusion time when the local transaction pool is busy.
        pending = len(self.rpc("author_pendingExtrinsics"))
        return max(self.context.margin, (pending + 3) // 3 + 1)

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

    def wire(self, tag, role, body):
        account = self.account(role)
        balance = self.rpc("vanity_account", account["address"], None)
        if balance["free"] < self.coin:
            raise ValueError(
                f"The {role} account needs one test VNTE for the transaction fee."
            )
        unsigned = (
            DOMAIN
            + bytes.fromhex(self.genesis[2:])
            + bytes([tag])
            + bytes.fromhex(account["public"])
            + self.coin.to_bytes(8, "big")
            + balance["nonce"].to_bytes(8, "big")
            + body
        )
        return self.sign("sign", account["secret"], payload=unsigned.hex())

    def include(self, wire, reveal_id=None):
        return self.include_remote(wire, reveal_id)

    def wait_height(self, height):
        end = time.monotonic() + self.context.timeout
        while time.monotonic() < end:
            if self.head()["height"] >= height:
                return
            self.pause()
        raise ValueError("Timed out waiting for independent miners. Retry the command.")

    def check_reveal(self, ident, head):
        health = self.rpc("system_health")
        if health["isSyncing"] or not health["peers"]:
            raise ValueError(
                "The local peer is syncing or disconnected. The offset was withheld."
            )
        record = self.record(ident, head)
        state = record["state"]
        offset = self.jobs.get(ident, {}).get("offset")
        if not (
            offset
            and state["status"] == "reserved"
            and state["finder"] == self.account("finder")["public"]
            and state["offset"] == self.sign("public", offset)["public"]
            and head["height"] - state["height"] + 1 >= self.context.confirmations
            and head["height"] + self.inclusion_margin() < record["refund"]
            and self.head()["hash"] == head["hash"]
        ):
            raise ValueError(
                "Reservation or delivery margin changed. The offset was withheld."
            )

    def include_remote(self, wire, reveal_id=None):
        # Keep the exact signed bytes on disk before the first broadcast. Encoding is local,
        # so consulting a node can never disclose a reveal before the final eligibility check.
        xt = self.sign("encode", None, wire=wire)
        head = self.head()
        ident = "0x" + hashlib.sha256(bytes.fromhex(wire)).hexdigest()
        pending = self.data.get("pending")
        if pending and pending["id"] != ident:
            raise ValueError(
                "Resume the pending transaction before signing another one."
            )
        if not pending:
            raw = bytes.fromhex(wire)
            nonce_at = (
                len(DOMAIN) + 32 + 1 + 33 + 8
                if raw.startswith(DOMAIN)
                else len(TRANSFER_DOMAIN) + 32 + 33 + 20 + 8 + 8
            )
            pending = {
                "id": ident,
                "wire": wire,
                "height": head["height"],
                "nonce": int.from_bytes(raw[nonce_at : nonce_at + 8], "big"),
                "reveal": reveal_id,
            }
            self.data["pending"] = pending
            self.save()
        seen = set()
        broadcast = False
        end = time.monotonic() + self.context.timeout
        while time.monotonic() < end:
            head = self.head()
            height, block = head["height"], head["hash"]
            floor = max(0, min(height, pending["height"]) - 2)
            # Walk backwards from a selected head, including replacement blocks after a reorg.
            while height >= floor and block not in seen:
                item = self.rpc("chain_getBlock", block)["block"]
                if (
                    xt in item["extrinsics"]
                    and self.rpc("chain_getBlockHash", height) == block
                ):
                    self.data.pop("pending")
                    self.save()
                    return {"transaction": ident, "height": height, "block": block}
                seen.add(block)
                block = item["header"]["parentHash"]
                height -= 1
            if not broadcast:
                if self.context.cancel and self.context.cancel.is_set():
                    raise ValueError("Wallet action paused before broadcast.")
                if pending["reveal"]:
                    self.check_reveal(pending["reveal"], self.head())
                try:
                    self.rpc("author_submitExtrinsic", xt)
                except ValueError:
                    # An acknowledgement may have been lost. Only clear a spent nonce after
                    # inspecting the selected chain. A competing reveal must pass check_reveal on retry.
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
        if amount + self.coin > balance["free"]:
            raise ValueError("Insufficient spendable test VNTE.")
        payload = (
            TRANSFER_DOMAIN
            + bytes.fromhex(self.genesis[2:] + account["public"] + destination[2:])
            + amount.to_bytes(8, "big")
            + self.coin.to_bytes(8, "big")
            + balance["nonce"].to_bytes(8, "big")
        )
        return self.include_remote(
            self.sign("sign", account["secret"], payload=payload.hex())
        )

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
        if not 1 <= amount < 1 << 64 or not 6 <= lifetime <= 1440:
            raise ValueError(
                "Use a positive u64 amount and a lifetime of 6 to 1440 blocks."
            )
        if not allow_short_lifetime:
            minimum = self.minimum_claim_window()
            if lifetime < minimum:
                raise ValueError(f"Reference finders need at least {minimum} remaining blocks at current pool load. "
                                 "Choose a longer lifetime to leave time for searching.")
        free = self.rpc("vanity_account", self.account("buyer")["address"], None)["free"]
        if free < amount + self.coin:
            raise ValueError(
                "The buyer needs enough test VNTE for the bounty and opening fee."
            )
        key = secret()
        buyer = bytes.fromhex(self.sign("public", key)["public"])
        body = (
            buyer
            + bytes([1 if kind == "prefix" else 2])
            + len(pattern).to_bytes(2, "big")
            + pattern.encode()
            + amount.to_bytes(8, "big")
            + lifetime.to_bytes(4, "big")
        )
        wire = self.wire(1, "buyer", body)
        ident = "0x" + hashlib.sha256(bytes.fromhex(wire)).hexdigest()
        self.jobs[ident] = {"buyer_secret": key, "open_wire": wire}
        self.data["latest"] = ident
        self.save()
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
                if recovered != result["vanity_address"]:
                    raise ValueError("Buyer key does not match the delivered address.")
                result["buyer_key_verified"] = True
        return result

    def reserve(self, ident, *, found_offset):
        head = self.head()
        local = self.jobs.get(ident, {})
        if local.get("open_wire") and self.rpc("vanity_bounty", ident, head["hash"]) is None:
            self.include(local["open_wire"])
            head = self.head()
        record = self.record(ident, head)
        state = record["state"]
        if (
            state["status"] == "reserved"
            and state["finder"] != self.account("finder")["public"]
        ):
            raise ValueError("Another finder holds the reservation.")
        if state["status"] in ("reserved", "paid"):
            return self.show(ident)
        if (
            record["state"]["status"] != "open"
            or head["height"] + 1 > record["refund"] - 5
        ):
            raise ValueError("The bounty is past its reservation cutoff.")

        def check_window():
            if record["refund"] - self.head()["height"] < self.minimum_claim_window():
                raise ValueError(
                    "Insufficient time to confirm and deliver. The finder kept the offset private."
                )

        check_window()
        if "offset" not in local:
            if found_offset is not None:
                if not re.fullmatch(r"[0-9a-f]{64}", found_offset) or not 0 < int(found_offset, 16) < ref.N:
                    raise ValueError("Invalid finder offset.")
                point = ref.add(ref.decode(bytes.fromhex(record["buyer"])), ref.decode(bytes.fromhex(self.sign("public", found_offset)["public"])))
                mask = record["pattern"] if record["kind"] == "prefix" else record["pattern"].rjust(40, "?")
                if point is None or not ref.mask_match(ref.address(point), mask):
                    raise ValueError("The saved offset does not solve this bounty.")
            if found_offset is None:
                raise ValueError("Search this bounty before reserving it.")
            local["offset"] = found_offset
            self.jobs[ident] = local
            self.save()
        finder = self.account("finder")
        body = self.sign(
            "reservation",
            local["offset"],
            chain=self.genesis[2:],
            id=ident[2:],
            finder=finder["public"],
        )
        check_window()
        self.include(self.wire(2, "finder", bytes.fromhex(body)))
        result = self.show(ident)
        if (
            result["state"]["status"] != "reserved"
            or result["state"]["finder"] != finder["public"]
        ):
            raise ValueError("The local finder did not win this reservation.")
        return result

    def reveal(self, ident, advance=False):
        head = self.head()
        record = self.record(ident, head)
        state = record["state"]
        if state["status"] == "paid":
            return self.show(ident)
        offset = self.jobs.get(ident, {}).get("offset")
        if (
            state["status"] != "reserved"
            or not offset
            or state["finder"] != self.account("finder")["public"]
            or state["offset"] != self.sign("public", offset)["public"]
        ):
            raise ValueError("No matching local reservation. The offset was withheld.")
        needed = max(0, self.context.confirmations - (head["height"] - state["height"] + 1))
        if head["height"] + needed + self.inclusion_margin() >= record["refund"]:
            raise ValueError("Too close to refund. The offset was withheld.")
        if needed:
            if not advance:
                raise ValueError(f"Mine {needed} more block(s) before revealing.")
            self.wait_height(head["height"] + needed)
            return self.reveal(ident)
        # Only pass the scalar to the node after checking the canonical reservation and margin.
        body = bytes.fromhex(ident[2:] + offset)
        self.include(
            self.wire(3, "finder", body), reveal_id=ident
        )
        result = self.show(ident)
        if (
            result["state"]["status"] != "paid"
            or result["state"]["finder"] != self.account("finder")["address"]
        ):
            raise ValueError("The selected chain has not paid the recorded finder.")
        return result
