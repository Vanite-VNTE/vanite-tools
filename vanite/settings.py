"""Local participant wallet and mining worker configuration."""
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from . import protocol as ref, transport
from .protocol import unhex
from .keys import create
from .ownership import FileLease

def local_wallet(directory):
    directory = Path(directory).expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True)
    wallet = directory / "wallet"
    if not wallet.is_dir():
        with FileLease(directory / "wallet-init", wait=15, busy_message="another command is creating this wallet"):
            if not wallet.is_dir():
                with TemporaryDirectory(dir=directory) as scratch:
                    staged = Path(scratch) / "wallet"
                    create(staged)
                    staged.rename(wallet)
    public = transport.decode((wallet / "public-request.json").read_bytes())
    address = ref.address(ref.decode(bytes.fromhex(public["public_key"]))).hex()
    return address, wallet / "buyer-key.json"


def mining_config(network, directory, url, backend, device, recipient=None):
    root = Path(__file__).resolve().parents[1]
    name = "vanite-worker.exe" if os.name == "nt" else "vanite-worker"
    candidates = (os.environ.get("VANITE_WORKER"), root / "bin" / name,
                  root / "worker" / "target" / "release" / name, shutil.which(name))
    worker = next((Path(item) for item in candidates if item and Path(item).is_file()), None)
    if worker is None:
        raise ValueError("Build vanite-worker or set VANITE_WORKER to its executable")
    recipient = unhex(recipient or local_wallet(directory)[0], 20).hex()
    output = Path(directory).expanduser().resolve() / network.chain_id.hex() / ("miner-" + recipient)
    return {"worker": str(worker), "recipient": recipient, "output_dir": str(output), "node_url": url,
            "public_chain_id": network.chain_id.hex(), "backend": backend, "device": device}
