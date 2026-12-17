//! Cold sequential read throughput vs readahead depth and workers (same session, same noise).
use s3ram::client::S3;
use s3ram::ram::PagedRam;
use std::sync::Arc;
use std::time::Instant;

fn main() {
    let s3 = Arc::new(S3::new(
        "http://127.0.0.1:9102",
        "s3ram-bench",
        "rfsdemo",
        "rfsdemo-secret-key",
    ));
    let (size, page) = (256 << 20, 1 << 20);
    let mut ram = PagedRam::new(s3, "seqread", size, page, 64).unwrap();
    let data = vec![5u8; size];
    ram.write(0, &data).unwrap();
    ram.flush().unwrap();
    let mut buf = vec![0u8; page];
    for round in 0..2 {
        for (workers, ra) in [(16, 16), (32, 32), (64, 64), (32, 64)] {
            ram.workers = workers;
            ram.readahead = ra;
            ram.drop_cache().unwrap();
            let t = Instant::now();
            for a in (0..size).step_by(page) {
                ram.read(a, &mut buf).unwrap();
            }
            let mibs = 256.0 / t.elapsed().as_secs_f64();
            println!("round {round} workers {workers:>2} readahead {ra:>2}: {mibs:7.0} MiB/s");
        }
    }
    ram.free().unwrap();
}
