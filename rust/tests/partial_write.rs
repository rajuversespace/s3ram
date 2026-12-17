//! Needs a live endpoint: `S3RAM_ENDPOINT` (skipped when unset).
//!
//! A write to a page that is not resident does not fetch it. Every way the stored bytes come
//! back under the written ones must give the same answer as a plain array.

use s3ram::client::S3;
use s3ram::ram::PagedRam;
use std::sync::Arc;

const PAGE: usize = 4096;

fn ram(key: &str, capacity: usize) -> Option<PagedRam> {
    let endpoint = std::env::var("S3RAM_ENDPOINT").ok()?;
    let s3 = Arc::new(S3::new(
        &endpoint,
        "s3ram-test",
        "rfsdemo",
        "rfsdemo-secret-key",
    ));
    s3.ensure_bucket().unwrap();
    Some(PagedRam::new(s3, key, 4 * PAGE, PAGE, capacity).unwrap())
}

fn check(ram: &mut PagedRam, shadow: &[u8], what: &str) {
    let mut all = vec![0u8; shadow.len()];
    ram.read(0, &mut all).unwrap();
    assert_eq!(all, shadow, "{what}");
}

#[test]
fn stored_bytes_merge_under_blind_writes_on_every_path() {
    let Some(mut ram) = ram("partial", 1) else {
        eprintln!("S3RAM_ENDPOINT unset: skipped");
        return;
    };
    let mut shadow: Vec<u8> = (0..4 * PAGE).map(|i| (i * 7 + 3) as u8).collect();
    ram.write(0, &shadow).unwrap();
    ram.drop_cache().unwrap();

    // Blind write, then a read inside the written range: served without completing the page.
    ram.write(100, &[1, 2, 3]).unwrap();
    shadow[100..103].copy_from_slice(&[1, 2, 3]);
    let mut b = [0u8; 3];
    ram.read(100, &mut b).unwrap();
    assert_eq!(b, [1, 2, 3], "partial hit");

    // A read of an unwritten byte of the same page completes it from storage.
    let mut one = [0u8; 1];
    ram.read(2000, &mut one).unwrap();
    assert_eq!(one[0], shadow[2000], "unwritten byte after a blind write");

    // Blind write on another page, evicted dirty (capacity 1): merged by the uploader.
    ram.write(PAGE + 10, &[9; 5]).unwrap();
    shadow[PAGE + 10..PAGE + 15].fill(9);
    ram.write(2 * PAGE + 4000, &[8; 50]).unwrap();
    shadow[2 * PAGE + 4000..2 * PAGE + 4050].fill(8);
    // Two blind ranges on one page, flushed while resident.
    ram.write(2 * PAGE + 10, &[7; 10]).unwrap();
    shadow[2 * PAGE + 10..2 * PAGE + 20].fill(7);
    ram.flush().unwrap();
    // Write again after the flush, then evict and reload everything cold.
    ram.write(2 * PAGE + 15, &[6; 10]).unwrap();
    shadow[2 * PAGE + 15..2 * PAGE + 25].fill(6);
    check(&mut ram, &shadow, "after evictions and a flush");
    ram.drop_cache().unwrap();
    check(&mut ram, &shadow, "cold, after drop_cache");
    ram.free().unwrap();
}

/// Readahead must skip a partial page: fetching it would replace its unmerged write with the
/// stored bytes.
#[test]
fn readahead_keeps_the_writes_of_a_partial_page() {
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
    let mut ram = PagedRam::new(s3, "readahead-partial", 8 * page, page, 16).unwrap();
    let mut shadow: Vec<u8> = (0..8 * page).map(|i| (i * 13 + 5) as u8).collect();
    ram.write(0, &shadow).unwrap();
    ram.drop_cache().unwrap();
    ram.write(5 * page + 10, &[42; 4]).unwrap();
    shadow[5 * page + 10..5 * page + 14].fill(42);
    let mut all = vec![0u8; 8 * page];
    ram.read(0, &mut all).unwrap(); // sequential faults: readahead window covers page 5
    assert!(all == shadow, "readahead lost the partial page's write");
    ram.free().unwrap();
}
