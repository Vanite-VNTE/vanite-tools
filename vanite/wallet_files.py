"""Create or import offline accounts and protect portable testnet backups."""
from base64 import b64decode, b64encode
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
from tempfile import TemporaryDirectory

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from . import keys, protocol, settings, transport
from .ownership import FileLease


MAGIC = b"Vanite wallet backup\0\x01"
MAX_BACKUP = 64 * 1024 * 1024
MAX_KEY_FILE = 16_384


def receiving_address(value):
    text = value.strip().lower().removeprefix("0x")
    if not re.fullmatch(r"[0-9a-f]{40}", text):
        raise ValueError("Enter a Vanite address with 40 hexadecimal digits.")
    return "0x" + text


def open_wallet(directory):
    path = settings.wallet_directory(directory)
    if not (path / "buyer-key.json").is_file() or not (path / "public-request.json").is_file():
        raise ValueError("Choose a folder that contains an existing Vanite wallet.")
    return "0x" + settings.local_wallet(directory)[0]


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
    secret = None
    if key_file is not None:
        try:
            with Path(key_file).open("rb") as stream:
                raw = stream.read(MAX_KEY_FILE + 1)
            if len(raw) > MAX_KEY_FILE:
                raise ValueError
            text = raw.decode("utf-8-sig").strip()
            record = transport.decode(text.encode()) if text.startswith("{") else {"private_key": text}
            value = record["private_key"].strip().lower().removeprefix("0x")
            if not re.fullmatch(r"[0-9a-f]{64}", value):
                raise ValueError
            secret = int(value, 16)
            point = keys.public_from_secret(secret)
            if "address" in record and receiving_address(record["address"]) != "0x" + protocol.address(point).hex():
                raise ValueError
            if "public_key" in record and record["public_key"] != protocol.encode(point).hex():
                raise ValueError
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ValueError("Choose a Vanite key export or a file containing one valid private scalar.") from exc
    return _install(directory, lambda stage: keys.create(stage / "wallet", secret=secret))


def _backup_roots(directory, chain):
    return {
        "wallet": settings.wallet_directory(directory),
        f"{chain}/vanity/wallet": directory / chain / "vanity" / "wallet",
        f"{chain}/friend-receipts": directory / chain / "friend-receipts",
    }


def _backup_name(name, chain):
    root_key = r"(?:buyer-key\.json|public-request\.json|vanity-[0-9a-f]{40}\.hex)"
    receipt = r"receipt-[a-zA-Z0-9_-]+\.json"
    journal = rf"(?:0x{chain}|match-[0-9a-f]{{64}}|buyer-[0-9a-f]{{64}})\.json"
    return re.fullmatch(
        rf"(?:wallet/(?:{root_key}|bounties/{chain}/{journal})"
        rf"|{chain}/(?:vanity/wallet/(?:{root_key}|receipts/{receipt})|friend-receipts/{receipt}))", name
    )


def _cipher(password, salt):
    return AESGCM(Scrypt(salt=salt, length=32, n=2**17, r=8, p=1).derive(password.encode("utf-8")))


def backup_wallet(directory, chain, destination, password):
    if len(password) < 12:
        raise ValueError("Use a backup password with at least 12 characters.")
    directory = Path(directory).resolve()
    address = open_wallet(directory)
    files, size = {}, 0
    roots = _backup_roots(directory, chain)
    with FileLease(roots["wallet"] / "bounties" / chain / "transactions",
                   busy_message="The wallet is submitting a transaction. Back it up after that action."):
        for prefix, root in roots.items():
            if not root.is_dir():
                continue
            for path in root.rglob("*"):
                name = prefix + "/" + path.relative_to(root).as_posix()
                if not _backup_name(name, chain) or not path.is_file():
                    continue
                if path.resolve() != path:
                    raise ValueError("A wallet file is linked outside its folder.")
                with path.open("rb") as stream:
                    raw = stream.read(MAX_BACKUP - size + 1)
                size += len(raw)
                if size > MAX_BACKUP:
                    raise ValueError("The wallet files are too large for a single backup.")
                files[name] = b64encode(raw).decode("ascii")
    payload = json.dumps({"genesis": chain, "address": address, "files": files}).encode()
    salt, nonce = secrets.token_bytes(16), secrets.token_bytes(12)
    encrypted = MAGIC + salt + nonce + _cipher(password, salt).encrypt(nonce, payload, MAGIC)
    if len(encrypted) > MAX_BACKUP:
        raise ValueError("The wallet files are too large for a single backup.")
    with Path(destination).open("xb") as stream:
        stream.write(encrypted)
        stream.flush()
        os.fsync(stream.fileno())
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
    if not isinstance(files, dict) or any(not _backup_name(name, chain) for name in files):
        raise ValueError("The backup contains invalid wallet paths.")

    def populate(stage):
        for name, encoded in files.items():
            path = stage.joinpath(*PurePosixPath(name).parts)
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            keys.replace_private(path, b64decode(encoded, validate=True))
        if open_wallet(stage) != receiving_address(payload.get("address", "")):
            raise ValueError("The backup address does not match the recovered key.")

    return _install(directory, populate)
