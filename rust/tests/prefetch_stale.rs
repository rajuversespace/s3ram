//! Needs a live endpoint: `S3RAM_ENDPOINT` (skipped when unset).
//!
//! A sequential reader prefetches pages ahead. If one of them is then written and evicted before
//! the reader gets to it, the prefetched copy is stale and must not be used.

use s3ram::client::S3;
use s3ram::ram::PagedRam;
use std::sync::Arc;
use std::time::Duration;

#[test]
fn a_page_written_after_its_prefetch_reads_back_the_write() {
    let Ok(endpoint) = std::env::var("S3RAM_ENDPOINT") else {
        eprintln!("S3RAM_ENDPOINT unset: skipped");
        return;
    };
    let s3 = Arc::new(S3::new(
        &endpoint,
        "s3ram-test",
        "rfsdemo",
        "rfsdemo-secret-key",
    ));
    s3.ensure_bucket().unwrap();
    let page = 128 * 1024; // above the ranged-read limit, so whole-page reads fault
    let mut ram = PagedRam::new(s3, "prefetch-stale", 16 * page, page, 4).unwrap();
    let mut shadow: Vec<u8> = (0..16 * page).map(|i| (i * 31 + 7) as u8).collect();
    ram.write(0, &shadow).unwrap();
    ram.drop_cache().unwrap();

    let mut buf = vec![0u8; page];
    for p in 0..3 {
        ram.read(p * page, &mut buf).unwrap(); // third sequential fault starts prefetching 3..
    }
    std::thread::sleep(Duration::from_millis(200)); // let the prefetches land (old bytes)

    ram.write(5 * page + 100, &[99; 8]).unwrap(); // page 5 changes after its prefetch
    shadow[5 * page + 100..5 * page + 108].fill(99);
    for p in 8..12 {
        ram.read(p * page, &mut buf).unwrap(); // capacity 4: page 5 is evicted dirty
    }
    ram.read(5 * page, &mut buf).unwrap();
    assert!(
        buf == shadow[5 * page..6 * page],
        "read the stale prefetched copy of page 5"
    );
    ram.free().unwrap();
}
