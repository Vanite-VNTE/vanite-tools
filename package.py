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
    files = {f"bin/{name}":worker, "THIRD-PARTY-NOTICES.txt":root/"worker/THIRD-PARTY-NOTICES.txt",
             "vanite/vanite.png":root/"web/static/vanite.png"}
    for f in [root/"LICENSE",root/"README.md",root/"pyproject.toml",*sorted((root/"vanite").glob("*.py")),
              root/"worker/vendor/vanity-pro/LICENSE", *sorted((root/"worker/vendor/vanity-pro/licenses").glob("*.txt"))]:
        files[f.relative_to(root).as_posix()] = f
    contents = {dest: source.read_bytes() for dest, source in files.items()}
    config = contents["pyproject.toml"].decode("utf-8")
    packages = 'packages = ["vanite"]'
    if config.count(packages) != 1:
        raise ValueError("The kit requires an explicit vanite package list")
    config = config.replace(packages, 'packages = ["vanite", "vanite.bin"]')
    config += f'\n[tool.setuptools.package-dir]\n"vanite.bin" = "bin"\n'
    config += f'\n[tool.setuptools.package-data]\n"vanite" = ["vanite.png"]\n"vanite.bin" = ["{name}"]\n'
    contents["pyproject.toml"] = config.encode("utf-8")
    wheel_platform = "win_amd64" if windows else "linux_x86_64"
    wheel_config = f"[bdist_wheel]\nplat_name = {wheel_platform}\n"
    wheel_config += ("[metadata]\nlicense_files =\n    LICENSE\n    THIRD-PARTY-NOTICES.txt\n"
                     "    worker/vendor/vanity-pro/LICENSE\n    worker/vendor/vanity-pro/licenses/*.txt\n")
    contents["setup.cfg"] = wheel_config.encode("utf-8")
    output.mkdir(parents=True,exist_ok=True)
    archive = output / (f"vanite-tools-{version}-{platform}-x86_64" + (".zip" if windows else ".tar.gz"))
    if windows:
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as stream:
            for dest, data in contents.items():
                stream.writestr(dest, data)
    else:
        with tarfile.open(archive, "w:gz") as stream:
            for dest, data in contents.items():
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
