# Contributing to s3ram

What a pull request needs to be approved and merged: [GOVERNANCE.md](GOVERNANCE.md).

Thanks for your interest! s3ram turns an unfinished S3 multipart upload into memory
(`UploadPart` writes, `GetPart` reads). The goal is simple: get as close to real RAM speed as
storage allows, and prove every step with numbers.

## Scope

**Welcome**

- **Speed**: anything that makes a metric in [`rust/RELEASES.md`](rust/RELEASES.md) better
  (caching, prefetch, fewer round trips, smarter write-back, lower per-request cost).
- **Correctness**: new tests, especially ones that catch a real bug and fail without the fix.
- **Backends**: running s3ram against another S3 service that serves `GetPart`
  (AWS S3, RustFS, others) and reporting what works and what differs.
- **Workloads**: new benchmark phases that model a real use (below). Each one must also run
  on the real-RAM yardstick, so every release can be compared with plain memory.
- **Docs**: shorter and clearer is better.

**Use cases we aim at**

- A slow, large overflow tier behind a fast local cache (working set in RAM, the rest in S3).
- Scratch space for batch jobs that outgrow a machine's memory.
- Swap or block-device experiments on Linux (`nbd`, `ublk`) backed by S3 parts.
- Teaching and demos of S3 multipart internals and caching.

**Out of scope**

- Durable or production storage. s3ram is memory: data is gone when the upload is aborted,
  and storage may run with syncs off. Do not build databases or backups on it.
- Avoiding storage bills or provider terms. Incomplete upload parts are billed storage on AWS
  and most providers; nothing here may claim otherwise or try to hide usage.
- Anything that touches buckets or uploads you do not own, or weakens request signing.

Not sure? Open an issue describing the use case before writing code.

## Rules for every pull request

1. **Checks pass**: `cargo fmt --check`, `cargo clippy --all-targets -- -D warnings` and
   `cargo test` in `rust/` and `rust/bench/harness/`, plus `ruff check .` for Python. CI runs
   these on every pull request.
2. **A bug fix comes with a regression test** that fails without the fix. Say in the PR how you
   checked that (for example: "reverted the fix, test failed").
3. **Never weaken, skip or delete an existing test** to make a change pass. If you change
   locked behaviour on purpose, say which test and why, and replace it in the same PR.
4. **One change per PR**, small and focused; conventional commit titles (`fix:`, `feat:`, `perf:`).
5. **No secrets** in code, issues or logs.
6. **License**: by contributing you agree your work is dual licensed under MIT OR Apache-2.0,
   like the rest of the project.

## Performance changes and releases

Speed is measured, not argued. A maintainer runs the release gate locally:

```sh
cd rust && uv run bench/release.py X.Y.Z
```

It runs the checks and the live tests, rebuilds **every** earlier release from its tag with the
current benchmark, runs them all interleaved with the candidate on the same server (5 rounds), and
applies the **QA rule**:

- on every metric, no worse than the best earlier release (within a 5% noise margin; 15% for
  p99 latency), and
- on at least one metric, better than all earlier releases beyond that margin.

A release that fails the rule does not ship. Passing releases get the next sci-fi codename
(*Escape Velocity 11.2*, *Gravity 9.81*, ...), and their numbers go into `RELEASES.md` next to
real RAM measured on the same machine.

Pushing a release tag runs the Release workflow: it re-runs the checks on the tagged commit and
publishes the GitHub Release with the release's numbers against the previous release and real RAM.

To measure your change yourself you need an S3 endpoint that serves `GetPart`; the live tests
and the benchmark read it from `S3RAM_ENDPOINT` / `--endpoint`. Include your numbers in the PR;
the maintainer's head-to-head run decides.
