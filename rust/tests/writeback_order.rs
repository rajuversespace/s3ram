//! Needs a live endpoint: `S3RAM_ENDPOINT` (skipped when unset).
//!
//! With one resident page, alternating writes to two pages evict each one dirty on every switch,
//! so uploads of the same page are queued back to back. The last write of each page must win.

use s3ram::client::S3;
use s3ram::ram::PagedRam;
use std::sync::Arc;

#[test]
fn the_last_write_of_a_page_wins_across_background_uploads() {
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
    let page = 64 * 1024;
    let mut ram = PagedRam::new(s3, "order", 2 * page, page, 1).unwrap();
    for round in 0..300u32 {
        let v = round.to_le_bytes();
        ram.write(0, &[v[0], v[1], 0xA0]).unwrap();
        ram.write(page, &[v[0], v[1], 0xB0]).unwrap();
    }
    ram.drop_cache().unwrap();
    let mut a = [0u8; 3];
    let mut b = [0u8; 3];
    ram.read(0, &mut a).unwrap();
    ram.read(page, &mut b).unwrap();
    let last = 299u32.to_le_bytes();
    assert_eq!(a, [last[0], last[1], 0xA0], "page 0 lost its last write");
    assert_eq!(b, [last[0], last[1], 0xB0], "page 1 lost its last write");
    ram.free().unwrap();
}
