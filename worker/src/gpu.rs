//! OpenCL address search with host verification of reported winners.
use super::worker::{Batch, Witness};
use anyhow::{Context as _, Result, ensure};
use num_bigint::BigUint;
use opencl3::{
    command_queue::{CL_QUEUE_PROFILING_ENABLE, CommandQueue},
    context::Context,
    device::{CL_DEVICE_TYPE_GPU, Device},
    event::Event,
    kernel::{ExecuteKernel, Kernel},
    memory::{Buffer, CL_MEM_READ_WRITE},
    platform::get_platforms,
    program::Program,
    types::CL_BLOCKING,
};
use secp256k1::{PublicKey, Scalar, SecretKey};
use vanite_worker::{GENERATOR, Header, address, bytes32, mask, matches_mask, order, verify};

use std::{
    collections::HashMap,
    ptr,
    time::{Duration, Instant},
};

const CONFIG_SIZE: usize = 88 + 64 * 40;
const CAPACITY: usize = 256;
const NAMES: [&str; 10] = [
    "r_prepare_step",
    "r_initialize",
    "r_inverse",
    "r_affine",
    "r_seed_slope",
    "r_reset",
    "r_iterate",
    "r_gather",
    "r_jump",
    "vp_reset",
];
pub const MAX_BATCH: u32 = 16_777_216;

#[derive(Debug, Clone, serde::Serialize)]
pub struct DeviceInfo {
    pub index: usize,
    /// Model fingerprint, not a physical serial number. Identical devices need an index.
    pub identity: String,
    pub name: String,
    pub vendor: String,
    pub platform: String,
    pub driver: String,
    pub opencl_version: String,
    pub global_memory: u64,
    pub max_allocation: u64,
    pub max_work_group: usize,
    #[serde(skip)]
    raw: opencl3::types::cl_device_id,
}

pub fn devices() -> Result<Vec<DeviceInfo>> {
    let mut found = vec![];
    for platform in get_platforms()? {
        let platform_name = platform.name()?;
        for raw in platform.get_devices(CL_DEVICE_TYPE_GPU).unwrap_or_default() {
            let device = Device::new(raw);
            let name = device.name()?;
            let vendor = device.vendor()?;
            let identity = hex::encode(sha2::Sha256::digest(
                format!(
                    "{}\0{}\0{}\0{}",
                    platform_name,
                    vendor,
                    device.vendor_id()?,
                    name
                )
                .as_bytes(),
            ));
            found.push(DeviceInfo {
                index: found.len(),
                identity,
                name,
                vendor,
                platform: platform_name.clone(),
                driver: device.driver_version()?,
                opencl_version: device.version()?,
                global_memory: device.global_mem_size()?,
                max_allocation: device.max_mem_alloc_size()?,
                max_work_group: device.max_work_group_size()?,
                raw,
            });
        }
    }
    Ok(found)
}

fn select_device<'a>(
    inventory: &'a [DeviceInfo],
    selector: Option<&str>,
) -> Result<&'a DeviceInfo> {
    ensure!(
        !inventory.is_empty(),
        "no OpenCL GPU found; use --backend cpu"
    );
    match selector {
        Some(text) => {
            if let Ok(index) = text.parse::<usize>() {
                return inventory
                    .get(index)
                    .context("device index outside inventory");
            }
            let matches = inventory
                .iter()
                .filter(|d| d.identity == text)
                .collect::<Vec<_>>();
            ensure!(
                matches.len() == 1,
                "device identity absent or ambiguous; use list-devices and select an index"
            );
            Ok(matches[0])
        }
        None => {
            ensure!(
                inventory.len() == 1,
                "multiple GPUs found; choose --device from list-devices"
            );
            Ok(&inventory[0])
        }
    }
}

