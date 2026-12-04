# Start Vanite Desktop

Extract the entire archive. On Windows, launch `vanite-desktop.exe`. On Linux,
run `./vanite-desktop` from the extracted folder in a graphical desktop session.

Start the v0.3.0 node with `--chain public-v3 --no-mdns`. The public genesis is `0x0d07c2c24eba3c6adebcfa2145a63edcf60dc0a573f5483560eeedcfacfe49d1`.
Wallet signing uses `http://127.0.0.1:9946`. Open **Node settings** to select a node for public listings and mining. GPU mining needs an OpenCL driver.
CPU mode works with the worker in the archive.

The **Wallet** tab shows your receiving address, balances, recent account
activity and the status of pending transactions. Use **Wallet files** to open
or create a wallet, import a Vanite key, or create and restore an encrypted
backup. Your working keys are private files on disk. Each direct request has a single owner copy and one delivered key. Portable wallet backups include completed personal requests.

The **Miner** tab mines blocks to your active wallet or a reward address you
choose. You can search for a prefix or suffix for yourself or a friend while
mining. In **Bounties**, you can browse, post, search, claim and recover keys
for paid listings. Each posting creates a fresh buyer key. Recovering a bounty
again returns the first address you recovered from it. Post a new bounty for
another address. Turn on **Include paid and expired** to browse closed listings.

For a private CPU rehearsal, use a separate node database with `--chain local-v3` and set `VANITE_NETWORK=local-v3` before starting Desktop.
