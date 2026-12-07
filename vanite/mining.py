"""Mine blocks and search locally selected bounty or personal address patterns."""
from dataclasses import dataclass, replace
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import queue
import secrets
import subprocess
import threading
import time
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.asymmetric import ec
from .protocol import unhex
from . import protocol as ref
from . import transport, sdk_tx
from .sdk_mining import SdkMiningNode


def validate_config(config):
    required = {"node_url", "worker", "recipient"}
    if type(config) is not dict or not required <= config.keys():
        raise ValueError("miner requires node_url, worker and recipient")
    for name in ("node_url", "worker", "output_dir", "spool_dir"):
        if name in config and (type(config[name]) is not str or not config[name]):
            raise ValueError(f"{name} must be nonempty text")
    unhex(config["recipient"], 20)
    if config.get("backend", "cpu") not in ("cpu", "gpu"):
        raise ValueError("backend must be cpu or gpu")
    if config.get("device") is not None and config.get("backend", "cpu") != "gpu":
        raise ValueError("device selection requires GPU backend")
    for name, default, minimum, maximum in (("lanes", 4096, 1, 4194304),
            ("batch_count", 256, 1, 16777216), ("max_batch_count", 16777216, 1, 16777216)):
        value = config.get(name, default)
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError(f"invalid {name}")
    endpoint = urlsplit(config["node_url"])
    if endpoint.scheme not in ("http", "https") or not endpoint.hostname:
        raise ValueError("invalid node endpoint")
    unhex(config["public_chain_id"], 32)
    transport.public_origin(config["node_url"])
    vanity = config.get("vanity", {"mode": "off"})
    if type(vanity) is not dict:
        raise ValueError("vanity configuration must be an object")
    if vanity.get("mode", "off") not in ("off", "local"):
        raise ValueError("invalid vanity mode")
    if vanity.get("mode") == "local":
        if "public_request" not in vanity:
            raise ValueError("local vanity mode requires a public request")
        patterns = vanity.get("patterns", [])
        if type(patterns) is not list or not 1 <= len(patterns) <= 64:
            raise ValueError("local vanity mode requires 1..64 patterns")
        for pattern in patterns:
            ref.mask_match(bytes(20), pattern)
    return config


def read_public_request(path):
    path = Path(path)
    if path.name.lower() == "buyer-key.json":
        raise ValueError("miner must receive public-request.json, never buyer-key.json")
    with path.open("rb") as stream:
        raw = stream.read(4097)
    if len(raw) > 4096:
        raise ValueError("public request too large")
    request = transport.decode(raw)
    if (type(request) is not dict or set(request) - {"disposable", "public_key", "key_generation", "purpose", "mask"}
            or request.get("disposable") is not True or request.get("purpose") != "direct-v3"):
        raise ValueError("expected public disposable buyer request")
    public = unhex(request["public_key"], 33)
    ref.decode(public)
    ref.mask_match(bytes(20), request.get("mask"))
    return {"public_key": public.hex(), "disposable": True, "mask": request["mask"]}


def _generator_multiple(scalar):
    """OpenSSL multiplication for CPU verification; zero represents infinity."""
    if scalar == 0:
        return None
    point = ec.derive_private_key(scalar, ec.SECP256K1()).public_key().public_numbers()
    return point.x, point.y


@dataclass(frozen=True)
class _BuyerStream:
    public_point: tuple
    blind: int
    base: bytes

    @classmethod
    def create(cls, public_key):
        public_point = ref.decode(bytes.fromhex(public_key))
        while True:
            blind = secrets.randbelow(ref.N - 1) + 1
            base = ref.add(public_point, _generator_multiple(blind))
            if base is not None:
                return cls(public_point, blind, ref.encode(base))


def _atomic_json(path, value):
    from .keys import replace_private
    replace_private(path, transport.canonical(value) + b"\n")


@contextmanager
def output_lock(output):
    """OS-released lock: a killed miner can restart without stale lock cleanup."""
    path = Path(output) / "miner.lock"
    with path.open("a+b") as stream:
        stream.seek(0, os.SEEK_END)
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError("another miner owns this output directory") from exc
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


