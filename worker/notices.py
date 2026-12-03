"""Collect notices from the SHA-256-verified crate archives in Cargo.lock."""
import argparse
import hashlib
import io
from pathlib import Path, PurePosixPath
import tarfile
import tomllib
import urllib.request


def collect(cache, lock):
    index, notices = [], {}
    for entry in tomllib.loads(lock.read_text(encoding="utf8"))["package"]:
        if "source" not in entry:
            continue
        name, version = entry["name"], entry["version"]
        base = f"{name}-{version}"
        filename = base + ".crate"
        local = next(cache.glob("*/" + filename), None) if cache else None
        if local:
            raw = local.read_bytes()
        else:
            with urllib.request.urlopen(f"https://static.crates.io/crates/{name}/{filename}",timeout=40) as response:
                raw = response.read()
        if hashlib.sha256(raw).hexdigest() != entry["checksum"]:
            raise ValueError(f"Checksum mismatch for {base}")
        with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
            meta = tomllib.loads(archive.extractfile(f"{base}/Cargo.toml").read().decode())["package"]
            ids = []
            for member in archive:
                path = PurePosixPath(member.name)
                if member.isfile() and path.name.upper().startswith(("LICENSE","LICENCE","COPYING","NOTICE","UNLICENSE")):
                    text = archive.extractfile(member).read().decode("utf-8", errors="replace").strip()
                    ident = hashlib.sha256(text.encode()).hexdigest()[:16]
                    notices[ident] = text
                    ids.append(ident)
            index.append(f"{base} | {meta.get('license', 'See upstream notices')} | {meta.get('repository', '')} | {', '.join(sorted(set(ids)))}")
    return "\n".join(index) + "\n\n" + "\n\n".join(f"[{k}]\n{v}" for k,v in sorted(notices.items())) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--crate-cache",type=Path,help="optional Cargo registry/cache directory")
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    (root/"THIRD-PARTY-NOTICES.txt").write_text(collect(args.crate_cache, root/"Cargo.lock"), encoding="utf8", newline="\n")
