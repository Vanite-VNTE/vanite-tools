import csv
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory
from cryptography.hazmat.primitives.asymmetric import ec
from . import protocol as ref
from . import transport
from .ownership import FileLease


def owner_acl(path, *, directory):
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    result = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True,
                            text=True, check=True, creationflags=flags)
    sid = next(csv.reader(result.stdout.splitlines()))[1]
    if not re.fullmatch(r"S-\d+(?:-\d+)+", sid):
        raise ValueError("Cannot identify file owner.")
    rights = "(OI)(CI)F" if directory else "F"
    subprocess.run(["icacls", str(path.resolve()), "/inheritance:r", "/grant:r", f"*{sid}:{rights}"],
                   capture_output=True, check=True, creationflags=flags)


def private_directory(path):
    path = Path(path)
    path.mkdir(mode=0o700, parents=True, exist_ok=False)
    if os.name == "nt":
        owner_acl(path, directory=True)
    return path


def write_private(path,text):
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,'w',encoding='utf-8') as output:output.write(text)


def replace_private(path, data):
    publish_private(path, data, replace=True)


def export_private_file(destination, data):
    """Publish a new owner-only file, including when the chosen folder is shared."""
    destination = Path(destination)
    with TemporaryDirectory(dir=destination.parent) as scratch:
        private = private_directory(Path(scratch) / "private")
        staged = private / "export"
        fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(fd, "wb") as stream:
            if os.name == "nt":
                import ctypes
                import msvcrt
                flags = ctypes.c_uint32()
                handle = ctypes.c_void_p(msvcrt.get_osfhandle(stream.fileno()))
                supported = ctypes.windll.kernel32.GetVolumeInformationByHandleW(
                    handle, None, 0, None, None, ctypes.byref(flags), None, 0)
                if not supported or not flags.value & 0x8:  # FILE_PERSISTENT_ACLS
                    raise PermissionError("Choose a destination that supports Windows file permissions.")
            else:
                mode = os.fstat(stream.fileno())
                if mode.st_uid != os.geteuid() or mode.st_mode & 0o077:
                    raise PermissionError("The destination cannot enforce owner-only permissions.")
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name == "nt":
            owner_acl(staged, directory=False)
            staged.rename(destination)
        else:
            os.link(staged, destination)


def publish_private(path, data, *, replace):
    path = Path(path)
    temporary = NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with temporary:
            temporary.write(data)
            temporary.flush()
            os.fsync(temporary.fileno())
        if replace:
            os.replace(temporary.name, path)
        elif os.name == "nt":
            os.rename(temporary.name, path)  # Windows rejects an existing destination.
        else:
            os.link(temporary.name, path)
        if os.name != "nt":
            fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        Path(temporary.name).unlink(missing_ok=True)


def public_from_secret(secret):
    if type(secret) is not int or not 0<secret<ref.N:raise ValueError('invalid private scalar')
    p=ec.derive_private_key(secret,ec.SECP256K1()).public_key().public_numbers()
    return p.x,p.y


def create(directory, *, secret=None, mask=None):
    if mask is not None:
        ref.mask_match(bytes(20), mask)
        mask = mask.lower()
    directory=private_directory(directory)
    origin = 'locally supplied secp256k1 scalar' if mask is not None else 'imported participant key'
    if secret is None:
        secret = ec.generate_private_key(ec.SECP256K1()).private_numbers().private_value
        origin = 'offline OpenSSL OS entropy'
    public=ref.encode(public_from_secret(secret)).hex()
    purpose = {"purpose": "direct-v3", "mask": mask} if mask is not None else {"purpose": "participant"}
    write_private(directory/'buyer-key.json',json.dumps({'disposable':True,'private_key':f'{secret:064x}','public_key':public, **purpose})+'\n')
    # Public request is deliberately separate from the secret file.
    request={'disposable':True,'public_key':public,'key_generation':origin, **purpose}
    (directory/'public-request.json').write_text(json.dumps(request,indent=2)+'\n')
    return request


def personal_request(wallet, mask):
    scalar = ec.generate_private_key(ec.SECP256K1()).private_numbers().private_value
    folder = Path(wallet) / "requests" / ref.encode(public_from_secret(scalar)).hex()
    request = create(folder, secret=scalar, mask=mask)
    return folder, request


