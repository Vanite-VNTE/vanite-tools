# Start Vanite Desktop

Extract the entire archive. On Windows, launch `vanite-desktop.exe`. On Linux,
run `./vanite-desktop` from the extracted folder in a graphical desktop session.

You can use the wallet, join the pool and search bounties without installing a node. Desktop signs transactions locally and connects to `https://rpc.vanite.org` for balances, bounty listings, transfers and claims. [Public RPC status](https://rpc.vanite.org/readyz)

For solo mining, start the v0.3.0 node with `--chain public-v3 --no-mdns`. The public genesis is `0x0d07c2c24eba3c6adebcfa2145a63edcf60dc0a573f5483560eeedcfacfe49d1`. In **Node settings**, you can select separate solo mining and wallet RPC addresses. Use `http://127.0.0.1:9946` for your own node. GPU mining needs an OpenCL driver.
CPU mode works with the worker in the archive.

The **Wallet** tab shows your receiving address, balances, recent account
activity and the status of pending transactions. Use **Wallet files** to open
or create a wallet, import a Vanite key, or create and restore an encrypted
backup. Your working keys are private files on disk. Each direct request has a single owner copy and one delivered key. Portable wallet backups include completed personal requests.

In **Miner**, choose **Pool (TLS)** to join the 0% fee public pool over an encrypted connection, **Pool (TCP)** to use its plain TCP port, or **Solo** to mine blocks with a node. The pool URLs are prefilled. Choose CPU or GPU and press **Start mining**. Pool mining uses your active wallet’s receiving address unless you enter another reward address. Watch **Accepted shares**, then look up the address on the [pool dashboard](https://pool.vanite.org/).

You can also launch Desktop directly into mining with `vanite-desktop --start-mining --mode tls --backend gpu --device 0`. A normal launch waits for you to press **Start mining**.

Choose **Pool + search (TLS)** to earn pool shares while searching on `stratum+tls://pool.vanite.org:3444`. Enable **Search for a vanity address** and enter your prefix or suffix, or load a friend’s public request. The owner recovers a matched address with the saved receipt. For a bounty, open **Bounties**, choose an open listing and click **Search selected**. Once a match is saved, choose **Claim match** from the same wallet. Pool shares count toward the same PPLNS payout as ordinary mining. A successful claim pays the finder wallet separately.

Solo mode also supports these searches. In **Bounties**, you can browse, post, search, claim and recover keys
for paid listings. Each posting creates a fresh buyer key. Recovering a bounty
again returns the first address you recovered from it. Post a new bounty for
another address. Turn on **Include paid and expired** to browse closed listings.

For a private CPU rehearsal, use a separate node database with `--chain local-v3` and set `VANITE_NETWORK=local-v3` before starting Desktop.