fn source(rtx4060: bool) -> String {
    let specialized = if rtx4060 {
        [
            "#define VP_RTX4060 1\ntypedef struct { ulong q[25]; } ethhash;",
            include_str!("../kernels/rtx4060/field_ptx.cl"),
            include_str!("../kernels/rtx4060/keccak_ternary.cl"),
            include_str!("../kernels/rtx4060/address.cl"),
        ]
        .join("\n")
    } else {
        String::new()
    };
    [
        "#define FAST_FIELD 1\n#define REC_INTERLEAVED_INVERSE 1\n",
        include_str!("../vendor/vanity-pro/kernels/fast_field.cl"),
        include_str!("../vendor/vanity-pro/kernels/search.cl"),
        &specialized,
        include_str!("../kernels/dual_predicate.cl"),
        include_str!("../kernels/recurrence.cl"),
    ]
    .join("\n")
}
fn buffer<T>(context: &Context, count: usize) -> Result<Buffer<T>> {
    ensure!(count > 0, "empty device buffer");
    // SAFETY: checked positive count, null host pointer, buffers remain in context.
    Ok(unsafe { Buffer::create(context, CL_MEM_READ_WRITE, count, ptr::null_mut())? })
}
fn public_scaled_multiple(k: u64, stride: &BigUint) -> Result<PublicKey> {
    let value = (BigUint::from(k) * stride) % order();
    Ok(PublicKey::from_secret_key(&SecretKey::from_secret_bytes(
        bytes32(&value)?,
    )?))
}
fn candidate_point(header: &Header, i: u64) -> Option<PublicKey> {
    walk_point(header, u128::from(i))
}
fn walk_point(header: &Header, i: u128) -> Option<PublicKey> {
    let (_, s) = header.challenge();
    let k = bytes32(&((BigUint::from_bytes_be(&s) + BigUint::from(i)) % order()))
        .expect("reduced scalar");
    header
        .base()
        .add_exp_tweak(&Scalar::from_be_bytes(k).unwrap())
        .ok()
}

fn point_difference(new: Option<PublicKey>, old: Option<PublicKey>) -> Option<PublicKey> {
    match (new, old) {
        (Some(new), Some(old)) => new.combine(&old.negate()).ok(),
        (Some(new), None) => Some(new),
        (None, Some(old)) => Some(old.negate()),
        (None, None) => None,
    }
}

pub struct Gpu {
    _context: Context,
    queue: CommandQueue,
    _program: Program,
    kernels: HashMap<&'static str, Kernel>,
    x: Buffer<u32>,
    y: Buffer<u32>,
    z: Buffer<u32>,
    inv: Buffer<u32>,
    scratch: Buffer<u32>,
    flags: Buffer<u32>,
    hits: Buffer<u32>,
    lane_addresses: Buffer<u8>,
    minimum: Buffer<u32>,
    invalid: Buffer<u32>,
    fault: Buffer<u32>,
    endpoints: Buffer<u8>,
    summary: Buffer<u8>,
    powers: Buffer<u8>,
    base: Buffer<u8>,
    step_input: Buffer<u8>,
    step: Buffer<u8>,
    config: Buffer<u8>,
    diag_addresses: Buffer<u8>,
    diag_points: Buffer<u8>,
    stats: Buffer<u32>,
    records: Buffer<u8>,
    lanes: usize,
    width: usize,
    local: usize,
    diag_capacity: usize,
    state: Option<(Header, u128)>,
    stride: BigUint,
    last_config: Vec<u8>,
    pub metadata: serde_json::Value,
}

macro_rules! enqueue {
    ($s:ident,$events:ident,$name:expr,$total:expr,$local:expr,$offset:expr; $($arg:expr),+ $(,)?) => {{
        let mut e=ExecuteKernel::new($s.kernels.get($name).unwrap());
        $(e.set_arg($arg);)+
        let local:usize=$local;let total:usize=$total;
        e.set_global_work_offset($offset).set_global_work_size(if local==0 {total} else {total.div_ceil(local)*local});
        if local>0 {e.set_local_work_size(local);}
        $events.push(($name,e.enqueue_nd_range(&$s.queue)?));
    }};
}

