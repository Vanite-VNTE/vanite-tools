"""Participant addresses within one wallet folder. Each signer owns its own journal."""
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from . import keys, protocol, settings, transport
from .ownership import FileLease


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


def import_secret(text):
    try:
        text = text.strip()
        if len(text) > MAX_KEY_FILE:
            raise ValueError
        record = transport.decode(text) if text.startswith("{") else {"private_key": text}
        if record.get("purpose") == "direct-v3":
            raise ValueError
        value = record["private_key"].strip().lower().removeprefix("0x")
        if not re.fullmatch(r"[0-9a-f]{64}", value):
            raise ValueError
        secret = int(value, 16)
        point = keys.public_from_secret(secret)
        if "address" in record and receiving_address(record["address"]) != "0x" + protocol.address(point).hex():
            raise ValueError
        if "public_key" in record and record["public_key"] != protocol.encode(point).hex():
            raise ValueError
        return secret
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ValueError("Enter a valid private scalar or choose a Vanite private key export.") from None


def read_secret(path):
    with Path(path).open("rb") as stream:
        raw = stream.read(MAX_KEY_FILE + 1)
    if len(raw) > MAX_KEY_FILE:
        raise ValueError("Private key file is too large.")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("Choose a text or JSON private key file.") from None
    return import_secret(text)


class WalletAccounts:
    def __init__(self, directory):
        self.directory = Path(directory).expanduser().resolve()
        self.wallet = settings.wallet_directory(self.directory)
        self.additional = self.wallet / "addresses"
        self.preference = self.wallet / "active-address"

    def primary(self):
        return "0x" + settings.local_wallet(self.directory)[0]

    def addresses(self):
        primary = self.primary()
        others = sorted("0x" + path.name for path in self.additional.glob("*")
                        if re.fullmatch(r"[0-9a-f]{40}", path.name) and path.is_dir())
        if primary in others:
            raise ValueError("The wallet contains a duplicate of its original address.")
        return [primary, *others]

    def account(self, address):
        address = receiving_address(address)
        if address == self.primary():
            return self.directory
        path = self.additional / address[2:]
        if path.resolve() != path or not path.is_dir():
            raise ValueError("This address does not belong to the selected wallet.")
        if open_wallet(path) != address:
            raise ValueError("The account key does not match the selected address.")
        return path

    def active_directory(self):
        try:
            address = self.preference.read_text(encoding="ascii")
        except FileNotFoundError:
            return self.directory
        return self.account(address)

    def select(self, address):
        address = receiving_address(address)
        directory = self.account(address)
        keys.replace_private(self.preference, (address + "\n").encode("ascii"))
        return directory

    def add(self, secret=None):
        primary = self.primary()
        with FileLease(self.additional, wait=5, busy_message="Another wallet address operation is running."):
            if not self.additional.exists():
                keys.private_directory(self.additional)
            if self.additional.resolve() != self.additional:
                raise ValueError("The address folder is linked outside the wallet.")
            with TemporaryDirectory(dir=self.additional) as scratch:
                stage = Path(scratch) / "account"
                public = keys.create(stage / "wallet", secret=secret)
                address = "0x" + protocol.address(protocol.decode(bytes.fromhex(public["public_key"]))).hex()
                target = self.additional / address[2:]
                if address == primary or target.exists():
                    self.account(address)
                else:
                    stage.rename(target)
                return address

    def export(self, address, destination):
        address = receiving_address(address)
        directory = self.account(address)
        derived, key_file = settings.local_wallet(directory)
        secret = read_secret(key_file)
        if "0x" + derived != address or protocol.address(keys.public_from_secret(secret)).hex() != derived:
            raise ValueError("The selected address does not match its private key.")
        keys.export_private_file(destination, f"{secret:064x}\n".encode("ascii"))
        return address
