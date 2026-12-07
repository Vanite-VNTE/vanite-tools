# Vanite Desktop and reference tools

## Vanite Desktop

Desktop and the CLI use `~/.vanite-v3` and pin the public v3 genesis `0x0d07c2c24eba3c6adebcfa2145a63edcf60dc0a573f5483560eeedcfacfe49d1`. Wallets sign on your machine. By default, `https://rpc.vanite.org` serves balances, bounty listings and signed transactions. You can send VNTE, post and claim bounties, and mine with the pool on a machine without a node. [Public RPC status](https://rpc.vanite.org/readyz)

In Vanite Desktop 0.8.0, open **Full node** and choose **Start node** to run the included v0.3.0 node. Once it confirms the public testnet genesis and catches up to peers, wallets, bounties and solo mining automatically use its loopback RPC. Pool work stays on the selected Stratum connection. **Full node → Connections…** configures the wallet and solo connections used when the bundled node is offline. For a private CPU rehearsal, set `VANITE_NETWORK=local-v3` before launching Desktop. [Desktop guide](desktop/START.md) · [Windows and Linux downloads](https://github.com/Vanite-VNTE/vanite-tools/releases/tag/v0.8.0)

- **Wallet** shows the selected address’s balances, activity and pending transactions.
  Use **Manage addresses** to create an address, import a private key from text or a file,
  or export the selected key to a new `.hex` file. Confirm the sending address, recipient and fee before sending.
- **Wallet files** opens and creates wallets, imports an older v2 wallet,
  and backs up all addresses together with password encryption. Restore into a
  new folder and verify the addresses. Keep your working wallet and
  any separately created friend-request folders private.
- **Miner** supports solo and pooled mining on CPU and OpenCL GPU. Choose **Pool + search (TLS)** to earn shares while searching, **Pool (TLS)** or **Pool (TCP)** for ordinary pool mining, or **Solo** to mine through a node. Set the reward address or use the active wallet. In solo or pool search mode you can search for a personal or friend's prefix or
  suffix. Use **My requests** to create a public request and
  recover a returned receipt.
- **Bounties** lets you browse, post, search and claim. It hides paid and
  expired jobs by default. Use **Include closed** to view closed
  jobs or recover your key from a paid bounty. Enable **Auto-claim matches**
  to have the finder wallet sign and submit new matches while mining continues.
  The setting defaults to off for each finder address and network. Each claim has a maximum fee of 1 test VNTE.

For command-line wallet use, `vanite-wallet addresses` lists the local addresses and `vanite-wallet new-address` creates one.
Use `vanite-wallet import-key` for a hidden prompt or `vanite-wallet import-key KEY_FILE` to import from disk.
Use `vanite-wallet --address 0x… export-key NEW_FILE.hex` to save one raw private key. The same `--address` option selects the signer for `status`, `send` and bounty transactions. Commands default to the original address so existing scripts keep their signer.

From a source installation, use `vanite-desktop`, `vanite-wallet --gui`, or
`vanite-miner --gui`. See the [packaging instructions](desktop/BUILD.md) to build
the portable archive.

## Reference commands

The miner searches for blocks and optional vanity addresses. The wallet manages test VNTE and bounty settlement through the public RPC. Solo mining and the command-line explorer default to the local node at `http://127.0.0.1:9946`. [Node software](https://github.com/Vanite-VNTE/vanite-node) · [Protocol](https://github.com/Vanite-VNTE/vanite-docs)

## Installation

Use Python 3.11 or newer. Tk is needed for the desktop interfaces. On Debian install `python3-tk`. In a Python virtual environment, run `python -m pip install .`. You can also run the applications as `python -m vanite wallet`, `python -m vanite miner` and `python -m vanite explorer` from the source directory.

The Windows and Linux x86-64 release kits include the native CPU/OpenCL worker in `bin/`. From the extracted kit, install with `python -m pip install .` in an active virtual environment. This installs the matching worker alongside the commands. You can then run `vanite-miner --gui` or `python -m vanite miner --gui` from any directory in that environment. GPU mode needs the device vendor's OpenCL driver. [Tools releases](https://github.com/Vanite-VNTE/vanite-tools/releases)

For a source checkout, build the worker with Rust 1.95 or later. Running the module in the checkout finds the built worker. For a source-only Python installation, set `VANITE_WORKER` to the executable's full path or place it on PATH.

~~~sh
cargo build --manifest-path worker/Cargo.toml --locked --release
~~~

## Miner

~~~sh
vanite-miner --gui
vanite-miner --mode solo --backend cpu
vanite-miner --mode tls --backend gpu --device 0 --rig rig1
vanite-miner --mode tcp --backend cpu
vanite-miner --mode search --backend gpu --device 0 --prefix cafe
vanite-miner --mode search --suffix bead --public-request public-request.json
vanite-miner --mode search --bounty 0x<opening-id>
vanite-miner --mode search --bounty 0x<opening-id> --auto-claim
vanite-miner --backend gpu --device 0 --bounty 0x<opening-id>
~~~

Block-only mining needs no address pattern. The GPU checks both predicates when a bounty is selected. The GUI marketplace lists and pages through jobs, shows the buyer's pattern and expiry, and lets the finder save a match and claim it. Use Ctrl+C to stop the command-line miner. `--recipient` sets the block reward address. Bounty payouts use the finder account bound to the work and the signed claim.

Pool mode defaults to `stratum+tls://pool.vanite.org:3443` or `stratum+tcp://pool.vanite.org:3333`. Set `--pool URL` to use another `vanite/1` endpoint. The scheme selects the transport. TLS verifies the hostname and certificate. The miner submits shares under the public receiving address from `--recipient` or the local wallet, with an optional rig label. Accepted and rejected shares appear in the miner. Enter your receiving address on the dashboard to see pool credit and payouts. [Pool dashboard](https://pool.vanite.org/) · [Pool guide](https://github.com/Vanite-VNTE/vanite-docs/blob/main/POOL.md)

Custom jobs use `--mode search` and default to `stratum+tls://pool.vanite.org:3444` with the `vanite/search/1` profile. Your miner chooses the search and verifies the blinded public base and work tag on every job. Wallet keys stay on your computer. The pool credits shares to your payout address under PPLNS. Use `vanite-wallet list` to find an opening, then run `vanite-miner --mode search --bounty 0x<opening-id>`. Add `--auto-claim` to submit a new match in the background. Restart with the same bounty ID, wallet and flag to resume a queued claim. For a manual claim, run `vanite-wallet claim 0x<opening-id>` from the finder wallet. A successful claim pays the finder. Personal and friend searches use only the TLS pool connection.

With `--gui`, explicit mode, pool and worker settings override saved settings. Use `--prefix HEX` or `--suffix HEX` for a personal search, or `--bounty ID` for an open listing. Review the settings and press **Start mining**.

### Search for a friend

1. **Owner.** Run `vanite-wallet create-request my-request --prefix cafe` offline. Send the finder only `my-request/public-request.json` with its approved pattern. Keep the original folder private. It holds your recovery key.
2. **Finder.** Run `vanite-miner --mode search --prefix cafe --public-request public-request.json`, substituting the owner's prefix and file. This earns pool shares at your payout address. To earn solo block rewards through your node, use `--mode solo` in the same command. When the miner reports a match, send the owner the `receipt-….json` file at the path printed in the `vanity_match` event. Ctrl+C stops the miner.
3. **Owner.** Run `vanite-wallet recover-receipt my-request receipt-….json` with the actual receipt filename. Your wallet verifies the address and saves its private key inside your original folder. Creation and recovery work offline. This direct search has no bounty or fee.

In the desktop miner, **My requests → Create public request…** creates the owner's folder. The finder uses **Choose file…**, enters the prefix, and starts mining. Under **Vanity matches**, **Copy receipt path** identifies the file to send back. The owner uses **My requests → Recover returned receipt…** to recover the key. Clear the friend request field to search for your own address again.

## Wallet

~~~sh
vanite-wallet address
vanite-wallet status
vanite-wallet send 0x<recipient> 2.5
vanite-wallet post prefix cafe 5 720
vanite-wallet list
vanite-wallet show 0x<opening-id>
vanite-wallet claim 0x<opening-id>
vanite-wallet recover 0x<opening-id>
vanite-wallet resume
~~~

Amounts are in VNTE with eight decimal places. A signed SDK transaction pays a weight and length fee. The wallet approves at most one VNTE per transaction. An opening locks at least one VNTE for 6–1,440 blocks. Reference finders allow three opening confirmations and three blocks of inclusion margin. The standard wallet recommends at least seven blocks. The `post --allow-short-lifetime` option accepts a six-block listing.

The wallet signs a claim on your machine. The configured wallet RPC receives the signed claim, including the match offset, when it quotes the fee. Use your own synced node as the wallet RPC to obtain that quote locally. Network peers can read the offset after broadcast, and the finder gets paid when the claim succeeds on the selected chain. [Public wallet RPC and node settings](https://github.com/Vanite-VNTE/vanite-docs/blob/main/TESTNET.md#public-wallet-rpc)

The runtime automatically refunds due bounties in bounded batches. With your own node, `vanite-wallet --wallet-rpc http://127.0.0.1:9946 refund ID` can settle a due record immediately upon inclusion. `recover ID` uses the buyer's journal and archive state to recover an address after pruning. `show ID --at BLOCK_HASH` reads an archived record.

The desktop and CLI generate a fresh buyer key for every bounty you post. The first time you recover a paid bounty, the wallet saves the verified address in its journal before exporting the spending key. Recovering again returns that same address, even if you move the exported file or the chain later selects another receipt. `vanite-wallet show ID` labels the wallet's saved choice as `selected_address`. Resume an interrupted posting from the same wallet. Post a new bounty for each additional address. Keep one active copy of the wallet when restoring a backup made before recovery.

A direct request delivers one address. Personal mining creates a new buyer secret for each result. Backups include delivered personal keys and leave unfinished requests on their originating computer. Keep one authoritative copy of a friend's private request. Two independently restored copies of an unused split key could accept different receipts. If a v2 request directory contains several `vanity-*.hex` exports, exposure of one final key and the corresponding offset can compromise other addresses from that request.

### Reusing a v2 wallet

Stop the old wallet and make a private backup of its entire directory. New wallets use an owner-only wallet directory. When restoring existing files, check the folder and backup permissions yourself (mode `0700` for private directories on Linux, or an owner-only Windows ACL). Account secrets, buyer keys and finder offsets are stored in plaintext.

- **Desktop wallet.** If the original directory contains `wallet/buyer-key.json`, use `vanite-wallet --directory OLD_DIRECTORY address` and verify the receiving address. If the old directory also contains a standalone wallet, select the desktop wallet explicitly with `--directory OLD_DIRECTORY/wallet`.
- **Standalone participant wallet.** The original directory contains a `0x…json` file named for the v2 genesis hash. Import into a fresh directory with the command below. It verifies the keys and copies the original journal, including buyer keys, finder offsets and any pending signed transaction. Import runs offline. The v2 journal stays under its original genesis. The v3 ledger starts with fresh balances and nonces.

~~~sh
vanite-wallet --directory NEW_DIRECTORY import-v2 OLD_DIRECTORY --expect-address 0xYOUR_ADDRESS
vanite-wallet --directory NEW_DIRECTORY address
~~~

Compare the result with the original receiving address before using `NEW_DIRECTORY` for the wallet or miner.

## Explorer

The local web explorer indexes blocks, addresses, transactions and bounties. [Run the v3 explorer](web/README.md)

~~~sh
vanite-explorer gui
vanite-explorer overview
vanite-explorer recent
vanite-explorer block 1
vanite-explorer account 0x<address>
vanite-explorer bounty 0x<opening-id>
~~~

An account lookup shows spendable and held VNTE at the reported block. A block lookup accepts a height or hash and returns the header, extrinsics and whether the block belongs to the selected branch. Use `--rpc URL` before the explorer command to select another trusted node.

Project files carry the MIT license. The OpenCL worker includes upstream kernel notices under `worker/vendor/vanity-pro/`.
