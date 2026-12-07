"""Build a portable Vanite Desktop archive on Windows or Linux x86-64."""
import argparse
import hashlib
from importlib import metadata
from pathlib import Path
import platform
import shutil
import struct
import subprocess
import sys
import sysconfig
import tarfile
import tomllib
import zipfile


ROOT = Path(__file__).resolve().parents[1]
EXE = "vanite-desktop"
NODE_ARCHIVES = {
    "windows": "f9fd2697f7508844e09a5b25cb87280aaa4f149a007b1b642b1e32c5efcad1be",
    "linux": "b8bcb6ce25323b4b0d66ba11db63e0ca7688592b5786d0bea982788ae29c0f37",
}


def _icon(logo, directory):
    png = logo.read_bytes()
    width, height = struct.unpack_from(">II", png, 16)
    if not (0 < width <= 256 and 0 < height <= 256):
        raise ValueError("The Windows icon must fit in 256×256 pixels.")
    out = directory / "vanite.ico"
    directory_info = struct.pack("<3H4B2H2I", 0, 1, 1, width % 256, height % 256, 0, 0,
                                 1, 32, len(png), 22)
    out.write_bytes(directory_info + png)
    return out


def _licenses(bundle):
    notices = bundle / "runtime-licenses"
    notices.mkdir(exist_ok=True)
    prefix = Path(sys.base_prefix)
    python_license = next((p for p in (prefix / "LICENSE.txt", Path(sysconfig.get_path("stdlib")) / "LICENSE.txt")
                           if p.is_file()), None)
    if python_license is not None:
        shutil.copyfile(python_license, notices / "Python-LICENSE.txt")
    for name in ("PyInstaller", "coincurve", "cryptography", "cffi", "asn1crypto"):
        try:
            dist = metadata.distribution(name)
        except metadata.PackageNotFoundError:
            continue
        for item in dist.files or ():
            if item.name.lower().startswith(("license", "copying", "notice")):
                source = Path(dist.locate_file(item))
                if source.is_file():
                    shutil.copyfile(source, notices / f"{name}-{item.name}")
    for name in ("libtcl8.6", "libtk8.6"):
        source = Path("/usr/share/doc") / name / "copyright"
        if source.is_file():
            shutil.copyfile(source, notices / f"{name}-copyright")


def bundle_node(archive, destination, platform_name):
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != NODE_ARCHIVES[platform_name]:
            raise ValueError(f"Expected the official Vanite Node v0.3.0 {platform_name} x86-64 archive.")
    windows = platform_name == "windows"
    binary = "vanite-node.exe" if windows else "vanite-node"
    files = (binary, "LICENSE", "THIRD-PARTY-NOTICES.txt", "LICENSES/Substrate-HEADER-GPL3.txt",
             "LICENSES/Substrate-LICENSE-APACHE2.txt", "LICENSES/Substrate-LICENSE-GPL3.txt")
    with (zipfile.ZipFile(archive) if windows else tarfile.open(archive, "r:gz")) as source:
        for name in files:
            target = destination / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with (source.open(name) if windows else source.extractfile(name)) as inp, target.open("wb") as out:
                shutil.copyfileobj(inp, out)
    if not windows:
        (destination / binary).chmod(0o755)


def package(worker, build, output, node_archive):
    windows = sys.platform == "win32"
    if sys.platform not in ("win32", "linux") or platform.machine().lower() not in ("x86_64", "amd64"):
        raise ValueError("Build the Windows or Linux x86-64 package on its target operating system.")
    with worker.open("rb") as stream:
        if not stream.read(5).startswith(b"MZ" if windows else b"\x7fELF\x02"):
            raise ValueError("The native worker must match the package's target platform.")
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    logo = ROOT / "web" / "static" / "vanite.png"
    build.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)
    binary_output = build / "bundled"
    command = [
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--onedir", "--name", EXE,
        "--paths", str(ROOT), "--distpath", str(binary_output), "--workpath", str(build / "work"),
        "--specpath", str(build), "--add-data", f"{logo}:vanite",
        "--collect-all", "coincurve",
    ]
    if windows:
        command.extend(("--windowed", "--icon", str(_icon(logo, build))))
    command.append(str(ROOT / "desktop" / "launch.py"))
    subprocess.run(command, cwd=ROOT, check=True)
    bundle = binary_output / EXE
    worker_dir = bundle / "_internal" / "vanite" / "bin"
    worker_dir.mkdir(parents=True, exist_ok=True)
    destination = worker_dir / ("vanite-worker.exe" if windows else "vanite-worker")
    shutil.copyfile(worker, destination)
    if not windows:
        destination.chmod(0o755)
    for path in (ROOT / "LICENSE", ROOT / "desktop" / "START.md", ROOT / "worker" / "THIRD-PARTY-NOTICES.txt"):
        shutil.copyfile(path, bundle / path.name)
    shutil.copytree(ROOT / "worker" / "vendor" / "vanity-pro" / "licenses", bundle / "kernel-licenses",
                    dirs_exist_ok=True)
    shutil.copyfile(ROOT / "worker" / "vendor" / "vanity-pro" / "LICENSE", bundle / "kernel-licenses" / "LICENSE")
    _licenses(bundle)
    target = "windows" if windows else "linux"
    bundle_node(node_archive, bundle / "node", target)
    archive = Path(shutil.make_archive(str(output / f"{EXE}-{version}-{target}-x86_64"),
                                      "zip" if windows else "gztar", root_dir=binary_output, base_dir=EXE))
    with archive.open("rb") as stream:
        print(f"{hashlib.file_digest(stream, 'sha256').hexdigest()}  {archive.name}")
    return archive


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", required=True, type=lambda path: Path(path).resolve())
    parser.add_argument("--node-archive", required=True, type=lambda path: Path(path).resolve(),
                        help="official Vanite Node v0.3.0 archive for the target platform")
    parser.add_argument("--build", default=ROOT / "build" / "desktop", type=lambda path: Path(path).resolve())
    parser.add_argument("--out", default=ROOT / "dist", type=lambda path: Path(path).resolve())
    args = parser.parse_args()
    package(args.worker, args.build, args.out, args.node_archive)
