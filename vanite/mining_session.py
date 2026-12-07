"""CPU and OpenCL session setup shared by the CLI and desktop miner."""
from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess

from . import mining, settings, stratum, transport
from .keys import private_directory
from . import keys
from .ownership import FileLease
from .bounty_market import BountyMarket
from .sdk_mining import SdkMiningNode
from .public_rpc import wallet_origin


def connection_arguments(parser):
    parser.add_argument("--wallet-rpc", type=wallet_origin, help="trusted wallet RPC, defaults to the public v3 service")
    parser.add_argument("--mode", choices=("solo", "tcp", "tls", "search"),
                        help="solo node RPC, ordinary TCP/TLS pool, or TLS pool with miner-selected searches")
    parser.add_argument("--pool", help="Stratum URL, defaults to the public pool for the selected transport")
    parser.add_argument("--rig", help="optional pool worker label")
    parser.add_argument("--backend", choices=("cpu", "gpu"))
    parser.add_argument("--device", help="OpenCL device index")
    parser.add_argument("--recipient", help="reward address, defaults to your local wallet")


def connection_overrides(args):
    values = {key: getattr(args, key) for key in ("rig", "backend", "device", "recipient", "wallet_rpc")
              if getattr(args, key) is not None}
    pool = stratum.endpoint(args.pool, args.mode) if args.pool else ""
    mode = args.mode or (pool.partition("://")[0].removeprefix("stratum+") if pool else None)
    if mode:
        values.update(mode=mode, pool=pool)
    if mode == "solo" and args.rig:
        raise ValueError("--rig is a pool worker label.")
    return values


@dataclass(frozen=True)
class Options:
    prefix: str = "c0ffee"
    node: str = ""
    backend: str = "gpu"
    device: str = "0"
    recipient: str = ""
    personal_search: bool = False
    public_request: str = ""
    match_kind: str = "prefix"
    mode: str = "solo"
    pool: str = ""
    rig: str = ""
    wallet_rpc: str = ""
    auto_claim: bool = False

    @property
    def mask(self):
        return self.prefix.rjust(40, "?") if self.match_kind == "suffix" else self.prefix

    def checked(self):
        text_fields = (self.prefix, self.node, self.backend, self.device, self.recipient, self.public_request,
                       self.match_kind, self.mode, self.pool, self.rig, self.wallet_rpc)
        if (type(self.personal_search) is not bool or type(self.auto_claim) is not bool
                or not all(isinstance(value, str) for value in text_fields)):
            raise ValueError("Invalid miner settings")
        if self.mode not in ("solo", *stratum.ENDPOINTS):
            raise ValueError("Choose Solo, Pool (TCP), Pool (TLS), or Pool + search (TLS).")
        pool = self.pool.strip()
        if self.mode != "solo":
            pool = stratum.endpoint(pool or stratum.ENDPOINTS[self.mode], self.mode)
        elif pool:
            pool = stratum.endpoint(pool)
        rig = self.rig.strip()
        if rig and not re.fullmatch("[A-Za-z0-9_-]{1,32}", rig):
            raise ValueError("Use 1–32 letters, digits, underscores or hyphens for the rig name.")
        if self.match_kind not in ("prefix", "suffix"):
            raise ValueError("Choose prefix or suffix for the vanity search.")
        search = self.mode in ("solo", "search") and self.personal_search
        prefix = self.prefix.strip().lower().removeprefix("0x")
        if search and not prefix:
            raise ValueError("Enter a vanity pattern or clear the search option.")
        if search and not re.fullmatch(r"[a-f0-9?]{1,40}", prefix):
            raise ValueError("Enter 1–40 hex digits. A ? matches any one digit.")
        node = self.node.strip()
        if node:
            node = transport.public_origin(node)
        backend = self.backend.lower()
        device = self.device.strip()
        if backend not in ("cpu", "gpu"):
            raise ValueError("Choose GPU or CPU")
        if backend == "gpu" and not re.fullmatch(r"[0-9]{1,5}", device):
            raise ValueError("Enter an OpenCL GPU index, starting at 0")
        recipient = self.recipient.strip().lower().removeprefix("0x")
        if self.recipient.strip() and not re.fullmatch(r"[0-9a-f]{40}", recipient):
            raise ValueError("The reward address must contain 40 hex digits")
        if self.mode != "solo" and recipient == "0" * 40:
            raise ValueError("Pool payouts require a nonzero receiving address.")
        request = str(Path(self.public_request).expanduser().resolve()) if self.public_request else ""
        return Options(prefix, node, backend, device, recipient, self.personal_search, request, self.match_kind,
                       self.mode, pool, rig, wallet_origin(self.wallet_rpc.strip()) if self.wallet_rpc.strip() else "",
                       self.auto_claim)


