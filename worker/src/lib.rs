//! The VanityPoW address stream and witness verifier.
use anyhow::{Context, Result, bail, ensure};
use num_bigint::BigUint;
use num_traits::One;
use secp256k1::{PublicKey, Scalar};
use sha2::{Digest, Sha256};
use tiny_keccak::{Hasher, Keccak};
pub const ORDER_HEX: &str = "fffffffffffffffffffffffffffffffebaaedce6af48a03bbfd25e8cd0364141";
pub const GENERATOR: &str = "0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798";
pub const HEADER_SIZE: usize = 205;

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Header {
    raw: [u8; HEADER_SIZE],
    base: PublicKey,
}

impl Header {
    pub fn bytes(&self) -> [u8; HEADER_SIZE] {
        self.raw
    }
    pub fn base(&self) -> PublicKey {
        self.base
    }
    pub fn parse(raw: &[u8]) -> Result<Self> {
        let raw: [u8; HEADER_SIZE] = raw.try_into().context("preheader must be 205 bytes")?;
        ensure!(matches!(raw[136], 2 | 3), "base must be compressed SEC1");
        let base = PublicKey::from_slice(&raw[136..169]).context("invalid base point")?;
        ensure!(base.serialize() == raw[136..169], "noncanonical base");
        Ok(Self { raw, base })
    }
    pub fn from_hex(text: &str) -> Result<Self> {
        Self::parse(&hex::decode(text).context("invalid preheader hex")?)
    }
    pub fn target(&self) -> [u8; 20] {
        self.raw[185..205].try_into().unwrap()
    }
    pub fn commitment(&self) -> [u8; 32] {
        Sha256::digest([b"VanityPoW/v0.1/preheader\0".as_slice(), &self.raw].concat()).into()
    }
    pub fn challenge(&self) -> ([u8; 32], [u8; 32]) {
        let c = self.commitment();
        let hash = Sha256::digest([b"VanityPoW/v0.1/scalar\0".as_slice(), &c].concat());
        let n_minus_one = order() - BigUint::one();
        let s = BigUint::from_bytes_be(&hash) % n_minus_one + BigUint::one();
        (c, bytes32(&s).expect("reduced scalar fits 32 bytes"))
    }
    pub fn counter_end(&self) -> u128 {
        1u128 << 64
    }
}

pub fn order() -> BigUint {
    BigUint::parse_bytes(ORDER_HEX.as_bytes(), 16).unwrap()
}
pub fn bytes32(value: &BigUint) -> Result<[u8; 32]> {
    let v = value.to_bytes_be();
    ensure!(v.len() <= 32, "integer exceeds 256 bits");
    let mut out = [0; 32];
    out[32 - v.len()..].copy_from_slice(&v);
    Ok(out)
}
pub fn keccak256(bytes: &[u8]) -> [u8; 32] {
    let mut h = Keccak::v256();
    h.update(bytes);
    let mut out = [0; 32];
    h.finalize(&mut out);
    out
}
pub fn address(point: &PublicKey) -> [u8; 20] {
    keccak256(&point.serialize_uncompressed()[1..])[12..]
        .try_into()
        .unwrap()
}
pub fn point_at(base: &PublicKey, scalar: [u8; 32]) -> Result<PublicKey> {
    let scalar = Scalar::from_be_bytes(scalar).context("noncanonical scalar")?;
    base.add_exp_tweak(&scalar).context("candidate is infinity")
}
pub fn meets_target(address: &[u8; 20], target: &[u8; 20]) -> bool {
    address <= target
}

#[derive(Clone, Debug)]
pub struct Candidate {
    pub commitment: [u8; 32],
    pub scalar: [u8; 32],
    pub point: PublicKey,
    pub address: [u8; 20],
}
impl Candidate {
    pub fn json(&self) -> serde_json::Value {
        serde_json::json!({"commitment":hex::encode(self.commitment),"scalar":hex::encode(self.scalar),
            "point":hex::encode(self.point.serialize_uncompressed()),"address":hex::encode(self.address)})
    }
}
pub fn derive(header: &Header, counter: u64) -> Result<Candidate> {
    ensure!(
        u128::from(counter) < header.counter_end(),
        "counter exceeds protocol window"
    );
    let (commitment, scalar) = header.challenge();
    let k = (BigUint::from_bytes_be(&scalar) + BigUint::from(counter)) % order();
    let point = point_at(&header.base, bytes32(&k)?)?;
    Ok(Candidate {
        commitment,
        scalar,
        point,
        address: address(&point),
    })
}
pub fn verify(
    header: &Header,
    counter: u64,
    expected_target: [u8; 20],
    expected_commitment: Option<[u8; 32]>,
) -> Result<Candidate> {
    ensure!(
        header.target() == expected_target,
        "incorrect network target"
    );
    if let Some(c) = expected_commitment {
        ensure!(header.commitment() == c, "inconsistent block commitment");
    }
    let candidate = derive(header, counter)?;
    ensure!(
        meets_target(&candidate.address, &expected_target),
        "insufficient proof of work"
    );
    Ok(candidate)
}

pub fn mask(pattern: &str) -> Result<Vec<u8>> {
    ensure!(
        !pattern.is_empty() && pattern.len() <= 40,
        "mask must contain 1..40 nibbles"
    );
    pattern
        .bytes()
        .map(|b| match b {
            b'?' => Ok(0xff),
            b'0'..=b'9' => Ok(b - b'0'),
            b'a'..=b'f' => Ok(b - b'a' + 10),
            b'A'..=b'F' => Ok(b - b'A' + 10),
            _ => bail!("invalid mask character"),
        })
        .collect()
}
pub fn matches_mask(a: &[u8; 20], mask: &[u8]) -> bool {
    if mask.is_empty() || mask.len() > 40 || mask.iter().any(|&m| m > 15 && m != 0xff) {
        return false;
    }
    mask.iter().enumerate().all(|(j, &m)| {
        m == 0xff
            || m == if j % 2 == 0 {
                a[j / 2] >> 4
            } else {
                a[j / 2] & 15
            }
    })
}
