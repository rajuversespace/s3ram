//! Where a cold read's time goes: `cargo run --release --example latency -- http://127.0.0.1:9102`
use s3ram::client::S3;
use std::time::Instant;

fn p50(mut xs: Vec<f64>) -> f64 {
    xs.sort_by(f64::total_cmp);
    xs[xs.len() / 2]
}

fn main() {
    let ep = std::env::args()
        .nth(1)
        .unwrap_or("http://127.0.0.1:9102".into());
    let s3 = S3::new(&ep, "s3ram-bench", "rfsdemo", "rfsdemo-secret-key");
    s3.ensure_bucket().unwrap();
    let up = s3.create_upload("lat").unwrap();
    s3.upload_part("lat", &up, 1, &vec![7u8; 1 << 20]).unwrap();
    let time = |f: &dyn Fn()| {
        (0..20).for_each(|_| f());
        p50((0..300)
            .map(|_| {
                let t = Instant::now();
                f();
                t.elapsed().as_secs_f64() * 1e6
            })
            .collect())
    };
    let bucket = time(&|| {
        s3.ensure_bucket().unwrap();
    });
    let ranged = time(&|| {
        s3.get_part("lat", &up, 1, Some("bytes=4096-8191")).unwrap();
    });
    let missing = time(&|| {
        assert!(s3.get_part("lat", &up, 2, None).unwrap().is_none());
    });
    let sign = {
        let t = Instant::now();
        for _ in 0..10000 {
            let _ = s3ram::sigv4::Signer::new("a", "b", "us-east-1").sign(
                "GET",
                "h",
                "/b/k",
                "part=&partNumber=1&uploadId=x",
            );
        }
        t.elapsed().as_secs_f64() * 1e6 / 10000.0
    };
    println!("sign only (uncached key)    {sign:8.1} us");
    println!("PUT bucket (exists, 409)    {bucket:8.1} us   <- client + HTTP + auth floor");
    println!("GetPart part never uploaded {missing:8.1} us   <- + upload lookup, no data read");
    println!("GetPart 4 KiB ranged        {ranged:8.1} us   <- + part metadata + data read");
    s3.abort("lat", &up).unwrap();
}
