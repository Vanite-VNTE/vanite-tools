"""Bundle the source clients and the correct platform's native mining worker."""
import argparse
import hashlib
import io
from pathlib import Path
import tarfile
import tomllib
import zipfile


def package(worker, platform, output):
    root = Path(__file__).resolve().parent
    windows = platform == "windows"
    name = "vanite-worker.exe" if windows else "vanite-worker"
    version = tomllib.loads((root/"pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    files = {f"bin/{name}":worker, "THIRD-PARTY-NOTICES.txt":root/"worker/THIRD-PARTY-NOTICES.txt"}
    for f in [root/"LICENSE",root/"README.md",root/"pyproject.toml",*sorted((root/"vanite").glob("*.py")),
              root/"worker/vendor/vanity-pro/LICENSE", *sorted((root/"worker/vendor/vanity-pro/licenses").glob("*.txt"))]:
        files[f.relative_to(root).as_posix()] = f
    output.mkdir(parents=True,exist_ok=True)
    archive = output / (f"vanite-tools-{version}-{platform}-x86_64" + (".zip" if windows else ".tar.gz"))
    if windows:
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as stream:
            for dest, source in files.items():
                stream.write(source,dest)
    else:
        with tarfile.open(archive, "w:gz") as stream:
            for dest, source in files.items():
                data = source.read_bytes()
                info = tarfile.TarInfo(dest)
                info.mode = 0o755 if dest == f"bin/{name}" else 0o644
                info.size = len(data)
                stream.addfile(info,io.BytesIO(data))
    print(f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  {archive.name}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker",required=True,type=Path)
    parser.add_argument("--platform",required=True,choices=("windows","linux"))
    parser.add_argument("--out",type=Path,default=Path("dist"))
    args = parser.parse_args()
    package(args.worker,args.platform,args.out)
