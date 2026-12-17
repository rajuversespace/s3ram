## What and why

<!-- One or two lines. -->

## Checklist

- [ ] `cargo fmt --check`, `cargo clippy -- -D warnings`, `cargo test` pass (`rust/` and `rust/bench/harness/`)
- [ ] `ruff check .` passes (Python)
- [ ] Bug fix: a regression test that fails without the fix (how I checked: ...)
- [ ] No existing test weakened, skipped or deleted
- [ ] Changes `rust/src`: ran `uv run bench/release.py --check` on the final code and committed `rust/bench/pr-check.json` (verdict: pass)

## Numbers (library changes)

<!-- Paste the QA rule table printed by --check. See GOVERNANCE.md. -->
