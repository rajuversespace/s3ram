//! S3 RAM benchmark: prints one JSON object of metrics (median of `--reps` runs).
//! Correctness is asserted against a shadow copy in every phase; a mismatch panics.

use s3ram::client::S3;
use s3ram::ram::PagedRam;
use serde_json::{Map, Value, json};
use std::sync::Arc;
use std::time::Instant;

const MIB: usize = 1 << 20;

/// (name, unit, higher_is_better, tolerance)
const METRICS: &[(&str, &str, bool, f64)] = &[
    ("seq_write", "MiB/s", true, 0.10),
    ("cold_seq_read", "MiB/s", true, 0.10),
    ("cold_4k_p50", "us", false, 0.10),
    ("cold_4k_p99", "us", false, 0.25),
    ("mixed_4k", "us/op", false, 0.10),
    ("hot_read_1b", "ns/op", false, 0.10),
    ("hot_write_1b", "ns/op", false, 0.10),
    ("hot_copy_1mib", "GiB/s", true, 0.10),
    ("evict_write_p50", "us", false, 0.10),
];

struct Rng(u64);
impl Rng {
    fn next(&mut self) -> u64 {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        self.0
    }
    fn below(&mut self, n: usize) -> usize {
        (self.next() % n as u64) as usize
    }
}

fn arg(name: &str, default: &str) -> String {
    let args: Vec<String> = std::env::args().collect();
    args.iter()
        .position(|a| a == name)
        .and_then(|i| args.get(i + 1))
        .cloned()
        .unwrap_or_else(|| default.into())
}

fn median(mut xs: Vec<f64>) -> f64 {
    xs.sort_by(f64::total_cmp);
    xs[xs.len() / 2]
}

