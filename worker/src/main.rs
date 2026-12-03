//! JSON-lines entry point for the Vanite desktop and command-line miners.
mod gpu;
mod worker;
use worker::{Batch, MAX_BATCH, Request, WORKER_PROTOCOL, cpu_run};
use anyhow::{Context, Result, bail, ensure};
use sha2::{Digest, Sha256};
use std::io::{BufRead, Read, Write};

const HELP: &str = "vanite-worker worker --backend cpu|gpu [--device INDEX] [--lanes N]\nvanite-worker list-devices";
struct Options {
    command: String,
    backend: String,
    device: Option<String>,
    lanes: usize,
}

fn parse_options() -> Result<Options> {
    let mut args = std::env::args().skip(1);
    let command = args.next().unwrap_or_else(|| "--help".into());
    let mut result = Options {
        command,
        backend: "cpu".into(),
        device: None,
        lanes: 4096,
    };
    while let Some(arg) = args.next() {
        let value = args.next().context("option requires a value")?;
        match arg.as_str() {
            "--backend" => result.backend = value,
            "--device" => result.device = Some(value),
            "--lanes" => result.lanes = value.parse().context("invalid lane count")?,
            _ => bail!("unknown option {arg}"),
        }
    }
    ensure!(
        matches!(result.backend.as_str(), "cpu" | "gpu"),
        "backend must be cpu or gpu"
    );
    ensure!(
        result.backend == "gpu" || result.device.is_none(),
        "--device requires --backend gpu"
    );
    ensure!(
        (1..=4_194_304).contains(&result.lanes),
        "lanes must be 1..4194304"
    );
    Ok(result)
}

enum Backend {
    Cpu,
    Gpu(Box<gpu::Gpu>),
}

impl Backend {
    fn new(options: &Options, diagnostic: bool) -> Result<Self> {
        match options.backend.as_str() {
            "cpu" => Ok(Self::Cpu),
            "gpu" => Ok(Self::Gpu(Box::new(gpu::Gpu::new(
                options.lanes,
                if diagnostic { 1024 } else { 0 },
                options.device.as_deref(),
            )?))),
            _ => bail!("unsupported backend"),
        }
    }
    fn metadata(&self, lanes: usize) -> serde_json::Value {
        let mut value = match self {
            Self::Cpu => {
                serde_json::json!({"backend":"cpu","device":"libsecp256k1 CPU incremental walker","max_batch":MAX_BATCH})
            }
            Self::Gpu(gpu) => {
                let mut metadata = gpu.metadata.clone();
                metadata["max_batch"] = serde_json::json!((lanes * 256).min(MAX_BATCH as usize));
                metadata
            }
        };
        value["worker_protocol"] = serde_json::json!(WORKER_PROTOCOL);
        value["protocol"] = serde_json::json!("VanityPoW/v0.1");
        value["os"] = serde_json::json!(std::env::consts::OS);
        value["arch"] = serde_json::json!(std::env::consts::ARCH);
        value["record_capacity"] = serde_json::json!(worker::RECORD_CAPACITY);
        value["package_version"] = serde_json::json!(env!("CARGO_PKG_VERSION"));
        value["executable_sha256"] = serde_json::json!(
            std::env::current_exe()
                .ok()
                .and_then(|path| std::fs::read(path).ok())
                .map(|bytes| hex::encode(Sha256::digest(bytes)))
        );
        value
    }
    fn run(&mut self, request: &Request, diagnostic: bool) -> Result<Batch> {
        let header = request.validate()?;
        match self {
            Self::Cpu => cpu_run(request),
            Self::Gpu(gpu) => {
                if request.force_reinitialize {
                    gpu.reset_state();
                }
                gpu.run(
                    &header,
                    request.start,
                    request.count,
                    &request.patterns,
                    request.capture,
                    diagnostic,
                )
            }
        }
    }
}

fn print(value: &serde_json::Value) -> Result<()> {
    println!("{value}");
    std::io::stdout().flush()?;
    Ok(())
}

fn worker(options: &Options) -> Result<()> {
    let mut backend = Backend::new(options, false)?;
    print(&serde_json::json!({"ready":backend.metadata(options.lanes)}))?;
    let stdin = std::io::stdin();
    let mut input = stdin.lock();
    loop {
        let mut bytes = Vec::new();
        let count = (&mut input).take(65_537).read_until(b'\n', &mut bytes)?;
        if count == 0 {
            return Ok(());
        }
        // Terminate on framing errors: continuing might interpret fragments as jobs.
        ensure!(
            bytes.len() <= 65_536 && bytes.last() == Some(&b'\n'),
            "oversized or unterminated work request"
        );
        let result = (|| {
            let request: Request = serde_json::from_slice(&bytes)?;
            backend.run(&request, false)
        })();
        match result {
            Ok(batch) => print(&serde_json::json!({"batch":batch}))?,
            Err(error) => print(&serde_json::json!({"error":error.to_string()}))?,
        }
    }
}


fn main() -> Result<()> {
    let options = parse_options()?;
    match options.command.as_str() {
        "--help" | "help" | "-h" => println!("{HELP}"),
        "list-devices" => print(&serde_json::json!({"devices":gpu::devices()?}))?,
        "worker" => worker(&options)?,
        _ => bail!("unknown command"),
    }
    Ok(())
}
