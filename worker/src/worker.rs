//! Bounded work assignments for the CPU and OpenCL address walkers.
use anyhow::{Context, Result, ensure};
use secp256k1::{PublicKey, Scalar};
use serde::{Deserialize, Serialize};
use std::time::Instant;
use vanite_worker::{Header, address, derive, mask, matches_mask, meets_target};

pub const MAX_BATCH: u32 = 16_777_216;
pub const RECORD_CAPACITY: usize = 256;
pub const WORKER_PROTOCOL: &str = "Vanite/worker-v1";

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Request {
    pub preheader: String,
    pub start: u64,
    pub count: u32,
    #[serde(default)]
    pub patterns: Vec<String>,
    #[serde(default)]
    pub capture: bool,
    #[serde(default)]
    pub force_reinitialize: bool,
}

impl Request {
    pub fn validate(&self) -> Result<Header> {
        ensure!(
            self.count > 0 && self.count <= MAX_BATCH,
            "count must be 1..16777216"
        );
        ensure!(
            self.patterns.len() <= 64,
            "at most 64 masks per buyer stream"
        );
        for pattern in &self.patterns {
            mask(pattern)?;
        }
        let raw = hex::decode(&self.preheader).context("invalid preheader hex")?;
        ensure!(raw.len() == 205, "preheader must be 205 bytes");
        ensure!(
            raw[..4] == 1u32.to_be_bytes(),
            "alpha supports only v0.1 version 1"
        );
        let header = Header::parse(&raw)?;
        ensure!(
            u128::from(self.start) + u128::from(self.count) <= header.counter_end(),
            "counter window overflow"
        );
        Ok(header)
    }
}

#[derive(Debug, Clone, Serialize)]
pub struct Witness {
    pub counter: u64,
    pub mask: usize,
    pub address: String,
}

#[derive(Debug, Serialize)]
pub struct Batch {
    pub start: u64,
    pub count: u32,
    pub finite: u32,
    pub invalid: u32,
    pub network_hits: u32,
    pub mask_hits: Vec<u32>,
    pub record_events: u32,
    pub record_overflow: u32,
    pub witnesses: Vec<Witness>,
    pub block: Option<serde_json::Value>,
    pub initialized: bool,
    pub jumped: bool,
    pub seconds: f64,
    pub gpu_seconds: f64,
    pub initialization_seconds: f64,
    pub verification_seconds: f64,
    pub max_dispatch_seconds: f64,
    pub cpu_checks: u64,
}

/// One initial multiplication, then one public generator addition per candidate.
/// Infinity is not an arithmetic fault: skip it and resume with G.
pub fn cpu_run(request: &Request) -> Result<Batch> {
    let started = Instant::now();
    let header = request.validate()?;
    let masks = request
        .patterns
        .iter()
        .map(|p| mask(p))
        .collect::<Result<Vec<_>>>()?;
    let generator = PublicKey::from_slice(&hex::decode(vanite_worker::GENERATOR)?)?;
    let mut point = derive(&header, request.start).ok().map(|c| c.point);
    let mut batch = Batch {
        start: request.start,
        count: request.count,
        finite: 0,
        invalid: 0,
        network_hits: 0,
        mask_hits: vec![0; masks.len()],
        record_events: 0,
        record_overflow: 0,
        witnesses: vec![],
        block: None,
        initialized: true,
        jumped: false,
        seconds: 0.,
        gpu_seconds: 0.,
        initialization_seconds: 0.,
        verification_seconds: 0.,
        max_dispatch_seconds: 0.,
        cpu_checks: 0,
    };
    for index in 0..request.count {
        let counter = request.start + u64::from(index);
        if let Some(candidate) = point {
            batch.finite += 1;
            let a = address(&candidate);
            if meets_target(&a, &header.target()) {
                batch.network_hits += 1;
                if batch.block.is_none() {
                    let verified = vanite_worker::verify(
                        &header,
                        counter,
                        header.target(),
                        Some(header.commitment()),
                    )?;
                    ensure!(
                        verified.point == candidate,
                        "CPU incremental point mismatch"
                    );
                    batch.cpu_checks += 1;
                    batch.block = Some(
                        serde_json::json!({"preheader":request.preheader,"counter":counter,"address":hex::encode(a)}),
                    );
                }
            }
            for (m, pattern) in masks.iter().enumerate() {
                if matches_mask(&a, pattern) {
                    batch.mask_hits[m] += 1;
                    if request.capture {
                        batch.record_events += 1;
                        ensure!(
                            batch.witnesses.len() < RECORD_CAPACITY,
                            "result capture overflow: reduce batch size or disable capture"
                        );
                        batch.witnesses.push(Witness {
                            counter,
                            mask: m,
                            address: hex::encode(a),
                        });
                    }
                }
            }
            if index == 0 || index == request.count - 1 {
                ensure!(
                    derive(&header, counter)?.point == candidate,
                    "CPU endpoint mismatch"
                );
                batch.cpu_checks += 1;
            }
            point = candidate.add_exp_tweak(&Scalar::ONE).ok();
        } else {
            batch.invalid += 1;
            point = Some(generator);
        }
    }
    batch.seconds = started.elapsed().as_secs_f64();
    Ok(batch)
}
