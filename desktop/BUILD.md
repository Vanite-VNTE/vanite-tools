# Build a Vanite Desktop archive

Use a Windows or Linux x86-64 build host. Create a fresh Python virtual
environment with Tk support and install the build requirements. Build the
worker on the same platform with the locked Rust dependencies.

~~~sh
python -m pip install --only-binary=:all: -r desktop/requirements.txt
cargo build --manifest-path worker/Cargo.toml --locked --release
python desktop/package.py --worker worker/target/release/vanite-worker
~~~

Use `worker/target/release/vanite-worker.exe` on Windows. On Linux,
`docker build -t vanite-desktop-build desktop` provides the Debian 12 build
environment. Mount the checkout, a writable output directory, and a Linux
worker into that image to run the packaging command.

The packaging script prints each archive's SHA-256. Launch both extracted
packages before uploading the archives and the combined `SHA256SUMS`.