def gpu_work_sizes(device, prefix):
    # A full row lets the native worker carry its curve state into the next batch.
    # Its buffers use 156 bytes/lane, with the largest single buffer at 32 bytes/lane.
    fixed_digits = len(prefix) - prefix.count("?")
    batch_limit = min(1 << 24, 8 * 16 ** fixed_digits) if prefix else 1 << 24
    lane_limit = min(1 << 22, batch_limit, device["global_memory"] // (8 * 160),
                     device["max_allocation"] // 32)
    if lane_limit < 1:
        raise ValueError("The selected GPU has insufficient OpenCL memory")
    lanes = 1 << (lane_limit.bit_length() - 1)
    return {"lanes": lanes, "batch_count": min(4 * lanes, batch_limit), "max_batch_count": batch_limit}


def opencl_devices(worker):
    try:
        result = subprocess.run([str(worker), "list-devices"], capture_output=True, timeout=15,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=True)
        devices = transport.decode(result.stdout)["devices"]
    except (subprocess.SubprocessError, OSError, KeyError, ValueError) as exc:
        raise ValueError("Could not list OpenCL GPUs. Check the graphics driver or choose CPU.") from exc
    return devices


def run_session(network, directory, options, stop, report, search_target=None, *, bounty_node=None):
    options = options.checked()
    url = options.node or network.default_rpc
    if options.mode == "solo":
        SdkMiningNode(url, network.chain_id).ready()
    elif options.mode != "search" and search_target and search_target.get():
        raise ValueError("Bounty searches require Solo or Pool + search (TLS).")
    if stop.is_set():
        return
    cfg = settings.mining_config(network, directory, url, options.backend,
                               options.device if options.backend == "gpu" else None, options.recipient)
    if options.backend == "gpu":
        devices = opencl_devices(cfg["worker"])
        selected = next((item for item in devices if item["index"] == int(options.device)), None)
        if selected is None:
            raise ValueError("GPU index is outside the OpenCL device list. Choose an available index or CPU.")
        bounty = search_target.get() if search_target else None
        cfg.update(gpu_work_sizes(selected, options.mask if options.mode == "solo" and options.personal_search else ""))
        if bounty:
            initial = gpu_work_sizes(selected, bounty.mask)
            # Keep enough lanes for the configured mining mode when the bounty finishes.
            cfg["lanes"] = max(cfg["lanes"], initial["lanes"])
            cfg["batch_count"] = initial["batch_count"]
        if stop.is_set():
            return
    if options.mode in ("tcp", "tls"):
        return stratum.run(cfg, options.pool, options.rig, stop, report)
    if options.personal_search:
        chain = directory / network.chain_id.hex()
        if options.public_request:
            request = options.public_request
            receipts = chain / "friend-receipts"
            with FileLease(chain / "friend-receipts-init", wait=15, busy_message="Another miner is setting up receipts."):
                if not receipts.is_dir():
                    private_directory(receipts)
        else:
            root = chain / "vanity" / "wallet"
            folder, _ = keys.personal_request(root, options.mask)
            request = str(folder / "public-request.json")
            cfg["personal_wallet"] = str(root)
            receipts = root / "receipts"
        if mining.read_public_request(request)["mask"] != options.mask:
            raise ValueError("The miner pattern differs from the owner's approved request.")
        cfg.update(spool_dir=cfg["output_dir"], output_dir=str(receipts),
                   vanity={"mode": "local", "patterns": [options.mask],
                           "public_request": request})
    listing = url if options.mode == "solo" else ""
    market = BountyMarket(network, listing, directory, wallet_rpc=options.wallet_rpc) if search_target else None
    if options.mode == "search":
        return stratum.run(cfg, options.pool, options.rig, stop, report, custom=True,
                           search_target=search_target, bounty_market=market, bounty_node=bounty_node)
    report({"event": "connected", "node": url, "recipient": cfg["recipient"]})
    return mining.run(cfg, stop_event=stop, logger=report, search_target=search_target,
                      bounty_market=market)
