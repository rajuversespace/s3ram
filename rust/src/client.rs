//! Blocking S3 client for the handful of calls S3 RAM needs.

use crate::sigv4::{Signer, canonical_query, encode};
use std::io::Read;
use std::time::Duration;

#[derive(Debug)]
pub struct S3Error {
    pub status: u16,
    pub code: String,
}

impl std::fmt::Display for S3Error {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{} {}", self.status, self.code)
    }
}
impl std::error::Error for S3Error {}

pub type Result<T> = std::result::Result<T, S3Error>;

pub struct S3 {
    agent: ureq::Agent,
    endpoint: String,
    host: String,
    signer: Signer,
    pub bucket: String,
}

fn code_of(body: &str) -> String {
    body.split("<Code>")
        .nth(1)
        .and_then(|s| s.split("</Code>").next())
        .unwrap_or("Unknown")
        .to_string()
}

impl S3 {
    pub fn new(endpoint: &str, bucket: &str, access: &str, secret: &str) -> Self {
        let endpoint = endpoint.trim_end_matches('/').to_string();
        let host = endpoint
            .split("://")
            .nth(1)
            .unwrap_or(&endpoint)
            .to_string();
        let agent = ureq::AgentBuilder::new()
            .max_idle_connections_per_host(64)
            .timeout(Duration::from_secs(60))
            .build();
        Self {
            agent,
            endpoint,
            host,
            signer: Signer::new(access, secret, "us-east-1"),
            bucket: bucket.into(),
        }
    }

    fn call(
        &self,
        method: &str,
        key: &str,
        query: &[(&str, &str)],
        body: &[u8],
        range: Option<&str>,
    ) -> Result<Vec<u8>> {
        let path = if key.is_empty() {
            format!("/{}", self.bucket)
        } else {
            format!("/{}/{}", self.bucket, encode(key, true))
        };
        let q = canonical_query(query);
        let url = if q.is_empty() {
            format!("{}{path}", self.endpoint)
        } else {
            format!("{}{path}?{q}", self.endpoint)
        };
        let mut req = self.agent.request(method, &url);
        for (name, value) in self.signer.sign(method, &self.host, &path, &q) {
            req = req.set(name, &value);
        }
        if let Some(r) = range {
            req = req.set("range", r);
        }
        let resp = match req.send_bytes(body) {
            Ok(resp) => resp,
            Err(ureq::Error::Status(status, resp)) => {
                let text = resp.into_string().unwrap_or_default();
                return Err(S3Error {
                    status,
                    code: code_of(&text),
                });
            }
            Err(e) => {
                return Err(S3Error {
                    status: 0,
                    code: e.to_string(),
                });
            }
        };
        let mut out = Vec::new();
        resp.into_reader()
            .read_to_end(&mut out)
            .map_err(|e| S3Error {
                status: 0,
                code: e.to_string(),
            })?;
        Ok(out)
    }

    pub fn ensure_bucket(&self) -> Result<()> {
        match self.call("PUT", "", &[], b"", None) {
            Err(e) if e.code != "BucketAlreadyOwnedByYou" && e.code != "BucketAlreadyExists" => {
                Err(e)
            }
            _ => Ok(()),
        }
    }

    pub fn create_upload(&self, key: &str) -> Result<String> {
        let body =
            String::from_utf8_lossy(&self.call("POST", key, &[("uploads", "")], b"", None)?)
                .into_owned();
        body.split("<UploadId>")
            .nth(1)
            .and_then(|s| s.split("</UploadId>").next())
            .map(str::to_string)
            .ok_or(S3Error {
                status: 0,
                code: "NoUploadId".into(),
            })
    }

    pub fn upload_part(&self, key: &str, upload: &str, part: usize, data: &[u8]) -> Result<()> {
        let n = part.to_string();
        self.call(
            "PUT",
            key,
            &[("partNumber", &n), ("uploadId", upload)],
            data,
            None,
        )
        .map(drop)
    }

    /// `Ok(None)` when the part was never uploaded.
    pub fn get_part(
        &self,
        key: &str,
        upload: &str,
        part: usize,
        range: Option<&str>,
    ) -> Result<Option<Vec<u8>>> {
        let n = part.to_string();
        match self.call(
            "GET",
            key,
            &[("part", ""), ("partNumber", &n), ("uploadId", upload)],
            b"",
            range,
        ) {
            Ok(body) => Ok(Some(body)),
            Err(e) if e.code == "NoSuchPart" => Ok(None),
            Err(e) => Err(e),
        }
    }

    pub fn abort(&self, key: &str, upload: &str) -> Result<()> {
        self.call("DELETE", key, &[("uploadId", upload)], b"", None)
            .map(drop)
    }
}
