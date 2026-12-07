"""Create or import offline accounts and protect portable testnet backups."""
from base64 import b64decode, b64encode
import json
from itertools import chain as join_iterators
from pathlib import Path, PurePosixPath
import re
import secrets
from tempfile import TemporaryDirectory

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from . import keys, protocol, settings, transport
from .ownership import FileLease
from .wallet_accounts import WalletAccounts, open_wallet, read_secret, receiving_address


MAGIC = b"Vanite wallet backup\0\x01"
MAX_BACKUP = 64 * 1024 * 1024


def _install(directory, populate):
    target = Path(directory).expanduser().resolve()
    with FileLease(target, busy_message="This wallet folder is already being prepared."):
        if target.exists():
            raise ValueError("That wallet folder already exists. Choose a new folder.")
        with TemporaryDirectory(dir=target.parent) as scratch:
            stage = keys.private_directory(Path(scratch) / "profile")
            populate(stage)
            address = open_wallet(stage)
            stage.rename(target)
    return address


def create_wallet(directory, *, key_file=None):
    secret = read_secret(key_file) if key_file is not None else None
    return _install(directory, lambda stage: keys.create(stage / "wallet", secret=secret))


def _backup_roots(directory, chain):
    return {
        "wallet": settings.wallet_directory(directory),
        f"{chain}/vanity/wallet": directory / chain / "vanity" / "wallet",
        f"{chain}/friend-receipts": directory / chain / "friend-receipts",
    }


def _account_file(name, chain):
    root_key = r"(?:buyer-key\.json|public-request\.json|vanity-[0-9a-f]{40}\.hex)"
    receipt = r"receipt-[a-zA-Z0-9_-]+\.json"
    journal = rf"(?:0x{chain}|match-[0-9a-f]{{64}}|buyer-[0-9a-f]{{64}})\.json"
    return re.fullmatch(
        rf"(?:wallet/(?:{root_key}|bounties/{chain}/{journal})"
        rf"|{chain}/(?:vanity/wallet/(?:{root_key}|requests/(?:02|03)[0-9a-f]{{64}}/{root_key}|receipts/{receipt})|friend-receipts/{receipt}))", name
    )


def _cipher(password, salt):
    return AESGCM(Scrypt(salt=salt, length=32, n=2**17, r=8, p=1).derive(password.encode("utf-8")))


def _collect_account(directory, chain, prefix, files, size):
    roots = _backup_roots(directory, chain)
    with FileLease(roots["wallet"] / "bounties" / chain / "transactions",
                   busy_message="The wallet is submitting a transaction. Back it up after that action."):
        for section, root in roots.items():
            if not root.is_dir():
                continue
            paths = (join_iterators(root.glob("*.json"), root.glob("*.hex"), (root / "bounties" / chain).glob("*.json"))
                     if section == "wallet" else root.rglob("*"))
            for path in paths:
                name = section + "/" + path.relative_to(root).as_posix()
                if not _account_file(name, chain) or not path.is_file():
                    continue
                if path.resolve() != path:
                    raise ValueError("A wallet file is linked outside its folder.")
                with path.open("rb") as stream:
                    raw = stream.read(MAX_BACKUP - size + 1)
                if path.name == "buyer-key.json" and transport.decode(raw).get("purpose") == "direct-v3":
                    with FileLease(path, wait=5):
                        raw = path.read_bytes()
                        record = transport.decode(raw)
                        if "used_address" not in record or "private_key" in record:
                            from hashlib import sha256
                            public = protocol.unhex(record["public_key"], 33)
                            receipt = root / "receipts" / ("receipt-" + sha256(public).hexdigest() + ".json")
                            if not receipt.is_file():
                                # Only a delivered address may travel to a second wallet installation.
                                continue
                            keys._recover_locked(path, receipt, None, seal_only=True)
                            raw = path.read_bytes()
                size += len(raw)
                if size > MAX_BACKUP:
                    raise ValueError("The wallet files are too large for a single backup.")
                files[prefix + name] = b64encode(raw).decode("ascii")
    return size


def backup_wallet(directory, chain, destination, password):
    if len(password) < 12:
        raise ValueError("Use a backup password with at least 12 characters.")
    accounts = WalletAccounts(directory)
    address = open_wallet(accounts.directory)
    files, size = {}, 0
    with FileLease(accounts.additional, wait=5, busy_message="Another wallet address operation is running."):
        for item in accounts.addresses():
            prefix = "" if item == address else f"wallet/addresses/{item[2:]}/"
            size = _collect_account(accounts.account(item), chain, prefix, files, size)
        active = open_wallet(accounts.active_directory())
    payload = json.dumps({"genesis": chain, "address": address, "active_address": active, "files": files}).encode()
    salt, nonce = secrets.token_bytes(16), secrets.token_bytes(12)
    encrypted = MAGIC + salt + nonce + _cipher(password, salt).encrypt(nonce, payload, MAGIC)
    if len(encrypted) > MAX_BACKUP:
        raise ValueError("The wallet files are too large for a single backup.")
    keys.export_private_file(destination, encrypted)
    return address


def restore_wallet(source, directory, chain, password):
    with Path(source).open("rb") as stream:
        data = stream.read(MAX_BACKUP + 1)
    start = len(MAGIC)
    if len(data) > MAX_BACKUP or len(data) < start + 44 or not data.startswith(MAGIC):
        raise ValueError("Choose a Vanite encrypted wallet backup.")
    salt, nonce = data[start:start + 16], data[start + 16:start + 28]
    try:
        payload = transport.decode(_cipher(password, salt).decrypt(nonce, data[start + 28:], MAGIC))
    except InvalidTag as exc:
        raise ValueError("The backup password is incorrect or the file is damaged.") from exc
    if not isinstance(payload, dict) or payload.get("genesis") != chain:
        raise ValueError("The backup belongs to a different network.")
    files = payload.get("files")
    if not isinstance(files, dict) or any(
            not _account_file(re.sub(r"^wallet/addresses/[0-9a-f]{40}/", "", name), chain) for name in files):
        raise ValueError("The backup contains invalid wallet paths.")

    def populate(stage):
        for name, encoded in files.items():
            path = stage.joinpath(*PurePosixPath(name).parts)
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            raw = b64decode(encoded, validate=True)
            if path.name == "buyer-key.json" and ("/requests/" in name or transport.decode(raw).get("purpose") == "direct-v3"):
                record = transport.decode(raw)
                if ("private_key" in record or record.get("purpose") != "direct-v3" or
                        not record.get("used_address") or not record.get("recovered_key")):
                    raise ValueError("A portable backup cannot restore an unconsumed vanity request.")
            keys.replace_private(path, raw)
        if open_wallet(stage) != receiving_address(payload.get("address", "")):
            raise ValueError("The backup address does not match the recovered key.")
        accounts = WalletAccounts(stage)
        for address in accounts.addresses():
            accounts.account(address)
        if "active_address" in payload:
            accounts.select(payload["active_address"])

    return _install(directory, populate)
