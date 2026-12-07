"""Participant commands for the Vanite public testnet."""
import argparse
import json
from pathlib import Path
import threading

from . import settings
from .bounty_market import BountyMarket, ClaimDeferred, SearchTarget
from .ledger import MIN_SEARCH_BLOCKS
from .sdk_mining import V3_NETWORK, PUBLIC_V2
from .transport import public_origin
from .public_rpc import wallet_origin


def common(parser):
    parser.add_argument("--rpc", type=public_origin, default=V3_NETWORK.default_rpc,
                        help="HTTP(S) origin of a Vanite node")
    parser.add_argument("--directory", type=Path, default=Path.home() / ".vanite-v3",
                        help="directory containing your local wallet and miner settings")


def output(value):
    print(json.dumps(value, indent=2, ensure_ascii=False))


def wallet():
    from getpass import getpass
    from .wallet_accounts import WalletAccounts, import_secret, read_secret, receiving_address
    parser = argparse.ArgumentParser(description="Manage a Vanite testnet wallet and vanity bounties")
    common(parser)
    parser.set_defaults(rpc=None)
    parser.add_argument("--wallet-rpc", type=wallet_origin, help="trusted wallet endpoint for reads and signed transactions")
    parser.add_argument("--gui", action="store_true", help="open the Vanite desktop wallet")
    parser.add_argument("--address", type=receiving_address, help="use this local signer (defaults to the original address)")
    commands = parser.add_subparsers(dest="action")
    for name in ("address", "status", "resume", "list"):
        commands.add_parser(name)
    commands.add_parser("addresses", help="list the receiving addresses in this wallet")
    commands.add_parser("new-address", help="generate an additional receiving address")
    commands.add_parser("import-key", help="import a private key from a file or hidden prompt").add_argument(
        "file", nargs="?", type=Path, help="a raw hex or Vanite JSON key file")
    commands.add_parser("export-key", help="write the selected address's raw private key to a new file").add_argument(
        "file", type=Path)
    request = commands.add_parser("create-request", help="create a fresh offline request for one vanity address")
    request.add_argument("request_directory", type=Path, help="new private directory for the owner's request")
    patterns = request.add_mutually_exclusive_group(required=True)
    patterns.add_argument("--prefix", help="owner-approved hex prefix or mask")
    patterns.add_argument("--suffix", help="owner-approved hex suffix or mask")
    receipt = commands.add_parser("recover-receipt", help="recover a direct vanity match offline")
    receipt.add_argument("request_directory", type=Path, help="owner's original request directory")
    receipt.add_argument("receipt", type=Path, help="match receipt returned by the finder")
    migrate = commands.add_parser("import-v2", help="import a standalone v2 participant wallet offline")
    migrate.add_argument("source", type=Path, help="original wallet directory or genesis-named JSON file")
    migrate.add_argument("--expect-address", help="verify the original 0x-prefixed receiving address")
    send = commands.add_parser("send")
    send.add_argument("destination")
    send.add_argument("amount", help="amount in VNTE")
    post = commands.add_parser("post", help="post a bounty with a fresh buyer key",
                               description="Post a bounty with a fresh private request for one vanity address.")
    post.add_argument("kind", choices=("prefix", "suffix"))
    post.add_argument("pattern")
    post.add_argument("amount", help="bounty principal in VNTE")
    post.add_argument("lifetime", type=int, help=f"6–1440 blocks on-chain; reference finders need at least "
                      f"{MIN_SEARCH_BLOCKS} remaining")
    post.add_argument("--allow-short-lifetime", action="store_true",
                      help="explicitly permit a protocol-valid lifetime below the reference finder's current minimum")
    show = commands.add_parser("show")
    show.add_argument("id")
    show.add_argument("--at", help="read the bounty at this canonical or archived block hash")
    for name in ("claim", "recover", "refund"):
        commands.add_parser(name).add_argument("id")
    args = parser.parse_args()
    if args.gui and args.action is not None:
        parser.error("--gui opens the desktop application. Use wallet commands separately.")
    if not args.gui and args.action is None:
        parser.error("choose a wallet command or use --gui")
    if args.address and (args.gui or args.action in ("addresses", "new-address", "import-key", "create-request", "recover-receipt", "import-v2")):
        parser.error("--address selects an existing signer for a wallet command.")
    try:
        if args.gui:
            from .desktop import launch
            return launch(args.directory, args.rpc, overrides={"wallet_rpc": args.wallet_rpc} if args.wallet_rpc else None)
        if args.action in ("create-request", "recover-receipt"):
            from . import keys
            directory = args.request_directory.expanduser().resolve()
            if args.action == "create-request":
                mask = args.prefix if args.prefix is not None else args.suffix
                from . import protocol
                protocol.mask_match(bytes(20), mask)
                keys.create(directory, mask=mask if args.prefix is not None else mask.rjust(40, "?"))
                return output({"public_request": str(directory / "public-request.json")})
            return output(keys.recover(directory / "buyer-key.json", args.receipt))
        if args.action == "import-v2":
            from .wallet_import import import_v2
            return output(import_v2(args.source, args.directory, PUBLIC_V2, args.expect_address))
        accounts = WalletAccounts(args.directory)
        if args.action == "addresses":
            return output({"addresses": accounts.addresses()})
        if args.action == "new-address":
            return output({"address": accounts.add()})
        if args.action == "import-key":
            secret = read_secret(args.file) if args.file else import_secret(getpass("Private key (hidden): "))
            return output({"address": accounts.add(secret)})
        if args.action == "export-key":
            address = accounts.export(args.address or accounts.primary(), args.file)
            return output({"address": address, "file": str(args.file)})
        directory = accounts.account(args.address) if args.address else args.directory
        if args.action == "address":
            address, _ = settings.local_wallet(directory)
            return output({"address": "0x" + address})
        market = BountyMarket(V3_NETWORK, args.rpc, directory, wallet_rpc=args.wallet_rpc or "")
        if args.action == "show":
            from .sdk_mining import rpc_hash
            ident = "0x" + rpc_hash(args.id).hex()
            if not args.at and ident in market.local_ids(buyers_only=True):
                return output(market.transact("show", ident=ident))
            at = "0x" + rpc_hash(args.at).hex() if args.at else market.node.tip()["hash"]
            return output(market.node.rpc("vanity_bounty", ident, at))
        if args.action == "list":
            head, page, cursor = market.page()
            while True:
                for item in page:
                    print(json.dumps(vars(item)))
                if not cursor:
                    return
                head, page, cursor = market.page(head, cursor)
        fields = {k: v for k, v in vars(args).items()
                  if k in {"destination", "amount", "kind", "pattern", "lifetime", "allow_short_lifetime"}}
        output(market.transact(args.action, ident=getattr(args, "id", None), **fields))
    except (ValueError, KeyError, OSError, RuntimeError) as exc:
        parser.exit(1, f"{exc}\n")


