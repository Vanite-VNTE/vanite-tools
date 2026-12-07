# Build a Vanite Desktop archive

Use a Windows or Linux x86-64 build host. Create a fresh Python virtual
environment with Tk support and install the build requirements. Build the
worker on the same platform with the locked Rust dependencies. Download the
matching x86-64 archive from the [Vanite Node v0.3.0 release](https://github.com/Vanite-VNTE/vanite-node/releases/tag/v0.3.0).
The packager checks the archive's SHA-256 before bundling the executable and its licenses.

~~~sh
python -m pip install --only-binary=:all: -r desktop/requirements.txt
cargo build --manifest-path worker/Cargo.toml --locked --release
python desktop/package.py --worker worker/target/release/vanite-worker --node-archive vanite-node-0.3.0-linux-x86_64.tar.gz
~~~

Use `worker/target/release/vanite-worker.exe` and `vanite-node-0.3.0-windows-x86_64.zip` on Windows. On Linux,
`docker build -t vanite-desktop-build desktop` provides the Debian 12 build
environment. Mount the checkout, a writable output directory, and a Linux
worker and node archive into that image to run the packaging command. When
running Desktop from the source checkout, set `VANITE_NODE` to the native
executable, or build it in the sibling `vanite-node/target/release` directory.

The packaging script prints each archive's SHA-256. Launch both extracted
packages before uploading the archives and the combined `SHA256SUMS`.