fn run_once(
    s3: &Arc<S3>,
    size: usize,
    page: usize,
    cache: usize,
    rep: usize,
) -> Map<String, Value> {
    let mut m = Map::new();
    let mut rng = Rng(0x5EED_1716 + rep as u64);
    let mut ram =
        PagedRam::new(s3.clone(), &format!("bench-{rep}"), size, page, cache).expect("create");
    if let Ok(w) = std::env::var("S3RAM_WORKERS") {
        ram.workers = w.parse().unwrap();
    }
    if let Ok(r) = std::env::var("S3RAM_READAHEAD") {
        ram.readahead = r.parse().unwrap();
    }
    let shadow: Vec<u8> = (0..size).map(|_| rng.next() as u8).collect();

    // seq write: the whole RAM in 1 MiB writes, then flush.
    let t = Instant::now();
    for a in (0..size).step_by(MIB) {
        ram.write(a, &shadow[a..(a + MIB).min(size)])
            .expect("write");
    }
    ram.flush().expect("flush");
    m.insert(
        "seq_write".into(),
        json!(size as f64 / MIB as f64 / t.elapsed().as_secs_f64()),
    );

    // cold seq read: the whole RAM from storage.
    ram.drop_cache().expect("drop");
    let mut buf = vec![0u8; MIB];
    let t = Instant::now();
    for a in (0..size).step_by(MIB) {
        let n = MIB.min(size - a);
        ram.read(a, &mut buf[..n]).expect("read");
        assert_eq!(
            &buf[..n],
            &shadow[a..a + n],
            "cold seq read mismatch at {a:#x}"
        );
    }
    m.insert(
        "cold_seq_read".into(),
        json!(size as f64 / MIB as f64 / t.elapsed().as_secs_f64()),
    );

    // cold 4 KiB reads, each from a page that is not resident.
    let mut lat = Vec::new();
    let mut b4 = [0u8; 4096];
    for _ in 0..200 {
        ram.drop_cache().expect("drop");
        let a = rng.below(size - 4096);
        let t = Instant::now();
        ram.read(a, &mut b4).expect("read");
        lat.push(t.elapsed().as_secs_f64() * 1e6);
        assert_eq!(&b4[..], &shadow[a..a + 4096], "cold 4k mismatch at {a:#x}");
    }
    lat.sort_by(f64::total_cmp);
    m.insert("cold_4k_p50".into(), json!(lat[lat.len() / 2]));
    m.insert("cold_4k_p99".into(), json!(lat[lat.len() * 99 / 100]));

    // mixed: random 4 KiB reads over the whole RAM with the cache holding a quarter of it.
    let ops = 2000;
    let t = Instant::now();
    for _ in 0..ops {
        let a = rng.below(size - 4096);
        ram.read(a, &mut b4).expect("read");
        assert_eq!(&b4[..], &shadow[a..a + 4096], "mixed mismatch at {a:#x}");
    }
    m.insert(
        "mixed_4k".into(),
        json!(t.elapsed().as_secs_f64() * 1e6 / ops as f64),
    );

    // hot: byte ops on resident pages (first `cache` pages pulled in first).
    let hot_bytes = (cache * page).min(size);
    let mut one = [0u8; 1];
    for a in (0..hot_bytes).step_by(page) {
        ram.read(a, &mut one).expect("warm");
    }
    let mut shadow = shadow;
    let n = 2_000_000;
    let addrs: Vec<usize> = (0..n).map(|_| rng.below(hot_bytes)).collect();
    let mut best_read = f64::MAX;
    let mut best_write = f64::MAX;
    for _ in 0..5 {
        let t = Instant::now();
        let mut sink = 0u64;
        for &a in &addrs {
            ram.read(a, &mut one).expect("hot read");
            sink = sink.wrapping_add(one[0] as u64);
        }
        best_read = best_read.min(t.elapsed().as_secs_f64() * 1e9 / n as f64);
        std::hint::black_box(sink);
        let t = Instant::now();
        for (i, &a) in addrs.iter().enumerate() {
            ram.write(a, &[i as u8]).expect("hot write");
        }
        best_write = best_write.min(t.elapsed().as_secs_f64() * 1e9 / n as f64);
    }
    m.insert("hot_read_1b".into(), json!(best_read));
    m.insert("hot_write_1b".into(), json!(best_write));
    for (i, &a) in addrs.iter().enumerate() {
        shadow[a] = i as u8;
    }
    let reps = 200;
    let mut best_copy = 0f64;
    for _ in 0..5 {
        let t = Instant::now();
        for i in 0..reps {
            let a = (i % (hot_bytes / MIB).max(1)) * MIB;
            let len = MIB.min(hot_bytes - a);
            ram.read(a, &mut buf[..len]).expect("copy");
        }
        best_copy = best_copy
            .max(reps as f64 * MIB as f64 / (1u64 << 30) as f64 / t.elapsed().as_secs_f64());
    }
    m.insert("hot_copy_1mib".into(), json!(best_copy));

    // evict write: 1-byte writes to pages not resident while the cache is full of dirty pages,
    // so each write first evicts a dirty page.
    for a in (0..hot_bytes).step_by(page) {
        ram.write(a, &[shadow[a]]).expect("dirty the cache");
    }
    let mut lat = Vec::new();
    for i in 0..200 {
        let a = hot_bytes + rng.below(size - hot_bytes);
        let t = Instant::now();
        ram.write(a, &[i as u8]).expect("evict write");
        lat.push(t.elapsed().as_secs_f64() * 1e6);
        shadow[a] = i as u8;
    }
    lat.sort_by(f64::total_cmp);
    m.insert("evict_write_p50".into(), json!(lat[lat.len() / 2]));

    // correctness: everything survives a flush and a cold reload.
    ram.drop_cache().expect("drop");
    for a in (0..size).step_by(MIB) {
        let n = MIB.min(size - a);
        ram.read(a, &mut buf[..n]).expect("verify");
        assert_eq!(
            &buf[..n],
            &shadow[a..a + n],
            "final verify mismatch at {a:#x}"
        );
    }
    ram.free().expect("free");
    m
}

fn main() {
    let endpoint = arg("--endpoint", "http://127.0.0.1:9102");
    let size = arg("--size-mib", "256").parse::<usize>().unwrap() * MIB;
    let page = arg("--page-kib", "1024").parse::<usize>().unwrap() * 1024;
    let cache = arg("--cache-pages", "64").parse::<usize>().unwrap();
    let reps = arg("--reps", "3").parse::<usize>().unwrap();

    let s3 = Arc::new(S3::new(
        &endpoint,
        "s3ram-bench",
        &std::env::var("AWS_ACCESS_KEY_ID").unwrap_or_else(|_| "rfsdemo".into()),
        &std::env::var("AWS_SECRET_ACCESS_KEY").unwrap_or_else(|_| "rfsdemo-secret-key".into()),
    ));
    s3.ensure_bucket().expect("bucket");

    let runs: Vec<Map<String, Value>> = (0..reps)
        .map(|r| run_once(&s3, size, page, cache, r))
        .collect();
    let now: Map<String, Value> = METRICS
        .iter()
        .map(|(k, ..)| {
            (
                k.to_string(),
                json!(median(
                    runs.iter().map(|r| r[*k].as_f64().unwrap()).collect()
                )),
            )
        })
        .collect();

    println!("{}", Value::Object(now));
}
