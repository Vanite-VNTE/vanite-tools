"""Participant commands for the Vanite public testnet."""
import argparse
import json
from pathlib import Path
import threading

from . import settings
from .bounty_market import BountyMarket, SearchTarget
from .sdk_mining import PUBLIC_V2
from .transport import public_origin


def common(parser):
    parser.add_argument("--rpc", type=public_origin, default=PUBLIC_V2.default_rpc,
                        help="HTTP(S) origin of a Vanite node")
    parser.add_argument("--directory", type=Path, default=Path.home() / ".vanite",
                        help="directory containing your local wallet and miner settings")


def output(value):
    print(json.dumps(value, indent=2, ensure_ascii=False))


def wallet():
    parser = argparse.ArgumentParser(description="Manage a Vanite testnet wallet and vanity bounties")
    common(parser)
    commands = parser.add_subparsers(dest="action", required=True)
    for name in ("address", "status", "resume", "list"):
        commands.add_parser(name)
    send = commands.add_parser("send")
    send.add_argument("destination")
    send.add_argument("amount", help="amount in VNTE")
    post = commands.add_parser("post")
    post.add_argument("kind", choices=("prefix", "suffix"))
    post.add_argument("pattern")
    post.add_argument("amount", help="bounty principal in VNTE")
    post.add_argument("lifetime", type=int, help="lifetime in blocks")
    for name in ("show", "claim", "recover"):
        commands.add_parser(name).add_argument("id")
    args = parser.parse_args()
    try:
        if args.action == "address":
            address, _ = settings.local_wallet(args.directory)
            return output({"address": "0x" + address})
        market = BountyMarket(PUBLIC_V2, args.rpc, args.directory)
        if args.action == "show":
            tip = market.node.tip()
            from .sdk_mining import rpc_hash
            return output(market.node.rpc("vanity_bounty", "0x" + rpc_hash(args.id).hex(), tip["hash"]))
        if args.action == "list":
            head, page, cursor = market.page()
            while True:
                for item in page:
                    print(json.dumps(vars(item)))
                if not cursor:
                    return
                head, page, cursor = market.page(head, cursor)
        fields = {k: v for k, v in vars(args).items() if k in {"destination","amount","kind","pattern","lifetime"}}
        output(market.transact(args.action, ident=getattr(args, "id", None), **fields))
    except (ValueError, KeyError, OSError, RuntimeError) as exc:
        parser.exit(1, f"{exc}\n")


def miner():
    parser = argparse.ArgumentParser(description="Mine Vanite blocks and optionally search for an address")
    common(parser)
    parser.add_argument("--gui", action="store_true", help="open the miner and bounty marketplace")
    parser.add_argument("--backend", choices=("cpu", "gpu"), default="cpu")
    parser.add_argument("--device", default="0", help="OpenCL device index")
    parser.add_argument("--recipient", default="", help="reward address, defaults to your local wallet")
    search = parser.add_mutually_exclusive_group()
    search.add_argument("--bounty", help="search for this bounty while mining")
    search.add_argument("--prefix", help="search for a personal vanity prefix")
    args = parser.parse_args()
    try:
        from .mining_session import Options, run_session
        if args.gui:
            from .miner_gui import launch
            return launch(None, args.directory, args.rpc)
        target = SearchTarget()
        if args.bounty:
            market = BountyMarket(PUBLIC_V2, args.rpc, args.directory)
            head = market.node.tip()
            bounty = market.listing(args.bounty, head)
            if not bounty.searchable(head["height"]):
                raise ValueError("The bounty is closed or too near its refund height.")
            target.select(bounty)
        options = Options(args.prefix or "", args.rpc, args.backend, args.device,
                          args.recipient, bool(args.prefix))
        run_session(PUBLIC_V2, args.directory, options, threading.Event(),
                    lambda event: print(json.dumps(event), flush=True), target)
    except KeyboardInterrupt:
        return
    except (ValueError, KeyError, OSError, RuntimeError) as exc:
        parser.exit(1, f"{exc}\n")
