from dataclasses import dataclass
from hashlib import sha256

P = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F
N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
G = (0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798,
     0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8)
MAX_TARGET = (1 << 160) - 1
MASK64 = (1 << 64) - 1
PREHEADER_DOMAIN = b"VanityPoW/v0.1/preheader\0"
BOUNTY_TRANSACTION_DOMAIN = b"VanityPoW/bounty-v1/transaction\0"
TRANSFER_DOMAIN = b"VanityPoW/labchain-v1/transaction\0"
SCALAR_DOMAIN = b"VanityPoW/v0.1/scalar\0"
RC = (0x1,0x8082,0x800000000000808A,0x8000000080008000,0x808B,
      0x80000001,0x8000000080008081,0x8000000000008009,0x8A,0x88,
      0x80008009,0x8000000A,0x8000808B,0x800000000000008B,
      0x8000000000008089,0x8000000000008003,0x8000000000008002,
      0x8000000000000080,0x800A,0x800000008000000A,0x8000000080008081,
      0x8000000000008080,0x80000001,0x8000000080008008)
ROT = (0,1,62,28,27,36,44,6,55,20,3,10,43,25,39,41,45,15,21,8,18,2,61,56,14)


def uint(value, bits):
    if type(value) is not int or not 0 <= value < 1 << bits:
        raise ValueError(f"expected uint{bits}")
    return value.to_bytes(bits // 8, "big")


def fixed(value, length):
    if type(value) is not bytes or len(value) != length:
        raise ValueError(f"expected {length} bytes")
    return value


def add(a, b):
    if a is None:
        return b
    if b is None:
        return a
    x, y = a
    u, v = b
    if x == u and (y + v) % P == 0:
        return None
    slope = ((3*x*x) * pow(2*y, -1, P) if a == b
             else (v-y) * pow(u-x, -1, P)) % P
    xx = (slope*slope-x-u) % P
    return xx, (slope*(x-xx)-y) % P


def multiply(k, point=G):
    k %= N
    out = None
    while k:
        if k & 1:
            out = add(out, point)
        point = add(point, point)
        k >>= 1
    return out


def encode(point, compressed=True):
    if point is None:
        raise ValueError("point at infinity")
    x, y = point
    return ((bytes([2 | (y & 1)]) + x.to_bytes(32, "big")) if compressed
            else b"\x04" + x.to_bytes(32, "big") + y.to_bytes(32, "big"))


def decode(raw):
    fixed(raw, 33)
    if raw[0] not in (2, 3):
        raise ValueError("noncanonical compressed point")
    x = int.from_bytes(raw[1:], "big")
    if x >= P:
        raise ValueError("noncanonical coordinate")
    y2 = (x*x*x+7) % P
    y = pow(y2, (P+1)//4, P)
    if y*y % P != y2:
        raise ValueError("point is off curve")
    if y & 1 != raw[0] & 1:
        y = P-y
    return x, y


def keccak256(data):
    """Legacy Keccak domain 0x01, rate 136; never hashlib.sha3_256."""
    data = bytearray(data)
    data.append(1)
    data.extend(bytes((-len(data)) % 136))
    data[-1] |= 0x80
    state = [0]*25
    def rol(v, n):
        return ((v << n) | (v >> ((64-n) % 64))) & MASK64
    for off in range(0, len(data), 136):
        for j in range(17):
            state[j] ^= int.from_bytes(data[off+8*j:off+8*j+8], "little")
        for rc in RC:
            c = [state[x]^state[x+5]^state[x+10]^state[x+15]^state[x+20] for x in range(5)]
            d = [c[(x-1)%5]^rol(c[(x+1)%5], 1) for x in range(5)]
            b = [0]*25
            for y in range(5):
                for x in range(5):
                    j = x+5*y
                    b[y+5*((2*x+3*y)%5)] = rol(state[j]^d[x], ROT[j])
            for y in range(5):
                for x in range(5):
                    state[x+5*y] = b[x+5*y]^((~b[(x+1)%5+5*y])&b[(x+2)%5+5*y])
            state[0] ^= rc
    return b"".join(v.to_bytes(8, "little") for v in state)[:32]


def address(point):
    return keccak256(encode(point, False)[1:])[-20:]


@dataclass(frozen=True)
class Header:
    version: int
    chain_id: bytes
    height: int
    parent: bytes
    tx_root: bytes
    timestamp: int
    recipient: bytes
    base: bytes
    extra_nonce: bytes
    target: int

    def serialize(self):
        decode(self.base)
        return (uint(self.version,32)+fixed(self.chain_id,32)+uint(self.height,64)
                +fixed(self.parent,32)+fixed(self.tx_root,32)+uint(self.timestamp,64)
                +fixed(self.recipient,20)+self.base+fixed(self.extra_nonce,16)
                +uint(self.target,160))

    @classmethod
    def parse(cls, raw):
        fixed(raw, 205)
        h = cls(int.from_bytes(raw[:4],"big"),raw[4:36],int.from_bytes(raw[36:44],"big"),
                raw[44:76],raw[76:108],int.from_bytes(raw[108:116],"big"),raw[116:136],
                raw[136:169],raw[169:185],int.from_bytes(raw[185:205],"big"))
        h.serialize()
        return h


def challenge(header):
    raw = header.serialize()
    commitment = sha256(PREHEADER_DOMAIN+raw).digest()
    scalar = 1+int.from_bytes(sha256(SCALAR_DOMAIN+commitment).digest(),"big")%(N-1)
    return commitment, scalar


def candidate(header, counter):
    uint(counter, 64)
    commitment, s = challenge(header)
    point = add(decode(header.base), multiply((s+counter)%N))
    return commitment, s, point, address(point)


def verify(header, counter, *, expected_target, expected_commitment=None,
           claimed_point=None, claimed_address=None):
    uint(expected_target, 160)
    if header.target != expected_target:
        raise ValueError("incorrect network target")
    c, s, q, a = candidate(header, counter)
    if expected_commitment is not None and c != expected_commitment:
        raise ValueError("inconsistent commitment")
    if claimed_point is not None and encode(q, False) != claimed_point:
        raise ValueError("fabricated public point")
    if claimed_address is not None and a != claimed_address:
        raise ValueError("fabricated address")
    if int.from_bytes(a, "big") > expected_target:
        raise ValueError("insufficient proof of work")
    return a


def mask_match(a, pattern):
    if not isinstance(pattern, str) or not 1 <= len(pattern) <= 40:
        raise ValueError("mask must contain 1..40 nibbles")
    if any(c not in "0123456789abcdefABCDEF?" for c in pattern):
        raise ValueError("invalid mask")
    text = fixed(a,20).hex()
    return all(c == "?" or c.lower() == text[j] for j,c in enumerate(pattern))




def unhex(value, length=None):
    if not isinstance(value, str) or len(value) % 2 or any(c not in "0123456789abcdefABCDEF" for c in value):
        raise ValueError("Invalid hexadecimal data")
    raw = bytes.fromhex(value)
    return raw if length is None else fixed(raw, length)
