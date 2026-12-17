# s3ram

An unfinished S3 multipart upload used as memory.

S3 now has `GetPart`: read one part of a multipart upload before it is completed. That makes an
upload that is never completed behave like addressable storage: `UploadPart` writes a slot,
`GetPart` reads it back, `AbortMultipartUpload` frees it.

- `s3ram.py`: byte RAM. One part per byte (at most 10,000 bytes). The fun version.
- `s3ram_pages.py`: paged RAM. One part per page (1 MiB by default), a local LRU page cache,
  dirty pages flushed with parallel `UploadPart`, small cold reads served by a ranged `GetPart`.

Both run their own correctness checks against a shadow copy and print `PASS` or `FAIL`.

## Run

Needs [uv](https://docs.astral.sh/uv/) and an S3 endpoint that serves `GetPart`.

```sh
export AWS_ACCESS_KEY_ID=... AWS_SECRET_ACCESS_KEY=...
uv run s3ram.py --endpoint http://127.0.0.1:9100
uv run s3ram_pages.py --endpoint http://127.0.0.1:9100 --size-mib 256 --page-kib 1024
```

On RustFS, `GetPart` needs [rustfs/gateway#1887](https://github.com/rustfs/gateway/pull/1887)
plus a RustFS handler that is not upstream yet.

## Numbers

Local single-node RustFS (release build), 4 data dirs on one SSD, loopback, Apple M5 Max,
macOS 26.7. "Syncs off" is `RUSTFS_DRIVE_SYNC_ENABLE=false`.

| | Syncs on | Syncs off |
|---|---|---|
| Byte RAM write (`UploadPart`, 1 byte) | 54 ms | 4.8 ms |
| Byte RAM read (`GetPart`, 1 byte) | 1.3 ms | 0.5 ms |
| Paged write, 256 MiB, 16 workers | 21 MiB/s | 226 MiB/s |
| Paged cold read, 256 MiB, 16 workers | 1.6 GiB/s | 1.7 GiB/s |
| Paged 4 KiB cold ranged read | 0.77 ms | 0.77 ms |
| Paged cached byte op | 0.9 µs | 0.9 µs |

With syncs on, every write waits for a full disk flush (~46 ms on macOS), server-wide, so
parallel writes do not help. RAM does not need to survive a crash, so syncs can go.

## Rust client

`rust/` is the fast version: pages live in local memory (cached access runs at RAM speed), dirty
pages go back in the background, small cold reads use ranged `GetPart`. Every release is gated
head to head against the previous one and shown next to real RAM in
[`rust/RELEASES.md`](rust/RELEASES.md).

## How s3ram compares

Other ways to use S3 as memory or as a disk, as their own READMEs and docs describe them:

| | Approach | Read / write | Client cache | Platforms | License |
|---|---|---|---|---|---|
| **s3ram** | in-process memory, one multipart part per page, `GetPart` reads | read/write | LRU page cache, background write-back | Rust, Python | MIT or Apache-2.0 |
| [s3backer](https://github.com/archiecobbs/s3backer) | FUSE file or NBD device, one object per block | read/write | block cache, write-back, read ahead | Linux, macOS | GPL-2.0+ |
| [nbdkit S3 plugin](https://libguestfs.org/nbdkit-S3-plugin.1.html) | NBD device (Python, boto3), one object per block | read/write (read-only for a single object) | | | BSD-3-Clause |
| [hypernbd](https://github.com/hyperfile/hypernbd) | nbdkit plugin, own copy-on-write object format | read/write, snapshots, optional WAL | local node cache | Linux (`nbd-client`) | Apache-2.0 |
| [mmapurl](https://github.com/Noeda/mmapurl) | `mmap` of one object via userfaultfd, ranged `GET` | read-only | page eviction, sequential read ahead | 64-bit Linux | ISC |
| [s3map](https://github.com/cbrewster/s3map) | `mmap` via userfaultfd, one object per chunk | read/write | periodic background flush | Linux | none stated |
| [Mountpoint](https://github.com/awslabs/mountpoint-s3) (adjacent) | file system over objects | reads; writes new files sequentially, no edits | | Linux | Apache-2.0 |
| [s3fs](https://github.com/s3fs-fuse/s3fs-fuse) (adjacent) | FUSE file system over objects | random writes rewrite the whole object | | Linux, macOS, FreeBSD | GPL-2.0 |

Numbers will come from the [Rivals workflow](.github/workflows/rivals.yml) (first run pending):
the benchmark harness phases against s3ram, s3backer and mmapurl on the same RustFS server, best of
interleaved rounds, table in the job summary. s3ram reads with `GetPart`, a RustFS extension; the
rivals use plain `GET`/`PUT`. s3backer runs twice: with its default kernel page cache in front, and
with `--directIO` so its block cache (same size as s3ram's) is the only cache. mmapurl ignores the
page and cache settings (4 KiB pages, its own read ahead, 128 MiB cap), so its cold 4 KiB and mixed
reads are marked not comparable; it is read-only, so its write metrics are n/a.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for scope, use cases and the rules every change follows.

## Is it RAM?

No. A cold 4 KiB read is ~0.8 ms, thousands of times slower than DRAM. It fits as a slow
overflow tier behind the local cache, or as a swap backend through a block device on Linux.
With syncs off, data is not durable: treat it like memory and expect to lose it.

## License

Licensed under either of [Apache License 2.0](LICENSE-APACHE) or [MIT](LICENSE-MIT), at your option.
Unless you say otherwise, any contribution you submit is dual licensed the same way.
