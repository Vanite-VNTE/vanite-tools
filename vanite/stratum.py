"""Vanite/1 pool sessions for the reference CPU and OpenCL worker."""
from contextlib import ExitStack, contextmanager
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
import re
import select
import socket
import ssl
import time
from urllib.parse import urlsplit

from . import mining, protocol, transport
from .public_rpc import PublicWalletNode


ENDPOINTS = {"tcp": "stratum+tcp://pool.vanite.org:3333", "tls": "stratum+tls://pool.vanite.org:3443",
             "search": "stratum+tls://pool.vanite.org:3444"}


def endpoint(value, mode=None):
    if not isinstance(value, str) or len(value) > 512 or not value.isascii() or any(
            ord(c) <= 32 or ord(c) == 127 or c == "\\" for c in value):
        raise ValueError("Enter a Stratum pool URL with a hostname and port.")
    uri = urlsplit(value)
    if (uri.scheme not in ("stratum+tcp", "stratum+tls") or not uri.hostname or not uri.port
            or uri.username is not None or uri.password is not None or uri.path not in ("", "/")
            or uri.query or uri.fragment):
        raise ValueError("Enter stratum+tcp://host:port or stratum+tls://host:port.")
    if mode == "search" and uri.scheme != "stratum+tls":
        raise ValueError("Custom pool jobs require a stratum+tls:// endpoint.")
    if mode and mode != "search" and uri.scheme != "stratum+" + mode:
        raise ValueError("The pool URL must use the selected transport.")
    return f"{uri.scheme}://{uri.netloc.lower()}"


@dataclass(frozen=True)
class Job:
    ident: str
    preheader: bytes
    puzzle: protocol.Header
    zeros: int

    def header(self):
        return self.puzzle

    @classmethod
    def parse(cls, params, chain, difficulty):
        if not isinstance(params, list) or len(params) != 4:
            raise ValueError("Invalid Stratum job parameters")
        ident, raw, target, clean = params
        preheader = protocol.unhex(raw, 205)
        puzzle = protocol.Header.parse(preheader)
        commitment, _ = protocol.challenge(puzzle)
        share_target = int.from_bytes(protocol.unhex(target, 20), "big")
        zeros = len(target) - len(target.lstrip("0"))
        if (puzzle.version != 1 or puzzle.chain_id != chain or ident != commitment.hex()
                or type(clean) is not bool or puzzle.target > share_target or zeros > 10
                or target != "0" * zeros + "f" * (40 - zeros)
                or (difficulty is not None and difficulty != 16 ** zeros)):
            raise ValueError("Pool job has an invalid network, commitment or target")
        return cls(ident, preheader, puzzle, zeros)


class Stopped(Exception):
    """Stop requested while waiting for the pool."""


