import csv
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import NamedTemporaryFile
from cryptography.hazmat.primitives.asymmetric import ec
from . import protocol as ref
from . import transport


def private_directory(path):
    path=Path(path);path.mkdir(parents=True,exist_ok=False)
    if os.name=='nt':
        result=subprocess.run(['whoami','/user','/fo','csv','/nh'],capture_output=True,text=True,check=True,
                              creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        sid=next(csv.reader(result.stdout.splitlines()))[1]
        if not re.fullmatch(r'S-\d+(?:-\d+)+',sid):raise ValueError('cannot identify file owner')
        subprocess.run(['icacls',str(path.resolve()),'/inheritance:r','/grant:r',f'*{sid}:(OI)(CI)F'],
                       capture_output=True,check=True,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    else:path.chmod(0o700)
    return path


def write_private(path,text):
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,'w',encoding='utf-8') as output:output.write(text)


def replace_private(path, data):
    path = Path(path)
    temporary = NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with temporary:
            temporary.write(data)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary.name, path)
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


def create(directory, *, secret=None):
    directory=private_directory(directory)
    origin = 'imported v2 participant key'
    if secret is None:
        secret = ec.generate_private_key(ec.SECP256K1()).private_numbers().private_value
        origin = 'offline OpenSSL OS entropy'
    public=ref.encode(public_from_secret(secret)).hex()
    write_private(directory/'buyer-key.json',json.dumps({'disposable':True,'private_key':f'{secret:064x}','public_key':public})+'\n')
    # Public request is deliberately separate from the secret file.
    request={'disposable':True,'public_key':public,'key_generation':origin}
    (directory/'public-request.json').write_text(json.dumps(request,indent=2)+'\n')
    return request


def reconstruct(secret,offset,claimed_address):
    if type(offset) is not int or not 0<=offset<ref.N:raise ValueError('noncanonical offset')
    public_from_secret(secret)
    final=(secret+offset)%ref.N
    if final==0:raise ValueError('reconstructed key is zero')
    point=public_from_secret(final);address=ref.address(point).hex()
    if type(claimed_address) is not str or address!=claimed_address.lower():raise ValueError('delivered address does not match buyer key')
    return final,address


def recover(key_file, receipt_file, export_file=None):
    key_file = Path(key_file)
    buyer = json.loads(key_file.read_text())
    with Path(receipt_file).open("rb") as stream:
        raw = stream.read(16385)
    if len(raw) > 16384:
        raise ValueError("Vanity receipt is too large.")
    receipt = transport.decode(raw)
    if not isinstance(receipt, dict) or buyer.get("disposable") is not True:
        raise ValueError("Expected a vanity receipt and a locally generated testnet key.")
    if "buyer_point" in receipt and receipt["buyer_point"] != buyer["public_key"]:
        raise ValueError("The receipt belongs to a different public request.")
    offset = receipt.get("offset")
    if not isinstance(offset, str) or not re.fullmatch(r"[0-9a-fA-F]{1,64}", offset):
        raise ValueError("Invalid vanity receipt offset.")
    final, address = reconstruct(int(buyer["private_key"], 16), int(offset, 16), receipt.get("address"))
    if "pattern" in receipt and not ref.mask_match(bytes.fromhex(address), receipt["pattern"]):
        raise ValueError("The receipt address does not match its pattern.")
    reuse = export_file is None
    export_file = key_file.with_name(f"vanity-{address}.hex") if reuse else Path(export_file)
    if export_file.parent.resolve() != key_file.parent.resolve():
        raise ValueError("Export must stay in the private buyer directory.")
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


def export_receipt_key(wallet, receipt_path):
    return Path(recover(Path(wallet) / "buyer-key.json", receipt_path)["export_file"])
