"""Local participant wallet and mining worker configuration."""
import os
from pathlib import Path
import shutil
import re
from tempfile import TemporaryDirectory
from . import protocol as ref, transport
from .protocol import unhex
from .keys import create, public_from_secret
from .ownership import FileLease

def wallet_directory(directory):
    directory = Path(directory).expanduser().resolve()
    if directory.is_dir() and any(re.fullmatch(r"0x[0-9a-fA-F]{64}\.json", p.name)
                                  for p in directory.glob("0x*.json")):
        raise ValueError("Standalone v2 wallet found. Import it offline with "
                         "vanite-wallet --directory NEW_DIRECTORY import-v2 SOURCE_DIRECTORY.")
    if (directory / "buyer-key.json").exists() or (directory / "public-request.json").exists():
        return directory
    return directory / "wallet"


def local_wallet(directory):
    wallet = wallet_directory(directory)
    if not wallet.is_dir():
        with FileLease(wallet.parent / "wallet-init", wait=15, busy_message="another command is creating this wallet"):
            if not wallet.is_dir():
                with TemporaryDirectory(dir=wallet.parent) as scratch:
                    staged = Path(scratch) / "wallet"
                    create(staged)
                    staged.rename(wallet)
    public = transport.decode((wallet / "public-request.json").read_bytes())
    key_file = wallet / "buyer-key.json"
    secret = transport.decode(key_file.read_bytes())
    if secret.get("purpose") == "direct-v3" or public.get("purpose") == "direct-v3":
        raise ValueError("A single-use vanity request cannot serve as a participant account.")
    point = public_from_secret(int(secret["private_key"], 16))
    if ref.encode(point).hex() != public["public_key"] or secret["public_key"] != public["public_key"]:
        raise ValueError("The wallet's private and public key files do not match.")
    return ref.address(point).hex(), key_file


def worker_path():
    root = Path(__file__).resolve().parents[1]
    name = "vanite-worker.exe" if os.name == "nt" else "vanite-worker"
    candidates = (os.environ.get("VANITE_WORKER"), root / "vanite" / "bin" / name, root / "bin" / name,
                  root / "worker" / "target" / "release" / name,
                  shutil.which(name))
    worker = next((Path(item) for item in candidates if item and Path(item).is_file()), None)
    if worker is None:
        raise ValueError("Build vanite-worker or set VANITE_WORKER to its executable")
    return worker


def mining_config(network, directory, url, backend, device, recipient=None):
    worker = worker_path()
    recipient = unhex(recipient or local_wallet(directory)[0], 20).hex()
    output = Path(directory).expanduser().resolve() / network.chain_id.hex() / ("miner-" + recipient)
    return {"worker": str(worker), "recipient": recipient, "output_dir": str(output), "node_url": url,
            "public_chain_id": network.chain_id.hex(), "backend": backend, "device": device}