def _mine_with_auto_claim(mine, report, market, ident, queued, stop):
    from concurrent.futures import ThreadPoolExecutor

    def claim():
        while not stop.is_set():
            try:
                receipt = market.transact("auto_claim", ident=ident, cancel=stop)
            except (ClaimDeferred, OSError) as exc:
                report({"event": "auto_claim_queued", "id": ident, "reason": str(exc)})
                stop.wait(exc.retry_seconds if isinstance(exc, ClaimDeferred) else 15)
            except (ValueError, KeyError, TypeError, RuntimeError) as exc:
                report({"event": "auto_claim_paused", "id": ident, "reason": str(exc)})
                return
            else:
                if receipt:
                    report({"event": "auto_claim_paid", "id": ident, "finder": receipt["state"]["finder"]})
                return

    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="bounty-claim") as executor:
        task = executor.submit(claim) if queued else None

        def on_event(event):
            nonlocal task
            report(event)
            if event["event"] == "bounty_match" and event.get("auto_claim") and event["id"] == ident and task is None:
                task = executor.submit(claim)

        try:
            return mine(on_event)
        finally:
            stop.set()
            if task:
                task.result()


def miner():
    from .mining_session import Options, connection_arguments, connection_overrides, run_session
    parser = argparse.ArgumentParser(description="Mine Vanite blocks and optionally search for an address")
    common(parser)
    parser.set_defaults(rpc=None)
    parser.add_argument("--gui", action="store_true", help="open Vanite Desktop on the Miner tab")
    connection_arguments(parser)
    search = parser.add_mutually_exclusive_group()
    search.add_argument("--bounty", help="search for this bounty while mining")
    parser.add_argument("--auto-claim", action="store_true",
                        help="automatically claim the selected bounty when found, with a maximum fee of 1 VNTE")
    search.add_argument("--prefix", help="vanity prefix to search for while mining")
    search.add_argument("--suffix", help="vanity suffix to search for while mining")
    parser.add_argument("--public-request", metavar="FILE", help="use a friend's public request with a prefix or suffix")
    args = parser.parse_args()
    if args.auto_claim and not args.bounty:
        parser.error("--auto-claim requires --bounty ID.")
    pattern = args.suffix if args.suffix is not None else args.prefix
    kind = "suffix" if args.suffix is not None else "prefix"
    if args.public_request is not None and not args.public_request.strip():
        parser.error("--public-request needs the path to a public request file.")
    if args.public_request and (args.bounty or (not args.gui and not (pattern or "").strip())):
        parser.error("--public-request needs a direct prefix or suffix search.")
    try:
        overrides = connection_overrides(args)
        mode = overrides.get("mode")
        if mode in ("tcp", "tls") and (args.bounty or pattern is not None or args.public_request):
            parser.error("Personal and bounty searches require --mode solo or --mode search (TLS).")
        if args.gui:
            from .miner_gui import launch
            if args.bounty:
                overrides["mode"] = mode or "solo"
                if args.auto_claim:
                    overrides["auto_claim"] = True
            if pattern is not None:
                overrides.update(prefix=pattern, match_kind=kind, mode=mode or "solo")
            if pattern is not None or args.bounty is not None:
                overrides["personal_search"] = bool(pattern)
                overrides["public_request"] = ""
            if args.public_request:
                overrides.update(public_request=args.public_request, personal_search=True, mode=mode or "solo")
            return launch(None, args.directory, args.rpc, overrides=overrides, bounty_id=args.bounty)
        url = args.rpc or V3_NETWORK.default_rpc
        target = SearchTarget(auto_claim=args.auto_claim)
        queued = False
        if args.bounty is not None:
            from .sdk_mining import rpc_hash
            ident = "0x" + rpc_hash(args.bounty).hex()
            market = BountyMarket(V3_NETWORK, url if mode != "search" else "", args.directory,
                                  wallet_rpc=args.wallet_rpc or "")
            queued = args.auto_claim and ident in market.queued_claims()
            if not queued:
                target.select(market.searchable_listing(ident))
        if args.rig and not mode:
            parser.error("--rig needs a pool mode or --pool.")
        options = Options(pattern or "", url, args.backend or "cpu", args.device or "0",
                          args.recipient or "", bool(pattern), args.public_request or "", kind,
                          mode or "solo", overrides.get("pool", ""), args.rig or "", args.wallet_rpc or "",
                          auto_claim=args.auto_claim)
        stop = threading.Event()
        def mine(report):
            return run_session(V3_NETWORK, args.directory, options, stop, report, target)
        def report(event):
            print(json.dumps(event), flush=True)
        if args.auto_claim:
            return _mine_with_auto_claim(mine, report, market, ident, queued, stop)
        return mine(report)
    except KeyboardInterrupt:
        return
    except (ValueError, KeyError, OSError, RuntimeError) as exc:
        parser.exit(1, f"{exc}\n")