def reconstruct(secret,offset,claimed_address):
    if type(offset) is not int or not 0<offset<ref.N:raise ValueError('noncanonical offset')
    public_from_secret(secret)
    final=(secret+offset)%ref.N
    if final==0:raise ValueError('reconstructed key is zero')
    point=public_from_secret(final);address=ref.address(point).hex()
    if type(claimed_address) is not str or address!=claimed_address.lower():raise ValueError('delivered address does not match buyer key')
    return final,address


def recover(key_file, receipt_file, export_file=None):
    key_file = Path(key_file)
    with FileLease(key_file, wait=5):
        return _recover_locked(key_file, receipt_file, export_file)


def _recover_locked(key_file, receipt_file, export_file, *, seal_only=False):
    buyer = json.loads(key_file.read_text())
    if buyer.get("purpose") != "direct-v3" or not isinstance(buyer.get("mask"), str):
        raise ValueError("Choose the original v3 single-use request with its owner-approved pattern.")
    with Path(receipt_file).open("rb") as stream:
        raw = stream.read(16385)
    if len(raw) > 16384:
        raise ValueError("Vanity receipt is too large.")
    receipt = transport.decode(raw)
    if not isinstance(receipt, dict) or buyer.get("disposable") is not True:
        raise ValueError("Expected a vanity receipt and a locally generated testnet key.")
    if receipt.get("buyer_point") != buyer["public_key"]:
        raise ValueError("The receipt belongs to a different public request.")
    offset = receipt.get("offset")
    if not isinstance(offset, str) or not re.fullmatch(r"[0-9a-fA-F]{1,64}", offset):
        raise ValueError("Invalid vanity receipt offset.")
    address = receipt.get("address")
    if not isinstance(address, str) or not re.fullmatch("[0-9a-f]{40}", address):
        raise ValueError("Invalid receipt address.")
    address_bytes = bytes.fromhex(address)
    if not ref.mask_match(address_bytes, buyer["mask"]) or ("pattern" in receipt and not ref.mask_match(address_bytes, receipt["pattern"])):
        raise ValueError("The receipt does not match the approved pattern.")
    if not 0 < int(offset, 16) < ref.N:
        raise ValueError("Invalid vanity receipt offset.")
    if "used_address" in buyer:
        if buyer["used_address"] != address or int(buyer["used_offset"], 16) != int(offset, 16):
            raise ValueError("This single-use request already delivered a different receipt.")
        final = int(buyer["recovered_key"], 16)
        if ref.address(public_from_secret(final)) != address_bytes:
            raise ValueError("The saved recovery key does not match the receipt.")
    else:
        final, address = reconstruct(int(buyer["private_key"], 16), int(offset, 16), address)
    reuse = export_file is None
    export_file = key_file.with_name(f"vanity-{address}.hex") if reuse else Path(export_file)
    if export_file.parent.resolve() != key_file.parent.resolve():
        raise ValueError("Export must stay in the private buyer directory.")
    if "used_address" not in buyer:
        # Commit the one allowed result before creating any export. A retry finishes the same delivery.
        buyer.pop("private_key")
        buyer.update(used_address=address, used_offset=f"{int(offset, 16):064x}", recovered_key=f"{final:064x}")
        replace_private(key_file, (json.dumps(buyer) + "\n").encode())
    if seal_only:
        return
    try:
        write_private(export_file, f"{final:064x}\n")
    except FileExistsError:
        if not reuse:
            raise
        if export_file.read_text(encoding="ascii").strip().lower() != f"{final:064x}":
            raise ValueError("The existing export differs from the recovered key. It was preserved.")
    public = {"disposable": True, "address": address, "format": "owner-only raw 32-byte secp256k1 private scalar in hex",
              "export_file": str(export_file.resolve()), "network_access_required": False}
    replace_private(export_file.parent / "wallet-public.json", (json.dumps(public, indent=2) + "\n").encode())
    return public


def seal_personal_receipt(key_file, receipt_file):
    with FileLease(key_file, wait=5):
        _recover_locked(key_file, receipt_file, None, seal_only=True)


def export_receipt_key(wallet, receipt_path):
    wallet = Path(wallet)
    if (wallet / "requests").is_dir():
        with Path(receipt_path).open("rb") as stream:
            raw = stream.read(16385)
        if len(raw) > 16384:
            raise ValueError("Vanity receipt is too large.")
        public = ref.unhex(transport.decode(raw)["buyer_point"], 33)
        ref.decode(public)
        wallet = wallet / "requests" / public.hex()
    return Path(recover(wallet / "buyer-key.json", receipt_path)["export_file"])
