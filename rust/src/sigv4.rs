//! Minimal AWS SigV4 for S3 over a fixed endpoint: header auth, unsigned payload.

use hmac::{Hmac, Mac};
use sha2::{Digest, Sha256};
use std::sync::Mutex;
use std::time::{SystemTime, UNIX_EPOCH};

type HmacSha256 = Hmac<Sha256>;

pub struct Signer {
    access: String,
    secret: String,
    region: String,
    /// The signing key for one date: four HMACs, the same for every request that day.
    key: Mutex<Option<(String, Vec<u8>)>>,
}

fn hmac(key: &[u8], data: &[u8]) -> Vec<u8> {
    let mut mac = HmacSha256::new_from_slice(key).expect("hmac takes any key length");
    mac.update(data);
    mac.finalize().into_bytes().to_vec()
}

/// Percent-encode everything but RFC 3986 unreserved characters (and `/` when `keep_slash`).
pub fn encode(s: &str, keep_slash: bool) -> String {
    let mut out = String::with_capacity(s.len());
    for b in s.bytes() {
        match b {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => {
                out.push(b as char)
            }
            b'/' if keep_slash => out.push('/'),
            _ => out.push_str(&format!("%{b:02X}")),
        }
    }
    out
}

/// UTC `(YYYYMMDD'T'HHMMSS'Z', YYYYMMDD)` without a date crate (civil-from-days).
fn amz_now() -> (String, String) {
    let secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .expect("clock after 1970")
        .as_secs() as i64;
    let (days, rem) = (secs.div_euclid(86_400), secs.rem_euclid(86_400));
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = yoe + era * 400 + i64::from(m <= 2);
    let date = format!("{y:04}{m:02}{d:02}");
    (
        format!(
            "{date}T{:02}{:02}{:02}Z",
            rem / 3600,
            rem % 3600 / 60,
            rem % 60
        ),
        date,
    )
}

impl Signer {
    pub fn new(access: &str, secret: &str, region: &str) -> Self {
        Self {
            access: access.into(),
            secret: secret.into(),
            region: region.into(),
            key: Mutex::new(None),
        }
    }

    /// Headers to add: `(name, value)`. `query` pairs must be unencoded; they are encoded here
    /// and the caller must put them on the URL in the same encoded form (see [`canonical_query`]).
    pub fn sign(
        &self,
        method: &str,
        host: &str,
        path: &str,
        query: &str,
    ) -> Vec<(&'static str, String)> {
        let (amz_date, date) = amz_now();
        let payload = "UNSIGNED-PAYLOAD";
        let canonical = format!(
            "{method}\n{path}\n{query}\nhost:{host}\nx-amz-content-sha256:{payload}\nx-amz-date:{amz_date}\n\nhost;x-amz-content-sha256;x-amz-date\n{payload}"
        );
        let scope = format!("{date}/{}/s3/aws4_request", self.region);
        let to_sign = format!(
            "AWS4-HMAC-SHA256\n{amz_date}\n{scope}\n{}",
            hex::encode(Sha256::digest(canonical.as_bytes()))
        );
        let k = {
            let mut cached = self.key.lock().expect("key");
            match &*cached {
                Some((d, k)) if *d == date => k.clone(),
                _ => {
                    let k = hmac(format!("AWS4{}", self.secret).as_bytes(), date.as_bytes());
                    let k = hmac(&k, self.region.as_bytes());
                    let k = hmac(&k, b"s3");
                    let k = hmac(&k, b"aws4_request");
                    *cached = Some((date.clone(), k.clone()));
                    k
                }
            }
        };
        let signature = hex::encode(hmac(&k, to_sign.as_bytes()));
        vec![
            ("x-amz-date", amz_date),
            ("x-amz-content-sha256", payload.into()),
            (
                "authorization",
                format!(
                    "AWS4-HMAC-SHA256 Credential={}/{scope}, SignedHeaders=host;x-amz-content-sha256;x-amz-date, Signature={signature}",
                    self.access
                ),
            ),
        ]
    }
}

/// Canonical (sorted, encoded) query string; `""` values render as `key=`.
pub fn canonical_query(pairs: &[(&str, &str)]) -> String {
    let mut encoded: Vec<(String, String)> = pairs
        .iter()
        .map(|(k, v)| (encode(k, false), encode(v, false)))
        .collect();
    encoded.sort();
    encoded
        .iter()
        .map(|(k, v)| format!("{k}={v}"))
        .collect::<Vec<_>>()
        .join("&")
}
