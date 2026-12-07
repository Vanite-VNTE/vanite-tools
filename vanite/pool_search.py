"""Miner-owned search state for a TLS pool connection."""
from pathlib import Path
import secrets
import time

from . import keys, mining, protocol, sdk_tx, settings


class PoolSearch:
    def __init__(self, cfg, target, market, report, executor=None, bounty_node=None):
        vanity = cfg.get("vanity", {})
        self.output = Path(cfg["output_dir"])
        self.wallet = Path(cfg["personal_wallet"]) if cfg.get("personal_wallet") else None
        self.personal = mining.read_public_request(vanity["public_request"]) if vanity.get("mode") == "local" else None
        if self.personal and vanity["patterns"] != [self.personal["mask"]]:
            raise ValueError("The miner pattern differs from the owner's approved request.")
        if self.personal and not self.wallet and mining.receipt_path(self.output, self.personal).exists():
            self.personal = None
            report({"event": "friend_complete"})
        self.target, self.market, self.report = target, market, report
        self.chain = bytes.fromhex(cfg["public_chain_id"])
        self.bounty = self.finder = None
        self.check_at = 0
        self.executor, self.pending = executor, None
        self.bounty_node = bounty_node
        self.renew()

    def renew(self):
        buyer = self.bounty.buyer if self.bounty else self.personal and self.personal["public_key"]
        self.mask = self.bounty.mask if self.bounty else self.personal and self.personal["mask"]
        self.stream = mining._BuyerStream.create(buyer) if buyer else None
        base = self.stream.base if self.stream else protocol.encode(protocol.G)
        if self.bounty:
            tag = sdk_tx.work_tag(self.chain, bytes.fromhex(self.bounty.ident[2:]), self.finder, base)
        else:
            tag = secrets.token_bytes(16)
        self.fields = (base.hex(), tag.hex())

    def still_open(self, selected):
        node = self.bounty_node() if self.bounty_node else self.market.node
        head = node.tip()
        record = node.rpc("vanity_bounty", selected.ident, head["hash"])
        return selected.still_open(record, head["height"])

    def refresh(self, height=None):
        selected = self.target.get() if self.target else None
        available = selected is None or height is None or selected.searchable(height)
        now = time.monotonic()
        if self.pending and self.pending[1].done():
            checked, future = self.pending
            self.pending = None
            if selected == checked:
                try:
                    available = available and future.result()
                except (ValueError, OSError):
                    self.report({"event": "bounty_check_delayed", "id": selected.ident})
        if selected and available and (selected != self.bounty or now >= self.check_at):
            if self.executor and selected == self.bounty:
                if self.pending is None:
                    self.pending = selected, self.executor.submit(self.still_open, selected)
            else:
                available = self.still_open(selected)
            self.check_at = now + (12 if self.executor else 3)
        if selected and not available:
            self.target.finish(selected)
            self.report({"event": "bounty_unavailable", "id": selected.ident})
            selected = None
        if selected != self.bounty:
            if selected and self.finder is None:
                self.finder = bytes.fromhex(settings.local_wallet(self.market.directory)[0])
            self.bounty = selected
            self.renew()
            self.report({"event": "search_changed", "id": selected.ident if selected else None})

    def deliver(self, job, witness, offset):
        if self.bounty:
            queued = self.market.save_match(self.bounty, offset, witness["address"], job.preheader,
                                            witness["counter"], auto_claim=self.target.auto_claim.is_set())
            self.target.finish(self.bounty)
            self.report({"event": "bounty_match", "id": self.bounty.ident, "address": witness["address"],
                         "auto_claim": queued})
            self.bounty = None
        else:
            saved = mining._save_receipt(self.output, self.personal, job, self.mask, witness, offset)
            self.personal = None
            for path, receipt in saved:
                if self.wallet:
                    key = self.wallet / "requests" / receipt["buyer_point"] / "buyer-key.json"
                    keys.seal_personal_receipt(key, path)
                    _, self.personal = keys.personal_request(self.wallet, receipt["pattern"])
                self.report({"event": "vanity_match", "address": receipt["address"], "pattern": receipt["pattern"],
                             "receipt": str(path)})
            if not self.wallet:
                self.report({"event": "friend_complete"})
        self.renew()
