## What and why

<!-- One or two lines. -->

## Checklist

- [ ] `cargo fmt --check`, `cargo clippy -- -D warnings`, `cargo test` pass (`rust/` and `rust/bench/harness/`)
- [ ] `ruff check .` passes (Python)
- [ ] Bug fix: a regression test that fails without the fix (how I checked: ...)
- [ ] No existing test weakened, skipped or deleted
- [ ] Changes `rust/src`: the Metrics check passed (no metric worse, one better than every release)

## Numbers (library changes)

<!-- Optional: paste the table from the Metrics job summary. See GOVERNANCE.md. -->
