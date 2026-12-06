# Vanite testnet web explorer

The explorer indexes canonical blocks from genesis, decodes native transfers and bounty actions, and serves HTML and a read-only JSON API. Each address or bounty lookup pins the node's state to the indexed block hash. A chain reorganization removes disconnected transactions and replaces the affected blocks.

## Run locally

Use Python 3.11 or later and a synced public v3 archive node. Give v3 its own index file or Docker volume. For the private rehearsal chain, set `VANITE_NETWORK=local-v3` in the explorer process. From the root of vanite-tools, run

~~~sh
python -m pip install --require-hashes -r web/requirements.txt
python -m web.server
~~~

Open http://127.0.0.1:8080. The default RPC origin is http://127.0.0.1:9946. Set `VANITE_RPC`, `VANITE_INDEX`, `VANITE_BIND`, or `PORT` to override the origin, database file, listening address, or web port. The index starts backfilling on launch and survives restarts.

## Docker and Cloudflare Tunnel

Build from the repository root. The Compose service uses two existing Docker networks and stores SQLite in its own volume.

~~~sh
docker build -f web/Dockerfile -t vanite-explorer:local .
VANITE_TRUSTED_PROXY=your_ingress_proxy_ip NODE_NETWORK=your_node_network TUNNEL_NETWORK=your_connector_network \
  docker compose -f web/compose.yaml up -d
~~~

For proxied traffic, set `VANITE_TRUSTED_PROXY` to the exact connecting proxy IP and configure that proxy to replace the forwarded client address. Waitress accepts one trusted hop. The explorer groups IPv6 clients by /64, allows a burst of six state lookups per client, and replenishes one lookup every four seconds. Indexed blocks and transactions use SQLite.

The default upstream is `http://node:9946`. Set `VANITE_RPC` if the node uses a different Docker service name. Point the tunnel's published application at `http://vanite-explorer:8080`. Both endpoints use private Docker networking. Port 8080 serves the explorer and port 9946 belongs to the node.

Set `EXPLORER_WEB_IMAGE` to update the web service independently of the faucet worker.

## Testnet faucet

Open **Faucet** in the explorer to request 100 test VNTE for a receiving address. A successful payout starts a rolling 24-hour cooldown for that IP. Visitors sharing a public IP share its allowance. The claim receipt tracks the transfer through inclusion and two further blocks. Unfunded and failed requests leave the allowance available.

The Compose stack starts a payout worker on the node network. It generates a fresh secp256k1 key in the persistent `faucet-key` volume on first use. Only the worker mounts that volume. Fund the public address shown on `/faucet` with test VNTE for payouts and SDK fees. Back up the key and `faucet-claims` volumes together and retain them across deployments. The worker checks the selected genesis, runtime, fee and account balance before sending. It journals the exact signed transaction before broadcast so a restart can resume it.

The web process keeps keyed IP hashes in the claims database. Completed claims release their IP hash after 24 hours and receipts expire after seven days. For the public deployment, configure the exact tunnel IP in `VANITE_TRUSTED_PROXY`. Faucet forms require the forwarded address resolved by Waitress from that trusted connection. A standalone read-only explorer can omit `VANITE_FAUCET_DB`.

## Public endpoints

### Wallet JSON-RPC

Wallets submit one JSON-RPC 2.0 request per HTTPS `POST /` to `https://rpc.vanite.org`. They can read the selected tip, account balances and activity, bounded bounty pages, inclusion status and fees. The gateway relays signed v3 transfers, bounty openings and finder claims. The wallet signs locally. The node validates each transaction and charges its usual network fee. `GET /readyz` reports the selected height, genesis and sync status. [Wallet RPC methods and example](https://github.com/Vanite-VNTE/vanite-docs/blob/main/TESTNET.md#public-wallet-rpc) · [Public RPC status](https://rpc.vanite.org/readyz)

Deploy `wallet-rpc.compose.yaml` as a separate stack on the explorer host. Set `WALLET_RPC_IMAGE` to the verified image, `EXPLORER_INDEX_VOLUME` to the canonical index volume, `NODE_NETWORK` and `VANITE_RPC` to the internal validating node, and `TUNNEL_NETWORK` and `VANITE_TRUSTED_PROXY` to the connector network and its exact IP. The gateway mounts the index read-only. Publish the hostname through Cloudflare Tunnel to `http://vanite-wallet-rpc:8080`. The gateway bounds individual requests, per-client traffic, bounty page sizes and upstream node calls.

### Explorer HTTP API

The [Bounties page](https://explorer.vanite.org/bounties) opens with **Open** selected. Choose **All statuses** for the full history. A successful finder claim is **Claimed**, including after the deadline. An unclaimed bounty becomes **Expired** at its opening height plus its term. The chain normally returns its funds during automatic cleanup. **Refunded** identifies an unclaimed bounty settled by an explicit successful refund transaction.

The **Network** tab shows the next block's difficulty and averages over the latest 60, 360 or 1,440 mined blocks. The default is 360. It derives each block's ASERT target from the indexed parent timestamp and height using the selected chain's genesis schedule. Difficulty is the node's integer block work, `floor(2^160 / (target + 1))`. Estimated network hashrate divides the sum of that work by the actual elapsed block time. Charts group consecutive blocks and recompute each group's rate from its work and time. Values use decimal hash units with two decimal places. Genesis contributes a starting time.

| Path | Result |
| --- | --- |
| `/api/status` | Indexed height, node height, genesis, peers, last contact, and issuance |
| `/api/network?blocks=360` | Indexed tip hash, observed block count, elapsed seconds, estimated hashes per second, next and mean difficulty, and chart samples. Exact total work and next difficulty are decimal integer strings in hashes. |
| `/api/blocks`, `/api/transactions` | Canonical blocks or included transactions, newest first |
| `/api/bounties` | Bounty openings with a `status` at the indexed head, newest first. The API defaults to all statuses. The `status` parameter accepts `open`, `claimed`, `expired`, `refunded`, or `all`. Keep the filter when following a cursor. |
| `/api/block/{height-or-hash}` | Header roots, reward address, time, and included transactions |
| `/api/tx/{hash}` | Transaction by SDK extrinsic hash or native Vanite transaction ID |
| `/api/address/{address}` | Spendable and held atoms, nonce, recent transfers or bounty actions, and blocks mined |
| `/api/bounty/{opening-id}` | Ledger `status`, explorer `listing_status`, reward, funder, lifetime bounds, and activity |
| `/api/search?q={value}` | Matching resource links, including both records when a bounty ID is also a transaction ID |

Amounts in the API are decimal strings in atoms. One VNTE is 100,000,000 atoms. For lists, pass the returned `next` value as `?before=`; an empty cursor ends pagination. `/healthz` checks the web process. `/readyz` returns HTTP 200 when the node has a peer, is synced, and the index is within one block of the recently observed head. During a node outage, indexed data remains browsable and the overview shows the time of the last successful check.
