# Governance

s3ram is maintained by [@rajuversespace](https://github.com/rajuversespace), who reviews,
merges and releases. This page says exactly what a pull request needs to be approved and merged.

## The one rule: numbers only go up

s3ram exists to make object storage behave as close to RAM as possible. A change to the library
(`rust/src`) is merged only if it makes the numbers better and none worse:

- **No metric worse** than the best earlier release (within a noise margin: 5%, or 15% for p99
  latency), and
- **at least one metric better** than every earlier release, beyond that margin.

The nine metrics are listed in [`rust/RELEASES.md`](rust/RELEASES.md) (sequential write, cold
reads, random 4 KiB, cached reads and writes, eviction).

Changes outside `rust/src` (docs, tests, the benchmark itself, CI, the Python prototype) are not
gated on numbers.

## Required checks on every pull request

Both must be green before review:

| Check | What it verifies |
|---|---|
| **CI** | `cargo fmt`, `clippy -D warnings`, tests (library and harness); `ruff` for Python |
| **Metrics** | if `rust/src` changed: `rust/bench/pr-check.json` passed the rule above and was made from exactly this code |

## How to get a library change merged

1. Start a local RustFS with GetPart (see [CONTRIBUTING.md](CONTRIBUTING.md#performance-changes-and-releases)).
2. Plug in your machine and close heavy apps: the gate refuses to run on battery or under load.
3. In `rust/`, run `uv run bench/release.py --check`. It runs the checks and live tests, then your
   code against every release (and unreleased `main`) on the same server, and writes
   `rust/bench/pr-check.json`.
4. Commit the report with your change. Re-run it if you change `rust/src` again: a report made
   from other code fails the Metrics check.
5. Open the pull request and fill in the template.

A failing report is not the end: it tells you which metric got worse. Fix that, or say in the pull
request why the trade is worth it; the maintainer decides, and the rule only changes in its own
pull request.

## Review and merge

`main` is protected: nobody pushes to it directly, the maintainer included. Every change, releases
too, lands through a pull request with the required checks green.

- The maintainer re-runs `--check` on the pull request before merging; that result decides.
- Bug fixes need a regression test that fails without the fix. No earlier test is weakened,
  skipped or deleted.
- Releases are cut with `uv run bench/release.py X.Y.Z`, which applies the same rule against every
  earlier release, gives the release the next sci-fi codename and commits it on a `release/vX.Y.Z`
  branch. After that pull request is merged, `release.py --tag X.Y.Z` tags it on `main`, and pushing
  the tag publishes the GitHub Release.

## Changing these rules

Open a pull request against this file that says what changes and why. The maintainer decides.
