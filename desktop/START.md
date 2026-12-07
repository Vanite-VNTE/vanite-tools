# Start Vanite Desktop

Extract the entire archive. On Windows, launch `vanite-desktop.exe`. On Linux,
run `./vanite-desktop` from the extracted folder in a graphical desktop session.

You can use the wallet, join the pool and search bounties without installing a node. Desktop signs transactions locally and connects to `https://rpc.vanite.org` for balances, bounty listings, transfers and claims. [Public RPC status](https://rpc.vanite.org/readyz)

## Run the optional full node

Open **Full node** and choose **Start node**. Desktop includes Vanite Node v0.3.0. The page shows its validated block height, peer target, connections and log. The first sync downloads the chain. Later starts reuse that database. Choose **Choose folder…** while the node is stopped to select another disk. By default the public chain lives under `~/.vanite-v3/full-node/public-v3/data`, independently of your wallet folder.

When **Synced** appears, Desktop automatically uses the node for balances, transfers, bounty discovery and claims, and solo work. Solo mining started during sync waits for the local node. An active solo miner finishes its batch before switching. Pool modes continue to get work from the selected Stratum server. Closing Desktop shuts down the node it started. After stopping the node, wallet requests return to the connection saved under **Full node → Connections…**. That dialog also lets you choose a separate solo mining node.

## Wallet and mining

Use the **Wallet address** dropdown to choose which address receives and sends funds. The balances, activity and pending transaction belong to that address. Desktop remembers your selection. An existing wallet opens with its original address and history.

Under **Manage addresses**, choose **New address** to generate another key, **Import private key…** to paste a 64-digit hex key, or **Import key file…** to open a raw hex or Vanite JSON key export. Importing an address you already own selects it. **Export private key…** writes the selected address’s key to a new, unencrypted `.hex` file. Anyone with that file can spend from that address.

Use **Wallet files → Back up wallet…** to save all addresses and their bounty and transaction records for this network in one password-encrypted backup. Restore it into a new folder. Portable backups also include completed personal requests. Keep separately created friend-request folders private.

In **Miner**, choose **Pool (TLS)** to join the 0% fee public pool over an encrypted connection, **Pool (TCP)** to use its plain TCP port, or **Solo** to mine blocks with a node. The pool URLs are prefilled. Choose CPU or GPU and press **Start mining**. GPU mode requires an OpenCL driver. Pool mining uses your active wallet’s receiving address unless you enter another reward address. Watch **Accepted shares**, then look up the address on the [pool dashboard](https://pool.vanite.org/).

You can also launch Desktop directly into mining with `vanite-desktop --start-mining --mode tls --backend gpu --device 0`. A normal launch waits for you to press **Start mining**.

Choose **Pool + search (TLS)** to earn pool shares while searching on `stratum+tls://pool.vanite.org:3444`. Enable **Search for a vanity address** and enter your prefix or suffix, or load a friend’s public request. The owner recovers a matched address with the saved receipt. For a bounty, open **Bounties**, choose an open listing and click **Search selected**. Once a match is saved, choose **Claim match** from the same wallet. Pool shares count toward the same PPLNS payout as ordinary mining. A successful claim pays the finder wallet separately.

Solo mode also supports these searches. In **Bounties**, you can browse, post, search, claim and recover keys
for paid listings. Each posting creates a fresh buyer key. Recovering a bounty
again returns the first address you recovered from it. Post a new bounty for
another address. Turn on **Include closed** to browse claimed and expired listings.

To claim automatically in **Solo** or **Pool + search (TLS)**, enable **Bounties → Auto-claim matches**.
Desktop remembers this setting for the finder address and network. Switching the spending address during mining keeps current work and its claims with the original finder. New sessions use the selected address by default. When your miner saves a new bounty match,
your finder wallet signs and submits the claim in the background. Keep enough test VNTE in that wallet for the
network fee, capped at 1 VNTE per claim. The Bounties page shows when the chain confirms payment.
Turning the setting off pauses queued claims. When enabled again, Desktop picks up eligible saved work.
If a claim needs review, the match stays in your wallet for **Claim match** or **Wallet → Resume pending**.

For a private CPU rehearsal, set `VANITE_NETWORK=local-v3` before launching Desktop. Its bundled node uses a separate chain directory. For an isolated review, launch with `--directory PATH_TO_TEST_WALLET --node-directory PATH_TO_TEST_CHAIN`. Use Alt+1 through Alt+4 to switch between Wallet, Miner, Bounties and Full node.
