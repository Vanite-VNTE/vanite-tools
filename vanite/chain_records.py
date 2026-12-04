"""Read block records and native testnet transfers and bounty envelopes."""
import hashlib

from . import protocol
from .sdk_mining import PUBLIC_V2, _read_compact

GENESIS_TIME = 1796249768


def decode_block(block_hash, block, *, chain_id=PUBLIC_V2.chain_id):
    header = block["header"]
    height = int(header["number"], 16)
    stamp, miner = GENESIS_TIME, None
    if height:
        job, = [bytes.fromhex(s[2:]) for s in header["digest"]["logs"] if s.startswith("0x06706f775f")]
        size, start = _read_compact(job, 5)
        if size != 77 or len(job) != start + size:
            raise ValueError("Invalid Vanite work digest")
        stamp = int.from_bytes(job[start:start + 8], "little")
        miner = "0x" + job[start + 8:start + 28].hex()
    row = (height, block_hash, header["parentHash"], stamp, miner, header["stateRoot"],
           header["extrinsicsRoot"], len(block["extrinsics"]))
    return row, [decode_tx(height, i, encoded, chain_id=chain_id) for i, encoded in enumerate(block["extrinsics"])]


def decode_tx(height, position, encoded, *, chain_id=PUBLIC_V2.chain_id):
    raw = bytes.fromhex(encoded.removeprefix("0x"))
    tx_hash = "0x" + hashlib.blake2b(raw, digest_size=32).hexdigest()
    base = (height, position, tx_hash)
    unknown = base + (None, "Extrinsic", None, None, None, None, None, None, None, None)
    size, pos = _read_compact(raw, 0)
    if size != len(raw) - pos or raw[pos:pos + 4] != b"\x45\x00\x02\x00":
        return unknown
    size, pos = _read_compact(raw, pos + 4)
    wire = raw[pos:]
    if len(wire) != size:
        return unknown
    if wire.startswith(protocol.TRANSFER_DOMAIN + chain_id):
        pos = len(protocol.TRANSFER_DOMAIN) + 32
        tag = 0
    elif wire.startswith(protocol.BOUNTY_TRANSACTION_DOMAIN + chain_id):
        pos = len(protocol.BOUNTY_TRANSACTION_DOMAIN) + 32
        tag, pos = wire[pos], pos + 1
    else:
        return unknown
    if tag > 3:
        return unknown
    native_id = "0x" + hashlib.sha256(wire).hexdigest()
    sender = "0x" + protocol.address(protocol.decode(wire[pos:pos + 33])).hex()
    pos += 33
    recipient = amount = bounty = pattern = lifetime = None
    if tag == 0:
        recipient = "0x" + wire[pos:pos + 20].hex()
        amount = str(int.from_bytes(wire[pos + 20:pos + 28], "big"))
        pos += 28
    fee = str(int.from_bytes(wire[pos:pos + 8], "big"))
    nonce = str(int.from_bytes(wire[pos + 8:pos + 16], "big"))
    pos += 16
    if tag == 1:
        length = int.from_bytes(wire[pos + 34:pos + 36], "big")
        pattern = wire[pos + 36:pos + 36 + length].decode("ascii")
        pos += 36 + length
        amount = str(int.from_bytes(wire[pos:pos + 8], "big"))
        lifetime = int.from_bytes(wire[pos + 8:pos + 12], "big")
        bounty = native_id
    elif tag in (2, 3):
        bounty = "0x" + wire[pos:pos + 32].hex()
    kind = ("Transfer", "Open bounty", "Reserve bounty", "Reveal bounty")[tag]
    return base + (native_id, kind, sender, recipient, amount, fee, nonce, bounty, pattern, lifetime)
