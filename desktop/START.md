# Start Vanite Desktop

Extract the entire archive. On Windows, launch `vanite-desktop.exe`. On Linux,
run `./vanite-desktop` from the extracted folder in a graphical desktop session.

You can use the wallet, join the pool and search bounties without installing a node. Desktop signs transactions locally and connects to `https://rpc.vanite.org` for balances, bounty listings, transfers and claims. [Public RPC status](https://rpc.vanite.org/readyz)

## Run the optional full node

Open **Full node** and choose **Start node**. Desktop includes Vanite Node v0.3.0. The page shows its validated block height, peer target, connections and log. The first sync downloads the chain. Later starts reuse that database. Choose **Choose folder…** while the node is stopped to select another disk. By default the public chain lives under `~/.vanite-v3/full-node/public-v3/data`, independently of your wallet folder.

When **Synced** appears, Desktop automatically uses the node for balances, transfers, bounty discovery and claims, and solo work. Solo mining started during sync waits for the local node. An active solo miner finishes its batch before switching. Pool modes continue to get work from the selected Stratum server. Closing Desktop shuts down the node it started. After stopping the node, wallet requests return to the connection saved under **Full node → Connections…**. That dialog also lets you choose a separate solo mining node.

## Wallet and mining

The **Wallet** tab shows your receiving address, balances, recent account
activity and the status of pending transactions. Use **Wallet files** to open
or create a wallet, import a Vanite key, or create and restore an encrypted
backup. Your working keys are private files on disk. Each direct request has a single owner copy and one delivered key. Portable wallet backups include completed personal requests.

In **Miner**, choose **Pool (TLS)** to join the 0% fee public pool over an encrypted connection, **Pool (TCP)** to use its plain TCP port, or **Solo** to mine blocks with a node. The pool URLs are prefilled. Choose CPU or GPU and press **Start mining**. GPU mode requires an OpenCL driver. Pool mining uses your active wallet’s receiving address unless you enter another reward address. Watch **Accepted shares**, then look up the address on the [pool dashboard](https://pool.vanite.org/).

You can also launch Desktop directly into mining with `vanite-desktop --start-mining --mode tls --backend gpu --device 0`. A normal launch waits for you to press **Start mining**.

Choose **Pool + search (TLS)** to earn pool shares while searching on `stratum+tls://pool.vanite.org:3444`. Enable **Search for a vanity address** and enter your prefix or suffix, or load a friend’s public request. The owner recovers a matched address with the saved receipt. For a bounty, open **Bounties**, choose an open listing and click **Search selected**. Once a match is saved, choose **Claim match** from the same wallet. Pool shares count toward the same PPLNS payout as ordinary mining. A successful claim pays the finder wallet separately.

Solo mode also supports these searches. In **Bounties**, you can browse, post, search, claim and recover keys
for paid listings. Each posting creates a fresh buyer key. Recovering a bounty
again returns the first address you recovered from it. Post a new bounty for
another address. Turn on **Include closed** to browse claimed and expired listings.

To claim automatically in **Solo** or **Pool + search (TLS)**, enable **Bounties → Auto-claim matches**.
Desktop remembers this setting for the current wallet and network. When your miner saves a new bounty match,
your finder wallet signs and submits the claim in the background. Keep enough test VNTE in that wallet for the
network fee, capped at 1 VNTE per claim. The Bounties page shows when the chain confirms payment.
Turning the setting off pauses queued claims. When enabled again, Desktop picks up eligible saved work.
If a claim needs review, the match stays in your wallet for **Claim match** or **Wallet → Resume pending**.

For a private CPU rehearsal, set `VANITE_NETWORK=local-v3` before launching Desktop. Its bundled node uses a separate chain directory. For an isolated review, launch with `--directory PATH_TO_TEST_WALLET --node-directory PATH_TO_TEST_CHAIN`. Use Alt+1 through Alt+4 to switch between Wallet, Miner, Bounties and Full node.
