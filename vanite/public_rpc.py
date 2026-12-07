"""Wallet and bounty connections for public and private v3 networks."""
import ipaddress
import re
from urllib.parse import urlsplit

from . import sdk_tx, transport
from .sdk_mining import PUBLIC_V3, SdkMiningNode, rpc_hash

PUBLIC_RPC = "https://rpc.vanite.org"
PAGE = 24
STORAGE_PREFIX = "0x" + "a37f719efab16103103a0c8c2c784ce1" * 2


def wallet_origin(value):
    origin = transport.public_origin(value)
    uri = urlsplit(origin)
    if uri.scheme == "http" and uri.hostname != "localhost":
        try:
            loopback = ipaddress.ip_address(uri.hostname).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise ValueError("Use HTTPS for a remote wallet RPC or HTTP on loopback.")
    return origin


def default_wallet_rpc(network):
    return PUBLIC_RPC if network == PUBLIC_V3 else network.default_rpc


def wallet_connection(network, url=""):
    origin = wallet_origin(url or default_wallet_rpc(network))
    if origin == PUBLIC_RPC and network == PUBLIC_V3:
        return PublicWalletNode(origin, network.chain_id)
    return SdkMiningNode(origin, network.chain_id)


class PublicWalletNode(SdkMiningNode):
    # The gateway can be catching up to a reorg or limiting requests.
    retryable_rpc_codes = (-32001, -32005)

    def rpc(self, method, *params):
        if method == "author_pendingExtrinsics":
            raise ValueError("Look up the signed transaction by its hash.")
        try:
            result = super().rpc(method, *params)
        except OSError as exc:
            raise ConnectionError(f"Wallet RPC at {self.url}: {exc}") from exc
        except ValueError as exc:
            raise ValueError(f"Wallet RPC at {self.url}: {exc}") from exc
        if method == "author_submitExtrinsic":
            expected = "0x" + sdk_tx.digest(bytes.fromhex(params[0][2:])).hex()
            if result != expected:
                raise ValueError("The wallet RPC acknowledged a different transaction.")
        return result

    def inclusion(self, txid, head):
        return self.rpc("vanity_transactionInclusion", txid, head)

    def pending(self, wire):
        txid = "0x" + sdk_tx.digest(bytes.fromhex(wire[2:])).hex()
        return self.rpc("vanity_transactionPending", txid) is True

    def bounty_page(self, head, cursor):
        page = self.rpc("vanity_listBounties", head["hash"] if head else None, cursor)
        at = page["head"]
        rpc_hash(at["hash"])
        if (at["genesis"] != "0x" + self.chain_id.hex() or type(at["height"]) is not int or at["height"] < 0
                or head and (at["height"], at["hash"]) != (head["height"], head["hash"])
                or not isinstance(page["items"], list) or len(page["items"]) > PAGE):
            raise ValueError("Invalid bounty page from the wallet RPC.")
        next_key = page.get("next")
        if next_key is not None and (not isinstance(next_key, str)
                or not re.fullmatch(STORAGE_PREFIX + "[0-9a-f]{96}", next_key)
                or len(page["items"]) != PAGE or next_key <= (cursor or STORAGE_PREFIX)):
            raise ValueError("Invalid bounty continuation from the wallet RPC.")
        return page