class Session:
    def __init__(self, sock, chain, stop, fields=None):
        self.sock, self.chain, self.stop = sock, chain, stop
        self.pending = bytearray()
        self.sequence = 0
        self.difficulty = None
        self.job = None
        self.valid_jobs = []
        self.last_job = time.monotonic()
        self.fields = fields

    def message(self, deadline=None):
        while True:
            if self.stop.is_set():
                raise Stopped()
            end = self.pending.find(b"\n")
            if end > 8192 or (end < 0 and len(self.pending) > 8192):
                raise ValueError("Oversized Stratum message")
            if end >= 0:
                raw = bytes(self.pending[:end])
                del self.pending[:end + 1]
                msg = transport.decode(raw)
                if not isinstance(msg, dict):
                    raise ValueError("Invalid Stratum message")
                return msg
            remaining = 0 if deadline is None else deadline - time.monotonic()
            if deadline is not None and remaining <= 0:
                raise TimeoutError("Pool response timed out")
            buffered = isinstance(self.sock, ssl.SSLSocket) and self.sock.pending()
            if not buffered and not select.select([self.sock], [], [], min(.25, remaining))[0]:
                if deadline is None:
                    return None
                continue
            try:
                data = self.sock.recv(8192)
            except socket.timeout:
                if deadline is None:
                    return None
                continue
            if not data:
                raise ConnectionError("Pool closed the connection")
            self.pending.extend(data)

    def notify(self, msg):
        params = msg.get("params")
        if msg.get("method") == "mining.set_difficulty":
            if not isinstance(params, list) or len(params) != 1 or type(params[0]) is not int or params[0] < 1:
                raise ValueError("Invalid Stratum difficulty")
            self.difficulty = params[0]
        elif msg.get("method") == "mining.notify":
            job = Job.parse(params, self.chain, self.difficulty)
            if self.fields is not None and (job.puzzle.base.hex(), job.puzzle.extra_nonce.hex()) != self.fields:
                raise ValueError("Pool job does not contain the selected search base and work tag.")
            if params[3]:
                self.valid_jobs.clear()
            if job.ident not in self.valid_jobs:
                self.valid_jobs = (self.valid_jobs + [job.ident])[-2:]
            self.job, self.last_job = job, time.monotonic()

    def request(self, method, params):
        self.sequence += 1
        self.sock.sendall(transport.canonical({"id": self.sequence, "method": method, "params": params}) + b"\n")
        deadline = time.monotonic() + 15
        while True:
            msg = self.message(deadline)
            if msg.get("method"):
                self.notify(msg)
            elif type(msg.get("id")) is int and msg["id"] == self.sequence:
                return msg
            else:
                raise ValueError("Unexpected Stratum response ID")

    def login(self, name):
        profile = ["vanite/1"] if self.fields is None else ["vanite/search/1", *self.fields]
        reply = self.request("mining.subscribe", profile)
        if reply.get("error") and "Pool busy" in str(reply["error"]):
            raise ConnectionError("Pool busy, retry")
        result = reply.get("result")
        if (reply.get("error") or not isinstance(result, list) or len(result) != 3
                or not isinstance(result[1], str) or not re.fullmatch("[0-9a-f]{6}", result[1])
                or type(result[2]) is not int or result[2] != 5):
            raise ValueError(f"Pool did not accept the {profile[0]} subscription. Check the selected port.")
        self.start = int(result[1], 16) << 40
        reply = self.request("mining.authorize", [name, "x"])
        if reply.get("error") or reply.get("result") is not True:
            raise ValueError("Pool rejected the payout address or worker name")
        self.wait_for_job()

    def wait_for_job(self):
        deadline = time.monotonic() + 30
        while self.job is None:
            self.notify(self.message(deadline))

    def select_search(self, fields):
        reply = self.request("mining.set_search", list(fields))
        if reply.get("result") is not True or reply.get("error"):
            raise ValueError("Pool declined the miner's selected search.")
        self.fields = fields
        self.valid_jobs.clear()
        self.job = None
        self.wait_for_job()

    def poll(self):
        for _ in range(32):
            msg = self.message()
            if msg is None:
                break
            self.notify(msg)
        if time.monotonic() - self.last_job > 120:
            raise TimeoutError("Pool stopped sending jobs")


@contextmanager
def connect(url, chain, stop, name, fields=None):
    uri = urlsplit(endpoint(url, "search" if fields is not None else None))
    with socket.create_connection((uri.hostname, uri.port), timeout=6) as raw:
        if uri.scheme == "stratum+tls":
            context = ssl.create_default_context()
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            sock = context.wrap_socket(raw, server_hostname=uri.hostname)
        else:
            sock = raw
        with sock:
            sock.settimeout(1)
            session = Session(sock, chain, stop, fields)
            session.login(name)
            yield session


def submit(session, name, job, counter, report, stats):
    while job.ident in session.valid_jobs:
        reply = session.request("mining.submit", [name, job.ident, f"{counter:016x}"])
        if reply.get("result") is True and not reply.get("error"):
            stats["shares_accepted"] += 1
            report({"event": "share_accepted", "job": job.ident, "counter": f"{counter:016x}"})
            return
        error = reply.get("error")
        if not isinstance(error, list) or len(error) < 2:
            raise ValueError("Invalid Stratum share acknowledgement")
        if error[0] == 20 and str(error[1]).lower().startswith("pool busy"):
            if session.stop.wait(.25):
                raise Stopped()
            session.poll()
            continue
        stats["shares_rejected"] += 1
        report({"event": "share_rejected", "code": error[0], "reason": str(error[1])[:160]})
        if error[0] in (24, 25):
            raise ConnectionError("Pool requested a fresh worker session")
        return