class Worker:
    """One bounded pipe message in flight, with deadline and deterministic cleanup."""
    def __init__(self, config, output_dir):
        command = [str(Path(config["worker"]).resolve()), "worker", "--backend", config.get("backend", "cpu")]
        if config.get("device") is not None:
            command += ["--device", str(config["device"])]
        if config.get("lanes") is not None:
            command += ["--lanes", str(config["lanes"])]
        self.log = (Path(output_dir) / "worker.stderr.log").open("ab")
        self.lines = queue.Queue(maxsize=2)
        try:
            self.proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=self.log, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except BaseException:
            self.log.close()
            raise
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        try:
            ready = self._receive(90)
            self.metadata = ready["ready"]
            if type(self.metadata) is not dict:
                raise ValueError("worker ready metadata must be an object")
            if self.metadata.get("worker_protocol") != "Vanite/worker-v1":
                raise ValueError("incompatible mining worker")
            maximum = self.metadata.get("max_batch")
            if type(maximum) is not int or not 1 <= maximum <= 16777216:
                raise ValueError("invalid worker batch limit")
        except BaseException:
            self.close()
            raise

    def _read(self):
        try:
            while True:
                line = self.proc.stdout.readline(65537)
                if not line:
                    self.lines.put(RuntimeError("worker exited before response"))
                    return
                if len(line) > 65536 or not line.endswith(b"\n"):
                    self.lines.put(ValueError("oversized or unterminated worker response"))
                    return
                self.lines.put(transport.decode(line))
        except BaseException as exc:
            self.lines.put(exc)

    def _receive(self, timeout):
        try:
            response = self.lines.get(timeout=timeout)
        except queue.Empty as exc:
            raise TimeoutError("mining worker response timed out") from exc
        if isinstance(response, BaseException):
            raise response
        if type(response) is not dict:
            raise ValueError("invalid mining worker response")
        if "error" in response:
            raise RuntimeError(response["error"])
        return response

    def batch(self, template, start, count, patterns):
        value = {"preheader": template.preheader.hex(), "start": start, "count": count,
                 "patterns": patterns, "capture": bool(patterns)}
        self.proc.stdin.write(transport.canonical(value) + b"\n")
        self.proc.stdin.flush()
        return self._receive(90)["batch"]

    def close(self):
        if self.proc.poll() is None:
            try:
                self.proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=2)
        self.proc.stdout.close()
        self.log.close()


def _verified_offsets(template, start, count, patterns, batch, buyer_stream=None):
    """Independently verify worker results and return the offsets for the checked addresses."""
    if (type(batch) is not dict or batch.get("start") != start or batch.get("count") != count
            or batch.get("record_overflow") != 0):
        raise ValueError("worker returned inconsistent assignment or capture overflow")
    if type(batch.get("witnesses")) is not list or len(batch["witnesses"]) > 256:
        raise ValueError("worker returned invalid witness list")
    finite, invalid, networks = (batch.get(name) for name in ("finite", "invalid", "network_hits"))
    if (any(type(value) is not int for value in (finite, invalid, networks))
            or finite < 0 or invalid < 0 or finite + invalid != count or not 0 <= networks <= finite
            or type(batch.get("mask_hits")) is not list or len(batch["mask_hits"]) != len(patterns)
            or any(type(value) is not int or not 0 <= value <= finite for value in batch["mask_hits"])):
        raise ValueError("worker returned impossible candidate counts")
    header = template.header()
    proof = batch.get("block")
    if proof is not None:
        if type(proof) is not dict:
            raise ValueError("worker proof must be an object")
        counter = proof.get("counter")
        if type(counter) is not int or not start <= counter < start + count:
            raise ValueError("worker proof outside assigned range")
        if proof.get("preheader") != template.preheader.hex():
            raise ValueError("worker proof belongs to another template")
        ref.verify(header, counter, expected_target=header.target,
                   claimed_address=unhex(proof["address"], 20))
    seen = set()
    verified_hits = [0] * len(patterns)
    offsets = []
    if batch["witnesses"]:
        _, scalar = ref.challenge(header)
        if buyer_stream is None:
            public_base = ref.decode(header.base)
        else:
            if header.base != buyer_stream.base:
                raise ValueError("vanity witnesses belong to another buyer stream")
            # The committed base is buyer + blind*G. Deriving from the buyer
            # directly checks the exact offset that will be saved in the receipt.
            public_base = buyer_stream.public_point
            scalar += buyer_stream.blind
    for witness in batch["witnesses"]:
        if type(witness) is not dict:
            raise ValueError("worker witness must be an object")
        counter, mask = witness.get("counter"), witness.get("mask")
        if (type(counter) is not int or not start <= counter < start + count
                or type(mask) is not int or not 0 <= mask < len(patterns)
                or (counter, mask) in seen):
            raise ValueError("worker vanity witness outside assignment or duplicated")
        seen.add((counter, mask))
        offset = (scalar + counter) % ref.N
        point = ref.add(public_base, _generator_multiple(offset))
        address = ref.address(point)
        if address != unhex(witness["address"], 20) or not ref.mask_match(address, patterns[mask]):
            raise ValueError("fabricated worker vanity witness")
        verified_hits[mask] += 1
        offsets.append(offset)
    if verified_hits != batch["mask_hits"]:
        raise ValueError("worker omitted a reported vanity match")
    return offsets


