"""Vanite Desktop launcher."""
import argparse
import json
from pathlib import Path
import sys

from . import __version__, keys
from .transport import public_origin


def launch(directory=None, rpc=None, *, start_tab="wallet", overrides=None, start_mining=False, node_directory=None):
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

    launch_window(None, directory, rpc, start_tab=start_tab, remember_wallet=remember,
                  overrides=overrides, start_mining=start_mining, node_directory=node_directory)


def main():
    if sys.argv[1:2] == ["--node-host"] and len(sys.argv) == 4:
        from .desktop_node import supervise
        raise SystemExit(supervise(sys.argv[2], sys.argv[3]))
    from .mining_session import connection_arguments, connection_overrides
    parser = argparse.ArgumentParser(description="Vanite Desktop wallet and miner")
    parser.add_argument("--directory", type=Path, help="local Vanite wallet and miner directory")
    parser.add_argument("--rpc", type=public_origin, help="HTTP(S) origin of a trusted Vanite node")
    parser.add_argument("--tab", choices=("wallet", "miner", "bounties", "node"))
    parser.add_argument("--node-directory", type=Path, help="data directory for the optional bundled node")
    parser.add_argument("--start-mining", action="store_true", help="start the selected miner when Desktop opens")
    connection_arguments(parser)
    parser.add_argument("--version", action="version", version=f"Vanite Desktop {__version__}")
    args = parser.parse_args()
    try:
        overrides = connection_overrides(args)
    except ValueError as exc:
        parser.error(str(exc))
    launch(args.directory, args.rpc, start_tab=args.tab or ("miner" if args.start_mining else "wallet"),
           overrides=overrides, start_mining=args.start_mining, node_directory=args.node_directory)


if __name__ == "__main__":
    main()