def mine(session, name, cfg, stats, report, search=None):
    cursors = {}
    count = cfg.get("batch_count", 256)
    gpu = cfg.get("backend") == "gpu"
    device_lanes = cfg.get("lanes", 4096) if gpu else 1
    worker = None
    lanes = 0
    with ExitStack() as workers:
        while not session.stop.is_set():
            if search:
                search.refresh(session.job.puzzle.height - 1)
                if search.fields != session.fields:
                    session.select_search(search.fields)
            session.poll()
            job = session.job
            batch_limit = min(cfg.get("max_batch_count", 1 << 24), 8 * 16 ** job.zeros)
            patterns = ["0" * job.zeros or "?"]
            if search and search.mask:
                patterns.append(search.mask)
                batch_limit = min(batch_limit, 8 * 16 ** (len(search.mask) - search.mask.count("?")))
            wanted_lanes = min(device_lanes, batch_limit)
            if lanes != wanted_lanes:
                # Easy shares may need a narrower GPU row to fit the witness buffer.
                workers.close()
                lanes = wanted_lanes
                worker = mining.Worker(dict(cfg, lanes=lanes) if gpu else cfg, Path(cfg["output_dir"]))
                workers.callback(worker.close)
                report({"event": "worker_ready", "metadata": worker.metadata})

            cursors = {ident: value for ident, value in cursors.items() if ident in session.valid_jobs}
            start = cursors.get(job.ident, session.start)
            remaining = session.start + (1 << 40) - start
            if remaining == 0:
                raise ConnectionError("Requesting a fresh pool counter range")
            count = min(max(lanes, count), batch_limit, worker.metadata["max_batch"], remaining)
            if count >= lanes:
                # A partial row discards the GPU's saved curve state between batches.
                count -= count % lanes
            began = time.monotonic()
            while True:
                try:
                    batch = worker.batch(job, start, count, patterns)
                    if not batch.get("record_overflow"):
                        break
                except RuntimeError as exc:
                    if "capture overflow" not in str(exc):
                        raise
                if count == 1:
                    raise ValueError("Worker overflowed a single counter")
                if session.stop.is_set():
                    raise Stopped()
                count = max(1, count // 2)
            offsets = mining._verified_offsets(job, start, count, patterns, batch, search.stream if search else None)
            for witness, offset in zip(batch["witnesses"], offsets, strict=True):
                if witness["mask"] == 1 and offset:
                    search.deliver(job, witness, offset)
                    stats["vanity_deliveries"] += 1
                    break
            elapsed = max(.001, time.monotonic() - began)
            cursors[job.ident] = start + count
            stats["candidates"] += batch["finite"]
            stats["batches"] += 1
            hits = [hit for hit in batch["witnesses"] if hit["mask"] == 0]
            if batch["block"]:
                hits.insert(0, batch["block"])
            session.poll()
            for counter in dict.fromkeys(hit["counter"] for hit in hits):
                submit(session, name, job, counter, report, stats)
            count = max(1, min(count * 2, int(count * .3 / elapsed), worker.metadata["max_batch"]))
            report({"event": "mining_batch", **stats})


def run(cfg, url, rig, stop, report, *, custom=False, search_target=None, bounty_market=None, bounty_node=None):
    name = "0x" + cfg["recipient"] + ("." + rig if rig else "")
    output = Path(cfg["output_dir"])
    output.mkdir(parents=True, exist_ok=True)
    stats = dict(batches=0, candidates=0, shares_accepted=0, shares_rejected=0, blocks_accepted=0, vanity_deliveries=0)
    delay = 1
    with ExitStack() as locks:
        locks.enter_context(mining.output_lock(output))
        spool = Path(cfg.get("spool_dir", output))
        if spool.resolve() != output.resolve():
            spool.mkdir(parents=True, exist_ok=True)
            locks.enter_context(mining.output_lock(spool))
        from .pool_search import PoolSearch
        executor = None
        if custom and bounty_market and (bounty_node or isinstance(bounty_market.node, PublicWalletNode)):
            executor = locks.enter_context(ThreadPoolExecutor(max_workers=1, thread_name_prefix="bounty-status"))
        search = PoolSearch(cfg, search_target, bounty_market, report, executor, bounty_node) if custom else None
        while not stop.is_set():
            try:
                if search:
                    search.refresh()
                with connect(url, bytes.fromhex(cfg["public_chain_id"]), stop, name,
                             search.fields if search else None) as session:
                    report({"event": "connected", "node": url, "recipient": cfg["recipient"], "worker": name})
                    before = stats["batches"]
                    try:
                        mine(session, name, cfg, stats, report, search)
                    finally:
                        if stats["batches"] > before:
                            delay = 1
            except Stopped:
                break
            except ssl.SSLCertVerificationError as exc:
                raise ValueError(f"TLS certificate verification failed for {url}: {exc.verify_message}") from exc
            except OSError as exc:
                if stop.is_set():
                    break
                report({"event": "mining_retry", "error": str(exc), "retry_seconds": delay})
                stop.wait(delay)
                delay = min(30, delay * 2)
    return stats
