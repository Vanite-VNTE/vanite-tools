"""Read account state and activity from the wallet's selected node."""
from . import protocol, settings, transport
from .chain_records import decode_block
from .sdk_mining import rpc_hash
from .public_rpc import PublicWalletNode


def pending_transaction(directory, chain):
    vault = settings.wallet_directory(directory) / "bounties" / chain.hex()
    journal = vault / ("0x" + chain.hex() + ".json")
    try:
        data = transport.decode(journal.read_bytes())
    except FileNotFoundError:
        return ""
    pending = data.get("pending")
    return "0x" + rpc_hash(pending["id"]).hex() if pending else ""


def account_state(node, address):
    head = node.tip()
    health = node.rpc("system_health")
    balance = node.rpc("vanity_account", address, head["hash"])
    protocol.uint(health["peers"], 64)
    for field in ("free", "held", "nonce"):
        protocol.uint(balance[field], 64)
    return head, health, balance


def activity_page(node, address, head, before, cancel, size=32):
    """Page backward from one selected branch. Detect a reorg before returning."""
    if isinstance(node, PublicWalletNode):
        result = node.rpc("vanity_accountActivity", address, head["hash"], before[0] if before else head["height"])
        return result["items"], result["next"]
    if before is None:
        height, block_hash = head["height"], head["hash"]
    else:
        height, block_hash = before
    rows = []
    for _ in range(min(height, size)):
        if cancel.is_set():
            return [], None
        block = node.rpc("chain_getBlock", block_hash)["block"]
        outcomes = node.rpc("vanity_outcomes", block_hash) if block["extrinsics"] else []
        row, txs = decode_block(block_hash, block, chain_id=node.chain_id, outcomes=outcomes)
        if row[0] != height:
            raise ValueError("The node returned an unexpected block height.")
        for tx in reversed(txs):
            tx_height, _, _, ident, kind, sender, recipient, amount, _, _, _, _, _ = tx
            if address not in (sender, recipient):
                continue
            if kind == "Transfer":
                if sender == recipient:
                    label = "Sent to self"
                elif sender == address:
                    label = "Sent"
                else:
                    label = "Received"
            else:
                label = kind
            rows.append((tx_height, label, amount, ident, "tx"))
        if row[4] == address:
            rows.append((height, "Mined block", None, block_hash, "block"))
        height, block_hash = height - 1, row[2]
    if node.rpc("chain_getBlockHash", head["height"]) != head["hash"]:
        raise ValueError("The selected chain changed. Reload recent activity.")
    return rows, (height, block_hash) if height else None
