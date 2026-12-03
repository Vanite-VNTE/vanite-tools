"""Offline import of a chain-specific v2 participant wallet."""
from hashlib import sha256
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from . import keys, protocol, transport
from .ledger import DOMAIN, TRANSFER_DOMAIN
from .ownership import FileLease
from .settings import local_wallet, wallet_directory


def _scalar(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-fA-F]{64}", value):
        raise ValueError("Invalid scalar in the standalone wallet.")
    number = int(value, 16)
    if not 0 < number < protocol.N:
        raise ValueError("Invalid scalar in the standalone wallet.")
    return number


def _pending_valid(pending, genesis, public, jobs):
    wire = bytes.fromhex(pending["wire"])
    if pending["id"] != "0x" + sha256(wire).hexdigest() or type(pending["height"]) is not int or pending["height"] < 0:
        return False
    reveal = None
    if wire.startswith(DOMAIN + genesis):
        pos = len(DOMAIN) + len(genesis)
        tag = wire[pos:pos + 1]
        sender = pos + 1
        nonce = sender + 33 + 8
        if tag == b"\x03":
            body = nonce + 8
            reveal = "0x" + wire[body:body + 32].hex()
            if jobs.get(reveal, {}).get("offset") != wire[body + 32:body + 64].hex():
                return False
        elif tag not in (b"\x01", b"\x02"):
            return False
    elif wire.startswith(TRANSFER_DOMAIN + genesis):
        sender = len(TRANSFER_DOMAIN) + len(genesis)
        nonce = sender + 33 + 20 + 8 + 8
    else:
        return False
    return (wire[sender:sender + 33] == public and len(wire) > nonce + 8
            and pending["nonce"] == int.from_bytes(wire[nonce:nonce + 8], "big") and pending["reveal"] == reveal)


def import_v2(source, directory, network, expected_address=None):
    name = "0x" + network.chain_id.hex() + ".json"
    source = Path(source).expanduser().resolve()
    if source.is_dir():
        source = source / name
    if source.name != name or not source.is_file():
        raise ValueError(f"Select the standalone participant wallet named {name} or its containing directory.")
    original = source.read_bytes()
    try:
        state = transport.decode(original)
        account = state["accounts"]["participant"]
        secret = _scalar(account["secret"])
        point = keys.public_from_secret(secret)
        public = protocol.encode(point)
        address = "0x" + protocol.address(point).hex()
        if account["public"] != public.hex() or account["address"] != address:
            raise ValueError
        jobs = state["jobs"]
        for ident, job in jobs.items():
            if not re.fullmatch("0x[0-9a-f]{64}", ident) or not isinstance(job, dict):
                raise ValueError
            if "buyer_secret" in job:
                buyer = protocol.encode(keys.public_from_secret(_scalar(job["buyer_secret"])))
                wire = bytes.fromhex(job["open_wire"])
                start = DOMAIN + network.chain_id + b"\x01" + public
                if (sha256(wire).hexdigest() != ident[2:] or not wire.startswith(start)
                        or wire[len(start) + 16:len(start) + 49] != buyer):
                    raise ValueError
            if "offset" in job:
                _scalar(job["offset"])
        if state["latest"] is not None and state["latest"] not in jobs:
            raise ValueError
        if "pending" in state and not _pending_valid(state["pending"], network.chain_id, public, jobs):
            raise ValueError
    except (AttributeError, KeyError, IndexError, TypeError, ValueError) as error:
        raise ValueError("The standalone wallet contains inconsistent participant keys or journal data.") from error
    if expected_address is not None and expected_address.lower() != address:
        raise ValueError("The supplied receiving address does not match the source wallet.")
    dest = wallet_directory(directory)
    relative = Path("bounties") / network.chain_id.hex() / name
    with FileLease(dest.parent / "wallet-init", wait=15):
        if dest.exists():
            journal = dest / relative
            if not journal.is_file() or journal.read_bytes() != original or local_wallet(directory)[0] != address[2:]:
                raise ValueError("This destination contains a different wallet or journal. Choose a new directory.")
        else:
            with TemporaryDirectory(dir=dest.parent) as temp:
                staged = Path(temp) / "wallet"
                keys.create(staged, secret=secret)
                journal = staged / relative
                journal.parent.mkdir(parents=True, mode=0o700)
                keys.replace_private(journal, original)
                if source.read_bytes() != original:
                    raise ValueError("The source changed during import. Stop its wallet and retry.")
                staged.rename(dest)
    return {"address": address, "bounties": len(jobs), "pending": state.get("pending", {}).get("id")}
