# Governance

s3ram is maintained by [@rajuversespace](https://github.com/rajuversespace), who reviews,
merges and releases. This page says exactly what a pull request needs to be approved and merged.

## The one rule: numbers only go up

s3ram exists to make object storage behave as close to RAM as possible. A change to the library
(`rust/src`) is merged only if it makes the numbers better and none worse:

- **No metric worse** than the best earlier release (within a noise margin: 5%, or 15% for p99
  latency), and
- **at least one metric better** than every earlier release, beyond that margin.

A metric first judged worse is re-measured before the gate fails: 7 fresh interleaved rounds of the
candidate and that baseline, scored best-of over the fresh rounds only; it fails only if still worse.

The nine metrics are listed in [`rust/RELEASES.md`](rust/RELEASES.md) (sequential write, cold
reads, random 4 KiB, cached reads and writes, eviction).

Changes outside `rust/src` (docs, tests, the benchmark itself, CI, the Python prototype) are not
gated on numbers.

## Required checks on every pull request

Both must be green before merge. Both run on GitHub Actions; you need nothing local.

| Check | What it does |
|---|---|
| **CI** | `cargo fmt`, `clippy -D warnings`, unit tests (library and harness); `ruff` for Python |
| **Metrics** | builds RustFS with GetPart on the runner, runs the live tests against it, and if `rust/src` changed, runs the rule above head to head against every release and unreleased `main` (7 rounds, each build scored by its best round). The table is in the job summary. |

## How to get a library change merged

1. Open a pull request. The Metrics check measures it.
2. Read the table in the Metrics job summary: every metric `same` or `better`, at least one
   `better`.
3. Optional, to iterate faster: run the same gate locally with `uv run bench/release.py --check`
   in `rust/` against a local RustFS with GetPart (see [CONTRIBUTING.md](CONTRIBUTING.md#performance-changes-and-releases)).

A failing report is not the end: it tells you which metric got worse. Fix that, or say in the pull
request why the trade is worth it; the maintainer decides, and the rule only changes in its own
pull request.

## RustFS server updates

The Metrics check runs against a pinned RustFS commit (`RUSTFS_SHA` in `metrics.yml`). Daily, the
**RustFS bump** workflow builds the fork branch's head next to the pinned commit and runs the same
s3ram build against both (`bench/server_ab.py`, 7 rounds). If no metric is worse beyond its margin,
it opens a pull request moving the pin, with the table in its body; it lands like any other change.

## Review and merge

`main` is protected: nobody pushes to it directly, the maintainer included. Every change, releases
too, lands through a pull request with the required checks green.

- The Metrics check on the pull request decides; the maintainer re-runs it if a result looks like
  noise.
- Bug fixes need a regression test that fails without the fix. No earlier test is weakened,
  skipped or deleted.
- Releases are cut on GitHub Actions, never on a laptop: run the **Release gate** workflow on
  `main` with the version. It runs `release.py X.Y.Z` (the same rule against every earlier release),
  gives the release the next sci-fi codename and pushes it on a `release/vX.Y.Z` branch. After that
  pull request is merged, `release.py --tag X.Y.Z` tags it on `main`, and pushing the tag publishes
  the GitHub Release.

## Changing these rules

Open a pull request against this file that says what changes and why. The maintainer decides.
