"""Vanite Desktop launcher."""
import argparse
import json
from pathlib import Path

from . import __version__, keys
from .transport import public_origin


def launch(directory=None, rpc=None, *, start_tab="wallet"):
    from .miner_gui import launch as launch_window

    default = Path.home() / ".vanite-v3"
    choice = default / "desktop-profile.json"
    remember = None
    if directory is None:
        directory = default
        try:
            saved = Path(json.loads(choice.read_bytes())["directory"])
            if saved.is_absolute() and saved.is_dir():
                directory = saved
        except (OSError, KeyError, TypeError, ValueError):
            pass

        def remember(path):
            default.mkdir(parents=True, exist_ok=True)
            keys.replace_private(choice, json.dumps({"directory": str(path)}).encode())

    launch_window(None, directory, rpc, start_tab=start_tab, remember_wallet=remember)


def main():
    parser = argparse.ArgumentParser(description="Vanite Desktop wallet and miner")
    parser.add_argument("--directory", type=Path, help="local Vanite wallet and miner directory")
    parser.add_argument("--rpc", type=public_origin, help="HTTP(S) origin of a trusted Vanite node")
    parser.add_argument("--tab", choices=("wallet", "miner", "bounties"), default="wallet")
    parser.add_argument("--version", action="version", version=f"Vanite Desktop {__version__}")
    args = parser.parse_args()
    launch(args.directory, args.rpc, start_tab=args.tab)
