"""Browse public Vanite blocks, addresses, and bounties."""
import argparse
import json
import queue
import re
import threading

from .bounty_market import coins
from .sdk_mining import V3_NETWORK, SdkMiningNode, rpc_hash
from .transport import public_origin


class Explorer:
    def __init__(self, url):
        self.node = SdkMiningNode(url, V3_NETWORK.chain_id)

    def query(self, kind, value=None):
        tip = self.node.tip()
        head = tip["hash"]
        rpc = self.node.rpc
        if kind == "overview":
            return {"height": tip["height"], "hash": head, "genesis": tip["genesis"],
                    "health": rpc("system_health"), "issuance": rpc("vanity_issuance", tip["height"], head)}
        if kind == "account":
            if not re.fullmatch(r"0x[0-9a-fA-F]{40}", value or ""):
                raise ValueError("Enter a 0x-prefixed, 20-byte address.")
            account = rpc("vanity_account", value, head)
            return {"address": value, "block": head, "spendable_VNTE": coins(account["free"]),
                    "held_VNTE": coins(account["held"]), "nonce": account["nonce"]}
        if kind == "bounty":
            ident = "0x" + rpc_hash(value).hex()
            result = rpc("vanity_bounty", ident, head)
            if result is None:
                raise ValueError("No bounty with this ID at the selected head.")
            return {"id": ident, "block": head, "reward_VNTE": coins(result["amount"]), **result}
        if kind == "block":
            if re.fullmatch("[0-9]{1,20}", value or ""):
                number = int(value)
                if number > tip["height"]:
                    raise ValueError("This height is ahead of the selected chain.")
                head = rpc("chain_getBlockHash", number)
            else:
                head = "0x" + rpc_hash(value).hex()
            result = rpc("chain_getBlock", head)
            if result is None:
                raise ValueError("This node has no block with that hash.")
            block = result["block"]
            height = int(block["header"]["number"], 16)
            return {"height": height, "hash": head, "selected": rpc("chain_getBlockHash", height) == head,
                    "extrinsic_count": len(block["extrinsics"]), **block}
        # Follow parent links so a refresh observes one coherent branch across a reorganization.
        blocks = []
        for _ in range(min(12, tip["height"] + 1)):
            block = rpc("chain_getBlock", head)["block"]
            header = block["header"]
            blocks.append({"height": int(header["number"], 16), "hash": head,
                           "extrinsics": len(block["extrinsics"])})
            head = header["parentHash"]
        return blocks


def window(explorer):
    import tkinter as tk
    from tkinter import ttk
    from tkinter.scrolledtext import ScrolledText

    root = tk.Tk()
    root.title("Vanite Explorer")
    root.geometry("880x560")
    frame = ttk.Frame(root, padding=18)
    frame.pack(fill="both", expand=True)
    frame.columnconfigure(1, weight=1)
    frame.rowconfigure(3, weight=1)
    ttk.Label(frame, text="Vanite Explorer", font=("TkDefaultFont", 19, "bold")).grid(
        row=0, column=0, columnspan=2, sticky="w")
    ttk.Label(frame, text="Public testnet  ·  VNTE").grid(row=0, column=2, sticky="e")
    mode = ttk.Combobox(frame, values=("Recent blocks", "Network", "Block", "Address", "Bounty"),
                        state="readonly", width=16)
    mode.current(0)
    mode.grid(row=1, column=0, padx=(0, 8), pady=(15, 5))
    search = ttk.Entry(frame)
    search.grid(row=1, column=1, sticky="ew", padx=(0, 8))
    status = tk.StringVar()
    ttk.Label(frame, textvariable=status).grid(row=2, column=0, columnspan=3, sticky="w", pady=(3, 8))
    result = ScrolledText(frame, wrap="char", font=("TkFixedFont", 11), padx=10, pady=10)
    result.grid(row=3, column=0, columnspan=3, sticky="nsew")
    result.configure(state="disabled")
    mapped = {"Recent blocks":"recent", "Network":"overview", "Block":"block", "Address":"account", "Bounty":"bounty"}
    finished = queue.Queue()
    loading = False

    def guidance(*_):
        needs_value = mode.get() in ("Block", "Address", "Bounty")
        search.configure(state="normal" if needs_value else "disabled")
        status.set({"Block":"Enter a block height or hash.", "Address":"Enter a 0x-prefixed address.",
                    "Bounty":"Enter a bounty ID."}.get(mode.get(), explorer.node.url))
        if needs_value:
            search.focus_set()

    def lookup(*_):
        nonlocal loading
        if loading:
            return
        kind, value = mapped[mode.get()], search.get().strip()
        def read():
            try:
                data = explorer.query(kind, value)
                if kind == "recent":
                    text = "Height   Extrinsics   Block hash\n\n" + "\n".join(
                        f"{b['height']:>6}   {b['extrinsics']:>10}   {b['hash']}" for b in data)
                else:
                    text = json.dumps(data, indent=2)
                finished.put((text, explorer.node.url))
            except (ValueError, OSError, KeyError, TypeError) as exc:
                finished.put(("", str(exc)))
        loading = True
        button.configure(state="disabled")
        mode.configure(state="disabled")
        status.set("Reading the selected chain…")
        threading.Thread(target=read, daemon=True).start()
        root.after(80, show_result)

    def show_result():
        nonlocal loading
        try:
            text, note = finished.get_nowait()
        except queue.Empty:
            root.after(80, show_result)
            return
        result.configure(state="normal")
        result.delete("1.0", "end")
        result.insert("1.0", text)
        result.configure(state="disabled")
        status.set(note)
        loading = False
        mode.configure(state="readonly")
        button.configure(state="normal")

    button = ttk.Button(frame, text="Look up", command=lookup)
    button.grid(row=1, column=2, sticky="ew")
    mode.bind("<<ComboboxSelected>>", guidance)
    search.bind("<Return>", lookup)
    guidance()
    lookup()
    root.mainloop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rpc", type=public_origin, default=V3_NETWORK.default_rpc)
    commands = parser.add_subparsers(dest="kind")
    for name in ("gui", "recent", "overview"):
        commands.add_parser(name)
    for name in ("block", "account", "bounty"):
        commands.add_parser(name).add_argument("value")
    args = parser.parse_args()
    explorer = Explorer(args.rpc)
    if args.kind == "gui":
        return window(explorer)
    try:
        print(json.dumps(explorer.query(args.kind or "overview", getattr(args, "value", None)), indent=2))
    except (OSError, KeyError, TypeError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
