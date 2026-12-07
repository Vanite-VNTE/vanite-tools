"""Mining jobs and block acknowledgments for the VanityPoW SDK JSON-RPC."""
from dataclasses import dataclass
from hashlib import blake2b
import os
import time

from .protocol import unhex
from . import protocol as ref
from . import transport


@dataclass(frozen=True)
class SdkNetwork:
    chain_id: bytes
    default_rpc: str
    genesis_time: int = 0


PUBLIC_V2 = SdkNetwork(
    bytes.fromhex("695032bed18c99235e1f373a0621dadaebf0bbbcfc51e863dfbb26c58f50c290"),
    "http://127.0.0.1:9944",
    1796249768,
)
LOCAL_V3 = SdkNetwork(bytes.fromhex("0dbc02ba297bf231e33bb7bd4f37a89812d1f666536efa8f8efc90eff796e804"), "http://127.0.0.1:9946", 1796342400)
PUBLIC_V3 = SdkNetwork(bytes.fromhex("0d07c2c24eba3c6adebcfa2145a63edcf60dc0a573f5483560eeedcfacfe49d1"), "http://127.0.0.1:9946", 1796400000)


def selected_network(profile):
    if profile == "public-v3":
        return PUBLIC_V3
    if profile == "local-v3":
        return LOCAL_V3
    raise ValueError("VANITE_NETWORK must be public-v3 or local-v3.")


V3_NETWORK = selected_network(os.environ.get("VANITE_NETWORK", "public-v3"))

MAX_BLOCK = 1024 * 1024  # vanity_submitWork takes at most one MiB before hex encoding.


def rpc_hash(value):
    if not isinstance(value, str) or not value.startswith("0x"):
        raise ValueError("Expected a 0x-prefixed SDK block hash")
    return unhex(value[2:], 32)


def _compact(number):
    """SCALE compact unsigned integer as used by the SDK header and digest vector."""
    for mode, width in enumerate((1, 2, 4)):
        if number < 1 << (8 * width - 2):
            return ((number << 2) | mode).to_bytes(width, "little")
    width = (number.bit_length() + 7) // 8
    return bytes([((width - 4) << 2) | 3]) + number.to_bytes(width, "little")


def _read_compact(data, pos):
    if pos >= len(data):
        raise ValueError("Truncated SDK block header")
    first = data[pos]
    mode = first & 3
    width = (1 << mode) if mode < 3 else (first >> 2) + 5
    end = pos + width
    raw = data[pos:end]
    number = int.from_bytes(raw, "little") >> 2 if mode < 3 else int.from_bytes(raw[1:], "little")
    if len(raw) != width or _compact(number) != raw:
        raise ValueError("Invalid compact integer in the SDK block header")
    return number, end


def _header_for_seal(proposal, h):
    """Verify the unsealed SDK header and prepare its digest vector for one PoW seal."""
    prefix = h.parent + _compact(h.height)
    if not proposal.startswith(prefix):
        raise ValueError("SDK block and mining preheader have different parents or heights")
    digest_pos = len(prefix) + 64  # state root and extrinsics root
    count, first_item = _read_compact(proposal, digest_pos)
    pos = first_item
    job = h.timestamp.to_bytes(8, "little") + h.recipient + h.base + h.extra_nonce
    jobs = []
    for _ in range(count):
        if pos >= len(proposal):
            raise ValueError("Truncated SDK digest")
        start = pos
        kind = proposal[pos]
        pos += 1
        if kind == 8:  # RuntimeEnvironmentUpdated has no payload.
            continue
        if kind not in (0, 4, 6):  # Other, Consensus, PreRuntime. The proposal is unsealed.
            raise ValueError("Unexpected digest in the unsealed SDK block")
        engine = b"" if kind == 0 else proposal[pos:pos + 4]
        size, pos = _read_compact(proposal, pos + len(engine))
        pos += size
        if pos > len(proposal):
            raise ValueError("Truncated SDK digest payload")
        if kind == 6 and engine == b"pow_":
            jobs.append(proposal[start:pos])
    if (jobs != [b"\x06pow_" + _compact(len(job)) + job] or pos >= len(proposal)
            or blake2b(proposal[:pos], digest_size=32).digest() != h.tx_root):
        raise ValueError("SDK proposal does not commit to the requested mining job")
    return proposal[:digest_pos] + _compact(count + 1) + proposal[first_item:pos]