impl Gpu {
    pub fn new(lanes: usize, diag_capacity: usize, selector: Option<&str>) -> Result<Self> {
        let width = 255;
        let stride = BigUint::from(1u8);
        ensure!(
            stride > BigUint::from(0u8) && stride < order(),
            "invalid public stride"
        );
        ensure!((1..=4_194_304).contains(&lanes), "lanes must be 1..4194304");
        ensure!(
            [16, 32, 64, 128, 255, 256, 512, 1024].contains(&width),
            "unsupported inversion width"
        );
        ensure!(
            diag_capacity <= MAX_BATCH as usize,
            "diagnostic capacity too large"
        );
        let inventory = devices()?;
        let selected = select_device(&inventory, selector)?;
        let device = Device::new(selected.raw);
        ensure!(
            device.endian_little()?,
            "GPU kernels require little-endian device memory"
        );
        ensure!(
            device.compiler_available()?,
            "device has no OpenCL compiler"
        );
        ensure!(device.available()?, "OpenCL device is unavailable");
        let limits = device.max_work_item_sizes()?;
        let max_local = device
            .max_work_group_size()?
            .min(*limits.first().context("device has no work dimensions")?)
            .min(64);
        ensure!(max_local > 0, "device has no supported work-group size");
        let fixed_bytes = 8 * 4
            + 3 * 4
            + 130
            + 166
            + 22 * 64
            + 65
            + 128
            + 256
            + CONFIG_SIZE
            + 67 * 4
            + CAPACITY * 28;
        let mem = lanes * 156 + diag_capacity.max(1) * 85 + fixed_bytes;
        ensure!(
            mem as u64 <= device.global_mem_size()? / 2,
            "device memory budget exceeded"
        );
        ensure!(
            (lanes as u64 * 32)
                .max(diag_capacity.max(1) as u64 * 65)
                .max(CONFIG_SIZE as u64)
                <= device.max_mem_alloc_size()?,
            "allocation exceeds device limit"
        );
        let context = Context::from_device(&device)?;
        let queue = CommandQueue::create_default(&context, CL_QUEUE_PROFILING_ENABLE)?;
        let options = format!("-cl-std=CL1.2 -D BLOCK={width}");
        let started = Instant::now();
        let use_ptx = cfg!(target_os = "windows")
            && selected.vendor == "NVIDIA Corporation"
            && selected.platform == "NVIDIA CUDA"
            && selected.name == "NVIDIA GeForce RTX 4060"
            && selected.driver == "610.88"
            && max_local == 64;
        let mut source_text = source(use_ptx);
        let build = |s: &str| Program::create_and_build_from_source(&context, s, &options);
        let (program, profile) = match build(&source_text) {
            Ok(program) => (program, if use_ptx { "rtx4060-ptx" } else { "portable" }),
            Err(e) if use_ptx => {
                eprintln!("RTX 4060 kernel compilation failed, using portable OpenCL: {e}");
                source_text = source(false);
                (
                    build(&source_text)
                        .map_err(|e| anyhow::anyhow!("OpenCL compilation failed: {e}"))?,
                    "portable",
                )
            }
            Err(e) => anyhow::bail!("OpenCL compilation failed: {e}"),
        };
        let mut kernels = HashMap::new();
        let mut max_local = max_local;
        for name in NAMES {
            let k = Kernel::create(&program, name)?;
            max_local = max_local.min(k.get_work_group_size(device.id())?);
            kernels.insert(name, k);
        }
        ensure!(
            max_local > 0,
            "compiled kernel has no supported work-group size"
        );
        let local = 1usize << max_local.ilog2();
        let metadata = serde_json::json!({"backend":"gpu","device":device.name()?,"identity":selected.identity,"device_index":selected.index,"vendor":device.vendor()?,"driver":device.driver_version()?,
            "opencl_version":device.version()?,"lanes":lanes,"inversion_width":width,"work_group":local,
            "compiler_options":options,"source_sha256":hex::encode(sha2::Sha256::digest(source_text.as_bytes())),
            "kernel_profile":profile,
            "allocated_bytes":mem,"allocation_measurement":"requested logical buffer bytes; whole-device VRAM is recorded separately",
            "compile_seconds":started.elapsed().as_secs_f64(),
            "curve":"Vanity Pro interleaved slope recurrence, fast 32-bit field",
            "normal_summary_bytes":166+67*4,"record_capacity":CAPACITY,"public_step_scalar":format!("{stride:064x}")});
        let mut gpu = Self {
            x: buffer(&context, lanes * 8)?,
            y: buffer(&context, lanes * 8)?,
            z: buffer(&context, lanes * 8)?,
            inv: buffer(&context, lanes * 8)?,
            scratch: buffer(&context, 8)?,
            flags: buffer(&context, lanes)?,
            hits: buffer(&context, lanes)?,
            lane_addresses: buffer(&context, lanes * 20)?,
            minimum: buffer(&context, 1)?,
            invalid: buffer(&context, 1)?,
            fault: buffer(&context, 1)?,
            endpoints: buffer(&context, 130)?,
            summary: buffer(&context, 166)?,
            powers: buffer(&context, 22 * 64)?,
            base: buffer(&context, 65)?,
            step_input: buffer(&context, 128)?,
            step: buffer(&context, 256)?,
            config: buffer(&context, CONFIG_SIZE)?,
            diag_addresses: buffer(&context, diag_capacity.max(1) * 20)?,
            diag_points: buffer(&context, diag_capacity.max(1) * 65)?,
            stats: buffer(&context, 67)?,
            records: buffer(&context, CAPACITY * 28)?,
            _context: context,
            queue,
            _program: program,
            kernels,
            lanes,
            width,
            local,
            diag_capacity,
            state: None,
            stride: stride.clone(),
            last_config: vec![],
            metadata,
        };
        let g = if stride == BigUint::from(1u8) {
            PublicKey::from_slice(&hex::decode(GENERATOR)?)?
        } else {
            public_scaled_multiple(1, &stride)?
        };
        let mut powers = vec![];
        let mut p = g;
        for _ in 0..22 {
            powers.extend_from_slice(&p.serialize_uncompressed()[1..]);
            p = p.combine(&p)?;
        }
        let h = public_scaled_multiple(lanes as u64, &stride)?;
        let step = [
            &h.serialize_uncompressed()[1..],
            &h.combine(&h)?.serialize_uncompressed()[1..],
        ]
        .concat();
        // SAFETY: blocking writes use exact allocated byte lengths, same context.
        unsafe {
            gpu.queue
                .enqueue_write_buffer(&mut gpu.powers, CL_BLOCKING, 0, &powers, &[])?;
            gpu.queue
                .enqueue_write_buffer(&mut gpu.step_input, CL_BLOCKING, 0, &step, &[])?;
            let mut events: Vec<(&str, Event)> = vec![];
            enqueue!(gpu,events,"r_prepare_step",1,0,0;&gpu.step_input,&gpu.step);
            gpu.queue.finish()?;
        }
        Ok(gpu)
    }

