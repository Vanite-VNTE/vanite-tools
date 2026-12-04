"""Read block records and native testnet transfers and bounty envelopes."""
from . import sdk_tx
from .sdk_mining import V3_NETWORK, _read_compact

GENESIS_TIME = V3_NETWORK.genesis_time


def decode_block(block_hash, block, *, chain_id=V3_NETWORK.chain_id, outcomes=None):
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
    results = {i: (ok, fee) for i, ok, fee in (outcomes or ())}
    return row, [decode_tx(height, i, encoded, chain_id=chain_id, outcome=results[i])
                 for i, encoded in enumerate(block["extrinsics"])]


def decode_tx(height, position, encoded, *, chain_id=V3_NETWORK.chain_id, outcome=None):
    raw = bytes.fromhex(encoded.removeprefix("0x"))
    tx_hash = "0x" + sdk_tx.digest(raw).hex()
    base = (height, position, tx_hash)
    try:
        sender, nonce, _, tag, body = sdk_tx.decode(encoded)
    except (ValueError, IndexError):
        return base + (None, "Extrinsic", None, None, None, None, None, None, None, None)
    kinds = ("Transfer", "Open bounty", "Claim bounty", "Refund bounty")
    if tag >= len(kinds):
        return base + (None, "Extrinsic", None, None, None, None, None, None, None, None)
    recipient = amount = bounty = pattern = lifetime = None
    kind = kinds[tag]
    if tag == 0:
        recipient = "0x" + body[:20].hex()
        amount = str(int.from_bytes(body[20:28], "little"))
    elif tag == 1:
        size, start = _read_compact(body, 34)
        pattern = body[start:start+size].decode("ascii")
        amount = str(int.from_bytes(body[-12:-4], "little"))
        lifetime = int.from_bytes(body[-4:], "little")
        bounty = sdk_tx.bounty_id(chain_id, sender, body, nonce)
    else:
        bounty = "0x" + body[:32].hex()
    fee = None
    if outcome is not None:
        success, fee = outcome
        fee = str(fee)
        if not success:
            kind = "Failed " + kind
            recipient = amount = bounty = pattern = lifetime = None
    alias = bounty if tag == 1 and bounty else tx_hash
    return base + (alias, kind, "0x"+sender.hex(), recipient, amount, fee, str(nonce), bounty, pattern, lifetime)