@dataclass(frozen=True)
class SdkWork:
    preheader: bytes
    proposal: bytes
    seal_prefix: bytes
    counter: int = 0

    @classmethod
    def parse(cls, data):
        preheader = unhex(data["preheader"], 205)
        header = ref.Header.parse(preheader)
        wire = data["block"]
        if not isinstance(wire, str) or len(wire) > 2 * MAX_BLOCK:
            raise ValueError("Invalid SDK block size")
        proposal = unhex(wire)
        counter = data.get("counter", 0)
        ref.uint(counter, 64)
        return cls(preheader, proposal, _header_for_seal(proposal, header), counter)

    def header(self):
        return ref.Header.parse(self.preheader)

    def json(self):
        return {"preheader": self.preheader.hex(), "block": self.proposal.hex(), "counter": self.counter}

    @property
    def identifier(self):
        # DigestItem::Seal("pow_", SCALE-encoded u64 in an eight-byte vector).
        seal = b"\x05pow_\x20" + self.counter.to_bytes(8, "little")
        return "0x" + blake2b(self.seal_prefix + seal, digest_size=32).hexdigest()


class ChainNotReady(ValueError):
    """A fresh chain view or more confirmations are needed to proceed."""


class SdkMiningNode:
    parse = staticmethod(SdkWork.parse)
    retryable_rpc_codes = ()

    def __init__(self, url, chain_id, recipient="", request=None):
        self.url = url
        self.chain_id = chain_id
        self.recipient = recipient
        self.request = request or transport.request
        self.cached = None
        self.refresh_at = 0

    def rpc(self, method, *params):
        message = {"jsonrpc": "2.0", "id": 1, "method": method, "params": list(params)}
        reply = self.request(self.url, "/", message, timeout=8,
                             max_request=2 * MAX_BLOCK + 1024, max_response=2 * MAX_BLOCK + 4096)
        if reply.get("jsonrpc") != "2.0" or reply.get("id") != 1:
            raise ValueError("Expected a v2 JSON-RPC response. Check the node URL.")
        if "error" in reply:
            error = reply["error"]
            message = error.get("message", "") if isinstance(error, dict) else ""
            if isinstance(error, dict) and error.get("code") in self.retryable_rpc_codes:
                raise ConnectionError(f"{method} is temporarily unavailable. {str(message)[:180]}")
            raise ValueError(f"{method} was rejected. {str(message)[:180]}")
        if "result" not in reply:
            raise ValueError("Incomplete v2 JSON-RPC response")
        return reply["result"]

    def tip(self):
        tip = self.rpc("vanity_tip")
        if not isinstance(tip, dict) or rpc_hash(tip.get("genesis")) != self.chain_id:
            raise ValueError("This node is on a different network. Check the v3 RPC URL.")
        ref.uint(tip.get("height"), 64)
        rpc_hash(tip.get("hash"))
        return tip

    def ready(self):
        self.tip()
        if rpc_hash(self.rpc("chain_getBlockHash", 0)) != self.chain_id:
            raise ValueError("The node’s genesis does not match the selected testnet.")
        if self.rpc("system_health").get("isSyncing") is not False:
            raise ChainNotReady("The v3 node is syncing. Start mining when it has caught up.")

    def template(self, base, nonce):
        tip = self.tip()
        base = base or ref.encode(ref.G).hex()
        extra = nonce.to_bytes(16, "big").hex()
        key = (tip["hash"], base, extra)
        if self.cached and self.cached[0] == key and time.monotonic() < self.refresh_at:
            return self.cached[1]
        if self.rpc("system_health").get("isSyncing") is not False:
            raise ValueError("Waiting for the v3 node to finish syncing")
        job = self.rpc("vanity_getWork", {"parent": tip["hash"], "recipient": "0x" + self.recipient,
                                         "base": base, "extra": extra})
        work = SdkWork.parse(job)
        h = work.header()
        if (h.version != 1 or h.chain_id != self.chain_id or h.parent != rpc_hash(tip["hash"])
                or h.height != tip["height"] + 1 or h.recipient.hex() != self.recipient
                or h.base.hex() != base or h.extra_nonce.hex() != extra
                or h.target <= 0 or job.get("target") != str(h.target) or work.counter != 0):
            raise ValueError("The v3 mining job does not match the selected chain, reward or work request")
        self.cached = key, work
        self.refresh_at = time.monotonic() + 5
        return work

    def submit(self, work):
        h = work.header()
        if h.chain_id != self.chain_id or h.recipient.hex() != self.recipient:
            raise ValueError("Pending SDK work belongs to a different network or reward address")
        self.cached = None
        tip = self.tip()
        if tip["height"] < h.height - 1 or self.rpc("system_health").get("isSyncing") is not False:
            raise RuntimeError("Waiting for the v3 node to synchronize the pending block’s parent")
        if rpc_hash(tip["hash"]) == h.parent:
            if self.rpc("vanity_submitWork", work.proposal.hex(), work.counter) != work.identifier:
                raise ValueError("The v3 node acknowledged a different block")
        # This also resolves a lost RPC acknowledgment after a restart. A competing
        # canonical block retires the stale proof without counting a reward.
        return self.rpc("chain_getBlockHash", h.height) == work.identifier
