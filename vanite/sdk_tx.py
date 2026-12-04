"""SCALE signed extrinsics for the pinned Vanite v3 runtime."""
from hashlib import blake2b, sha256

from . import protocol
from .sdk_mining import _compact, _read_compact

SPEC_VERSION = TX_VERSION = 3
ERA_PERIOD = 64


def digest(data):
    return blake2b(data, digest_size=32).digest()


def local_sign(op, key, **args):
    """Sign with the local libsecp256k1 implementation used by Vanite wallets."""
    from coincurve import PrivateKey
    secret = PrivateKey(bytes.fromhex(key))
    if op == "public":
        public = secret.public_key.format()
        return {"public": public.hex(), "address": "0x" + protocol.address(protocol.decode(public)).hex()}
    if op == "sign":
        return secret.sign_recoverable(digest(bytes.fromhex(args["payload"])), hasher=None).hex()
    raise ValueError("Unknown wallet signing operation.")


def bounty_id(genesis, sender, terms, nonce):
    data = b"Vanite/v3/bounty\0" + genesis + sender + terms + nonce.to_bytes(8, "little")
    return "0x" + digest(data).hex()


def work_tag(genesis, ident, finder, base):
    return sha256(b"Vanite/v3/finder-work\0" + genesis + ident + finder + base).digest()[:16]


def sign(call, key, sender, genesis, head, nonce, signer):
    # For a 64-block era, the SDK encodes the current height modulo 64 with unit quantization.
    era = (5 | ((head["height"] % ERA_PERIOD) << 4)).to_bytes(2, "little")
    extra = era + _compact(nonce) + _compact(0)
    implicit = SPEC_VERSION.to_bytes(4, "little") + TX_VERSION.to_bytes(4, "little") + genesis + bytes.fromhex(head["hash"][2:])
    payload = call + extra + implicit
    message = digest(payload) if len(payload) > 256 else payload
    signature = bytes.fromhex(signer("sign", key, payload=message.hex()))
    body = b"\x84" + sender + protocol.fixed(signature, 65) + extra + call
    return "0x" + (_compact(len(body)) + body).hex()


def decode(encoded):
    raw = bytes.fromhex(encoded.removeprefix("0x"))
    length, start = _read_compact(raw, 0)
    if length != len(raw) - start or raw[start:start+1] != b"\x84":
        raise ValueError("Expected a signed SDK v4 extrinsic.")
    sender = raw[start+1:start+21]
    era_at = start + 86
    pos = era_at + (1 if raw[era_at:era_at+1] == b"\x00" else 2)
    nonce, pos = _read_compact(raw, pos)
    tip, pos = _read_compact(raw, pos)
    if raw[pos:pos+1] != b"\x02" or len(raw) < pos+2:
        raise ValueError("Unknown v3 pallet call.")
    return sender, nonce, tip, raw[pos+1], raw[pos+2:]