def validate_batch(template, start, count, patterns, batch):
    _verified_offsets(template, start, count, patterns, batch)
    return batch


def receipt_path(output, buyer):
    name = sha256(bytes.fromhex(buyer["public_key"])).hexdigest()
    return output / f"receipt-{name}.json"


def _save_receipt(output, buyer, template, mask, witness, offset):
    receipt = {"disposable": True, "buyer_point": buyer["public_key"], "preheader": template.preheader.hex(),
               "counter": witness["counter"], "offset": f"{offset:064x}", "address": witness["address"].lower(),
               "pattern": mask}
    path = receipt_path(output, buyer)
    # The output directory is leased by this miner. Restarts retain the original delivery.
    if not path.exists():
        _atomic_json(path, receipt)
        return [(path, receipt)]
    return []


def _run_locked(config, *, stop_event=None, max_batches=None, max_blocks=None, worker_factory=Worker,
                request_fn=None, logger=None, search_target=None, bounty_market=None):
    """Run until interruption or the requested batch or block limit."""
    validate_config(config)
    if max_batches is not None and (type(max_batches) is not int or max_batches < 1):
        raise ValueError("max_batches must be positive")
    if max_blocks is not None and (type(max_blocks) is not int or max_blocks < 1):
        raise ValueError("block count must be positive")
    stop_event = stop_event or threading.Event()
    request_fn = request_fn or transport.request
    logger = logger or (lambda event: print(json.dumps(event), flush=True))
    output = Path(config.get("output_dir", "vanite-miner-output")).resolve()
    output.mkdir(parents=True, exist_ok=True)
    spool_directory = Path(config.get("spool_dir", output)).resolve()
    spool_directory.mkdir(parents=True, exist_ok=True)
    spool = spool_directory / "pending-sdk-block.json"
    public_chain_id = config["public_chain_id"]
    node = SdkMiningNode(config["node_url"], bytes.fromhex(public_chain_id), config["recipient"], request_fn)
    vanity = config.get("vanity", {"mode": "off"})
    mode = vanity.get("mode", "off")
    buyer = read_public_request(vanity["public_request"]) if mode == "local" else None
    patterns = vanity.get("patterns", []) if buyer else []
    buyer_stream = _BuyerStream.create(buyer["public_key"]) if buyer else None
    if buyer and patterns != [buyer["mask"]]:
        raise ValueError("The miner pattern differs from the owner's approved request.")
    personal_buyer, personal_patterns = buyer, patterns
    personal_wallet = Path(config["personal_wallet"]) if config.get("personal_wallet") else None
    active_bounty = None
    check_bounty_at = 0
    stats = {"batches": 0, "blocks_accepted": 0, "candidates": 0,
             "vanity_deliveries": 0, "worker_restarts": 0, "errors": 0}
    worker = None
    previous = None
    template = None
    refresh_at = 0
    poll_seconds = 0.5
    lane_width = config.get("lanes", 1) if config.get("backend") == "gpu" else 1
    next_counter = 0
    nonce = secrets.randbits(128)
    backoff = 1
    count = config.get("batch_count", 256)
    finder = None
    try:
        while (not stop_event.is_set() and (max_batches is None or stats["batches"] < max_batches)
               and (max_blocks is None or stats["blocks_accepted"] < max_blocks)):
            try:
                if spool.exists():
                    template = None
                    pending = node.parse(transport.decode(spool.read_bytes()))
                    if public_chain_id and pending.header().chain_id.hex() != public_chain_id:
                        raise ValueError("pending block belongs to a different network")
                    accepted = node.submit(pending)
                    spool.unlink()
                    if accepted:
                        stats["blocks_accepted"] += 1
                        if max_blocks is not None and stats["blocks_accepted"] >= max_blocks:
                            break
                if worker is None:
                    worker = worker_factory(config, output)
                    logger({"event": "worker_ready", "metadata": worker.metadata})
                if search_target is not None:
                    selected = search_target.get()
                    if selected and (selected != active_bounty or time.monotonic() >= check_bounty_at):
                        head = node.tip()
                        record = bounty_market.node.rpc("vanity_bounty", selected.ident, head["hash"])
                        if not selected.still_open(record, head["height"]):
                            search_target.finish(selected)
                            logger({"event": "bounty_unavailable", "id": selected.ident})
                            selected = None
                        check_bounty_at = time.monotonic() + 3
                    if selected != active_bounty:
                        active_bounty = selected
                        if selected and finder is None:
                            from . import settings
                            finder = bytes.fromhex(settings.local_wallet(bounty_market.directory)[0])
                        buyer = {"public_key": selected.buyer} if selected else personal_buyer
                        patterns = [selected.mask] if selected else personal_patterns
                        buyer_stream = _BuyerStream.create(buyer["public_key"]) if buyer else None
                        template = previous = None
                        next_counter, nonce = 0, secrets.randbits(128)
                        logger({"event": "search_changed", "id": selected.ident if selected else None})
                if next_counter >= 1 << 64:
                    if active_bounty:
                        buyer_stream = _BuyerStream.create(buyer["public_key"])
                    nonce = secrets.randbits(128)
                    previous = template = None
                    next_counter = 0
                if template is None or time.monotonic() >= refresh_at:
                    base = buyer_stream.base.hex() if buyer_stream else None
                    if active_bounty:
                        nonce = int.from_bytes(sdk_tx.work_tag(node.chain_id, bytes.fromhex(active_bounty.ident[2:]),
                                                               finder, buyer_stream.base), "big")
                    template = node.template(base, nonce)
                    if previous is not None and template.preheader != previous:
                        if not active_bounty:
                            nonce = secrets.randbits(128)
                            template = node.template(base, nonce)
                        next_counter = 0
                    previous = template.preheader
                    refresh_at = time.monotonic() + poll_seconds
                    batch_limit = min(worker.metadata["max_batch"], config.get("max_batch_count", 16777216))
                    if active_bounty:
                        batch_limit = min(worker.metadata["max_batch"], 8 * 16 ** len(active_bounty.pattern))
                    if poll_seconds and lane_width > 1:
                        # Return wins promptly on easy chains, while retaining at least one GPU row.
                        expected_work = (1 << 160) // (template.header().target + 1)
                        batch_limit = min(batch_limit, max(lane_width, expected_work // 4))
                count = min(count, batch_limit, (1 << 64) - next_counter)
                if template.header().timestamp > time.time() + 1:
                    stop_event.wait(0.5)
                    continue
                if count >= lane_width:
                    count -= count % lane_width
                while True:
                    started = time.monotonic()
                    try:
                        batch = worker.batch(template, next_counter, count, patterns)
                        break
                    except RuntimeError as exc:
                        if "capture overflow" not in str(exc) or count <= 1:
                            raise
                        # Replay the same template and starting counter at a smaller size.
                        count = max(1, count // 2)
                        logger({"event": "capture_retry", "batch_count": count})
                        if stop_event.is_set():
                            return stats
                elapsed = max(time.monotonic() - started, 0.001)
                offsets = _verified_offsets(template, next_counter, count, patterns, batch, buyer_stream)
                next_counter += count
                stats["batches"] += 1
                stats["candidates"] += batch.get("finite", count)
                saved = ()
                if active_bounty and offsets:
                    for witness, offset in zip(batch["witnesses"], offsets, strict=True):
                        if offset:
                            queued = bounty_market.save_match(active_bounty, offset, witness["address"], template.preheader,
                                                              witness["counter"], auto_claim=search_target.auto_claim.is_set())
                            search_target.finish(active_bounty)
                            logger({"event": "bounty_match", "id": active_bounty.ident, "address": witness["address"],
                                    "auto_claim": queued})
                            break
                elif offsets:
                    for witness, offset in zip(batch["witnesses"], offsets, strict=True):
                        if offset:
                            saved = _save_receipt(output, buyer, template, buyer["mask"], witness, offset)
                            personal_buyer, personal_patterns = None, []
                            buyer, patterns, buyer_stream = None, [], None
                            break
                for receipt_path, receipt in saved:
                    if personal_wallet:
                        from .keys import personal_request, seal_personal_receipt
                        key_file = personal_wallet / "requests" / receipt["buyer_point"] / "buyer-key.json"
                        seal_personal_receipt(key_file, receipt_path)
                        _, buyer = personal_request(personal_wallet, receipt["pattern"])
                        patterns = [buyer["mask"]]
                        personal_buyer, personal_patterns = buyer, patterns
                        buyer_stream = _BuyerStream.create(buyer["public_key"])
                        previous, next_counter, nonce, refresh_at = None, 0, secrets.randbits(128), 0
                    if mode == "local":
                        logger({"event": "vanity_match", "address": receipt["address"], "pattern": receipt["pattern"],
                                "receipt": str(receipt_path)})
                    stats["vanity_deliveries"] += 1
                if batch["block"] is not None:
                    mined = replace(template, counter=batch["block"]["counter"])
                    template = None
                    _atomic_json(spool, mined.json())
                    accepted = node.submit(mined)
                    spool.unlink()
                    if accepted:
                        stats["blocks_accepted"] += 1
                # Bound work latency and capture density; ramp at most 2x per batch.
                target_seconds = poll_seconds / 2 if poll_seconds else 1
                throughput_count = min(count * 2, max(lane_width, int(count * target_seconds / elapsed)))
                witness_count = len(batch["witnesses"])
                capture_count = max(1, int(count * 128 / witness_count)) if witness_count else worker.metadata["max_batch"]
                count = min(throughput_count, capture_count, batch_limit)
                backoff = 1
                logger({"event": "mining_batch", **stats, "seconds": elapsed, "next_batch_count": count})
            except (OSError, ValueError, RuntimeError, TimeoutError, KeyError) as exc:
                stats["errors"] += 1
                logger({"event": "mining_retry", "error": str(exc), "retry_seconds": backoff})
                if worker is not None:
                    worker.close()
                    worker = None
                    stats["worker_restarts"] += 1
                # Fresh commitment makes uncertain worker ranges safe to abandon.
                template = None
                previous, next_counter, nonce = None, 0, secrets.randbits(128)
                if stop_event.wait(backoff):
                    break
                backoff = min(30, backoff * 2)
    finally:
        if worker is not None:
            worker.close()
    return stats


def run(config, *, stop_event=None, max_batches=None, max_blocks=None, worker_factory=Worker, request_fn=None,
        logger=None, search_target=None, bounty_market=None):
    """Exclusive-output miner; independent miners need separate output directories."""
    validate_config(config)
    if search_target is not None and bounty_market is None:
        raise ValueError("A bounty search needs its SDK marketplace")
    output = Path(config.get("output_dir", "vanite-miner-output")).resolve()
    output.mkdir(parents=True, exist_ok=True)
    with output_lock(output):
        spool = Path(config.get("spool_dir", output)).resolve()
        spool.mkdir(parents=True, exist_ok=True)
        if spool.resolve() != output.resolve():
            with output_lock(spool):
                return _run_locked(config, stop_event=stop_event, max_batches=max_batches, max_blocks=max_blocks,
                    worker_factory=worker_factory, request_fn=request_fn, logger=logger,
                    search_target=search_target, bounty_market=bounty_market)
        return _run_locked(config, stop_event=stop_event, max_batches=max_batches, max_blocks=max_blocks,
            worker_factory=worker_factory, request_fn=request_fn, logger=logger,
            search_target=search_target, bounty_market=bounty_market)
