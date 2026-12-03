# Vanite reference tools

Three applications connect to a Vanite full node. The miner searches for blocks and optional vanity addresses, the wallet manages test VNTE and bounty settlement, and the explorer reads the selected chain. All three pin the v2 genesis and default to `http://127.0.0.1:9944`. [Node software](https://github.com/Vanite-VNTE/vanite-node) · [Protocol](https://github.com/Vanite-VNTE/vanite-docs)

## Installation

Use Python 3.11 or newer. Tk is needed for the desktop interfaces. On Debian install `python3-tk`. In a Python virtual environment, run `python -m pip install .`. You can also run the applications as `python -m vanite wallet`, `python -m vanite miner` and `python -m vanite explorer` from the source directory.

Mining additionally needs `vanite-worker`, a Rust application with CPU and OpenCL backends. Build it with Rust 1.95 or later. The miner finds the release binary in the source tree. For an installed Python package, place the worker on PATH or set `VANITE_WORKER` to its full path. GPU mode needs the device vendor's OpenCL driver.

The Windows and Linux release kits include the native worker in `bin/`. From an extracted kit, install the Python dependencies with `python -m pip install .`, then start `python -m vanite miner --gui` in that same directory. [Tools releases](https://github.com/Vanite-VNTE/vanite-tools/releases)

~~~sh
cargo build --manifest-path worker/Cargo.toml --locked --release
~~~

## Miner

~~~sh
vanite-miner --gui
vanite-miner --backend cpu
vanite-miner --backend gpu --device 0 --bounty 0x<opening-id>
~~~

Block-only mining needs no address pattern. The GPU checks both predicates when a bounty is selected. The GUI marketplace lists and pages through jobs, shows the buyer's pattern and expiry, and lets the finder save a match and claim it. Use Ctrl+C to stop the command-line miner. `--recipient` sets the block reward address. Bounty payouts always use the finder account bound in the signed reservation.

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

Values entered as coins are in VNTE. All transaction signatures are created locally. The default wallet directory is `~/.vanite`. Pass `--directory PATH` before the wallet command to select or reuse a participant wallet. Keep a private backup of the entire directory. User-only filesystem permissions protect raw keys and finder offsets. The files contain plaintext secrets. Claims need a funded finder account and enough remaining blocks for the reservation and disclosure margin.

## Explorer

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