    pub fn run(
        &mut self,
        header: &Header,
        start: u64,
        count: u32,
        patterns: &[String],
        capture: bool,
        diagnostic: bool,
    ) -> Result<Batch> {
        let result = self.run_inner(header, start, count, patterns, capture, diagnostic);
        if result.is_err() {
            self.state = None;
        }
        result
    }

    pub fn reset_state(&mut self) {
        self.state = None;
    }

    #[allow(clippy::too_many_arguments)]
    fn run_inner(
        &mut self,
        header: &Header,
        start: u64,
        count: u32,
        patterns: &[String],
        capture: bool,
        diagnostic: bool,
    ) -> Result<Batch> {
        let started = Instant::now();
        ensure!(
            self.stride == BigUint::from(1u8),
            "offline strided state cannot execute consensus work"
        );
        ensure!(count > 0 && count <= MAX_BATCH, "invalid batch count");
        ensure!(
            count as usize <= self.lanes * 256,
            "dispatch graph exceeds 256 rows"
        );
        ensure!(
            u128::from(start) + u128::from(count) <= header.counter_end(),
            "counter window overflow"
        );
        ensure!(
            !diagnostic || count as usize <= self.diag_capacity,
            "diagnostic buffer too small"
        );
        ensure!(patterns.len() <= 64, "at most 64 masks per buyer stream");
        let masks: Vec<Vec<u8>> = patterns.iter().map(|p| mask(p)).collect::<Result<_>>()?;
        let (mut prefix_bits, mut prefix_value) = (0u32, 0u32);
        if let [single] = masks.as_slice() {
            for (j, &digit) in single.iter().take(8).enumerate() {
                if digit < 16 {
                    let shift = 28 - 4 * j;
                    prefix_bits |= 15 << shift;
                    prefix_value |= u32::from(digit) << shift;
                }
            }
        }
        let mut config = vec![255u8; CONFIG_SIZE];
        config[..20].copy_from_slice(&header.target());
        config[20] = masks.len() as u8;
        config[21] = u8::from(capture);
        config[22] = 0;
        config[23] = 0;
        for (j, m) in masks.iter().enumerate() {
            config[24 + j] = m.len() as u8;
            config[88 + 40 * j..88 + 40 * j + m.len()].copy_from_slice(m);
        }
        
        let expected = |index: u32| -> Option<PublicKey> {
            candidate_point(header, start + u64::from(index))
        };
        let contiguous = self
                .state
                .as_ref()
                .is_some_and(|(old, next)| old == header && *next == u128::from(start));
        let jumped = self.state.is_some() && !contiguous;
        let initialized = self.state.is_none();
        let n = self.lanes as u32;
        let local = self.local;
        let mode = 1u32;
        let diag = u32::from(diagnostic);
        let rows = (count as usize).div_ceil(self.lanes);
        let mut events: Vec<(&str, Event)> = vec![];
        // SAFETY: kernels have the fixed vendored/forked signatures; every index
        // is guarded by lanes/count. In-order queue and blocking downloads keep
        // host slices alive and complete all commands before state reuse.
        unsafe {
            if config != self.last_config {
                self.queue
                    .enqueue_write_buffer(&mut self.config, CL_BLOCKING, 0, &config, &[])?;
                self.last_config = config;
            }
            if initialized {
                let h = public_scaled_multiple(self.lanes as u64, &self.stride)?.negate();
                let before = match expected(0) {
                    Some(p) => p.combine(&h).ok(),
                    None => Some(h),
                };
                let raw = before.map_or([0; 65], |p| p.serialize_uncompressed());
                self.queue
                    .enqueue_write_buffer(&mut self.base, CL_BLOCKING, 0, &raw, &[])?;
                // Bound initialization dispatch latency under Windows WDDM.
                for offset in (0..self.lanes).step_by(131072) {
                    enqueue!(self,events,"r_initialize",(self.lanes-offset).min(131072),local,offset;
                        &self.base,&self.powers,&n,&self.x,&self.y,&self.z,&self.flags);
                }
            } else if jumped {
                let (old_header, old_next) = self.state.as_ref().expect("cached state");
                let delta = point_difference(expected(0), walk_point(old_header, *old_next));
                let raw = delta.map_or([0; 65], |p| p.serialize_uncompressed());
                self.queue
                    .enqueue_write_buffer(&mut self.base, CL_BLOCKING, 0, &raw, &[])?;
                enqueue!(self,events,"r_jump",self.lanes,local,0;
                    &self.base,&n,&self.x,&self.y,&self.z,&self.flags,&self.step,&mode);
            }
            if initialized || jumped {
                enqueue!(self,events,"r_inverse",self.lanes.div_ceil(self.width),local,0;
                    &self.z,&n,&self.inv,&self.scratch,&self.step,&0u32);
                enqueue!(self,events,"r_affine",self.lanes,local,0;
                    &self.x,&self.y,&self.z,&self.inv,&self.flags,&self.step,&n,&mode);
                enqueue!(self,events,"r_inverse",self.lanes.div_ceil(self.width),local,0;
                    &self.x,&n,&self.inv,&self.scratch,&self.step,&0u32);
                enqueue!(self,events,"r_seed_slope",self.lanes,local,0;
                    &self.x,&self.y,&self.inv,&self.flags,&self.step,&n);
            }
            enqueue!(self,events,"vp_reset",67,local,0;&self.stats);
            enqueue!(self,events,"r_reset",self.lanes,local,0;
                &self.hits,&n,&self.minimum,&self.invalid,&self.fault,&self.endpoints);
            for row in 0..rows as u32 {
                enqueue!(self,events,"r_inverse",self.lanes.div_ceil(self.width),local,0;
                    &self.x,&n,&self.inv,&self.scratch,&self.step,&mode);
                enqueue!(self,events,"r_iterate",self.lanes,local,0;
                    &self.x,&self.y,&self.flags,&self.inv,&self.step,&n,&row,&count,&self.config,&prefix_bits,&prefix_value,
                    &self.hits,&self.lane_addresses,&self.minimum,&self.invalid,&self.fault,&self.endpoints,
                    &diag,&self.diag_addresses,&self.diag_points,&self.stats,&self.records);
            }
            enqueue!(self,events,"r_gather",1,0,0;
                &self.minimum,&self.invalid,&self.fault,&self.hits,&self.lane_addresses,&self.endpoints,&n,&count,&self.summary);
            self.queue.flush()?;
            let event = &events.last().unwrap().1;
            let wait = Instant::now();
            loop {
                let status = event.command_execution_status()?.0;
                ensure!(status >= 0, "OpenCL execution fault {status}");
                if status == 0 {
                    break;
                }
                ensure!(
                    wait.elapsed() < Duration::from_secs(60),
                    "GPU graph timed out"
                );
                std::thread::sleep(Duration::from_micros(50));
            }
        }
        let mut summary = [0u8; 166];
        let mut stats = [0u32; 67];
        let mut records = vec![];
        let mut points = vec![];
        let mut addresses = vec![];
        // SAFETY: checked fixed buffer sizes, blocking reads after the final event.
        unsafe {
            self.queue
                .enqueue_read_buffer(&self.summary, CL_BLOCKING, 0, &mut summary, &[])?;
            self.queue
                .enqueue_read_buffer(&self.stats, CL_BLOCKING, 0, &mut stats, &[])?;
            let retained = (stats[64] as usize).min(CAPACITY);
            if retained > 0 {
                records.resize(retained * 28, 0);
                self.queue
                    .enqueue_read_buffer(&self.records, CL_BLOCKING, 0, &mut records, &[])?;
            }
            if diagnostic {
                points.resize(count as usize * 65, 0);
                addresses.resize(count as usize * 20, 0);
                self.queue.enqueue_read_buffer(
                    &self.diag_points,
                    CL_BLOCKING,
                    0,
                    &mut points,
                    &[],
                )?;
                self.queue.enqueue_read_buffer(
                    &self.diag_addresses,
                    CL_BLOCKING,
                    0,
                    &mut addresses,
                    &[],
                )?;
            }
        }
        let verification = Instant::now();
        let u32at = |j: usize| u32::from_le_bytes(summary[j..j + 4].try_into().unwrap());
        let winner = u32at(0);
        let invalid = u32at(4);
        let fault = u32at(8);
        ensure!(fault == 0, "GPU public-state fault: {fault}");
        ensure!(
            invalid <= count && stats[66] <= count - invalid,
            "impossible GPU counts"
        );
        ensure!(
            stats[65] == stats[64].saturating_sub(CAPACITY as u32),
            "inconsistent overflow count"
        );
        ensure!(
            stats[..masks.len()].iter().all(|&v| v <= count - invalid),
            "impossible mask histogram"
        );
        ensure!(
            (winner == u32::MAX) == (stats[66] == 0),
            "inconsistent block hit count"
        );
        ensure!(
            stats[65] == 0,
            "result capture overflow: reduce batch size or disable capture"
        );
        let mut checks = 0;
        for (index, slot) in [(0u32, 0usize), (count - 1, if count == 1 { 0 } else { 1 })] {
            let point = expected(index);
            let raw = point.map_or([0; 65], |p| p.serialize_uncompressed());
            ensure!(
                summary[36 + slot * 65..36 + (slot + 1) * 65] == raw,
                "GPU endpoint mismatch"
            );
            checks += 1;
        }
        let block = if winner != u32::MAX {
            ensure!(
                winner < count && u32at(12) == winner,
                "GPU winner outside interval"
            );
            let a = verify(
                    header,
                    start + u64::from(winner),
                    header.target(),
                    Some(header.commitment()),
                )?
                .address;
            ensure!(
                vanite_worker::meets_target(&a, &header.target()),
                "block target mismatch"
            );
            ensure!(summary[16..36] == a, "fabricated GPU block address");
            checks += 1;
            Some(serde_json::json!({"preheader":hex::encode(header.bytes()),"counter":start+u64::from(winner),"address":hex::encode(a)}))
        } else {
            ensure!(u32at(12) == u32::MAX, "fabricated empty result");
            None
        };
        let mut witnesses = vec![];
        for record in records.as_chunks::<28>().0 {
            let index = u32::from_le_bytes(record[..4].try_into().unwrap());
            let m = u32::from_le_bytes(record[4..8].try_into().unwrap()) as usize;
            ensure!(
                index < count && m < masks.len(),
                "GPU customer witness outside assignment"
            );
            let counter = start + u64::from(index);
            let a = address(&expected(index).context("customer point at infinity")?);
            ensure!(
                record[8..28] == a && matches_mask(&a, &masks[m]),
                "fabricated GPU customer witness"
            );
            witnesses.push(Witness {
                counter,
                mask: m,
                address: hex::encode(a),
            });
            checks += 1;
        }
        if diagnostic {
            let mut hist = vec![0u32; masks.len()];
            let mut networks = 0;
            let mut infinities = 0;
            for index in 0..count {
                let q = expected(index);
                let raw = q.map_or([0; 65], |p| p.serialize_uncompressed());
                let a = q.map_or([0; 20], |p| address(&p));
                ensure!(
                    points[index as usize * 65..(index as usize + 1) * 65] == raw,
                    "GPU diagnostic point mismatch at {index}"
                );
                ensure!(
                    addresses[index as usize * 20..(index as usize + 1) * 20] == a,
                    "GPU diagnostic address mismatch at {index}"
                );
                if q.is_some() {
                    networks += u32::from(vanite_worker::meets_target(&a, &header.target()));
                    for (j, m) in masks.iter().enumerate() {
                        hist[j] += u32::from(matches_mask(&a, m));
                    }
                } else {
                    infinities += 1;
                }
                checks += 1;
            }
            ensure!(
                hist == stats[..masks.len()] && networks == stats[66] && infinities == invalid,
                "GPU histogram mismatch"
            );
        }
        // Partial final rows have advanced padded lanes; reconstruct on next use.
        self.state = if (count as usize).is_multiple_of(self.lanes) {
            Some((header.clone(), u128::from(start) + u128::from(count)))
        } else {
            None
        };
        let mut gpu_seconds = 0.;
        let mut init_seconds = 0.;
        let mut max_dispatch: f64 = 0.;
        let mut init = initialized || jumped;
        for (name, event) in events {
            if name == "vp_reset" {
                init = false;
            }
            let seconds =
                (event.profiling_command_end()? - event.profiling_command_start()?) as f64 / 1e9;
            gpu_seconds += seconds;
            if init {
                init_seconds += seconds;
            }
            max_dispatch = max_dispatch.max(seconds);
        }
        Ok(Batch {
            start,
            count,
            finite: count - invalid,
            invalid,
            network_hits: stats[66],
            mask_hits: stats[..masks.len()].to_vec(),
            record_events: stats[64],
            record_overflow: stats[65],
            witnesses,
            block,
            initialized,
            jumped,
            seconds: started.elapsed().as_secs_f64(),
            gpu_seconds,
            initialization_seconds: init_seconds,
            verification_seconds: verification.elapsed().as_secs_f64(),
            max_dispatch_seconds: max_dispatch,
            cpu_checks: checks,
        })
    }
}

use sha2::Digest;
