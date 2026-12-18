# /// script
# requires-python = ">=3.12"
# ///
"""Release a version of the s3ram Rust crate, only if it beats the last release.

    uv run bench/release.py 0.2.0 [--rounds 3] [--endpoint http://127.0.0.1:9102]
    uv run bench/release.py --ram-only     # re-measure the real-RAM yardstick, re-render RELEASES.md
    uv run bench/release.py --remeasure    # re-run every release with today's harness (like with like)
    uv run bench/release.py --tag 0.2.0    # after the release pull request is merged: tag it on main
    uv run bench/release.py --check        # a contributor's gate: no release, writes bench/pr-check.json

Refuses to run on battery power or on a busy machine (numbers would be noise); --force overrides.

1. Checks: cargo fmt --check, cargo clippy -D warnings, cargo test (live endpoint).
2. Builds the benchmark harness against the working tree and against every release tag; all use
   the current harness, so they are measured the same way.
3. Runs the candidate and EVERY old release interleaved for --rounds rounds (default 5) on the
   same server; every run asserts correctness. Each build is scored by its best round per metric
   (background load only slows a run down, so the best round is the least disturbed).
4. QA rule: on every metric the candidate is no worse than the best old release (within that
   metric's noise margin), and on at least one it beats every old release beyond the margin.
   A metric first judged WORSE is confirmed: --confirm-rounds (default 7) fresh interleaved rounds
   of only the candidate and that baseline (one pass per baseline), best-of over the fresh rounds
   only; it stays WORSE only if still beyond the margin (a one-off lucky round is noise).
5. Measures the same phases on plain memory (bench/ram.json): every release is shown against it.
6. On pass: writes bench/releases/<version>.json, regenerates RELEASES.md, bumps Cargo.toml and
   commits on branch release/v<version>. Never pushes. main is protected: the release lands by
   pull request, then `--tag <version>` tags the merged commit and the tag push publishes it.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pr_check import source_hash

RUST = Path(__file__).resolve().parents[1]
REPO = RUST.parent
HARNESS = RUST / "bench" / "harness"
BENCH = RUST / "bench"
RELEASES = RUST / "bench" / "releases"
AUTHOR = ["-c", "user.name=rajuversespace", "-c", "user.email=246842698+rajuversespace@users.noreply.github.com"]

# Release codenames, used in order; each pairs a sci-fi idea with its real number.
CODENAMES = [
    "Escape Velocity 11.2",  # km/s to leave Earth
    "Gravity 9.81",  # m/s^2 at Earth's surface
    "Light Speed 299792",  # km/s in vacuum
    "Event Horizon 2.95",  # km, Schwarzschild radius of the Sun
    "Orbital Velocity 7.8",  # km/s in low Earth orbit
    "Warp Factor 9.975",
    "Lagrange Point 1.5",  # million km from Earth to L2
    "Planck 6.626",  # x 10^-34 J s
    "Hubble Constant 70",  # km/s/Mpc
    "Neutron Star 1.4",  # solar masses, Chandrasekhar limit
    "Kuiper Belt 30",  # AU, inner edge
    "Cosmic Background 2.725",  # kelvin
    "Dark Energy 68",  # percent of the universe
    "Parsec 3.26",  # light years
    "Alpha Centauri 4.37",  # light years
    "Oort Cloud 100000",  # AU
]

# name, unit, higher_is_better, noise margin. A release must be no worse than the best old
# release on every metric (within the margin) and beat all old releases on one (beyond it).
METRICS = [
    ("seq_write", "MiB/s", True, 0.05),
    ("cold_seq_read", "MiB/s", True, 0.05),
    ("cold_4k_p50", "us", False, 0.05),
    ("cold_4k_p99", "us", False, 0.15),  # tail latency is noisier than a median
    ("mixed_4k", "us/op", False, 0.05),
    ("hot_read_1b", "ns/op", False, 0.05),
    ("hot_write_1b", "ns/op", False, 0.05),
    ("hot_copy_1mib", "GiB/s", True, 0.05),
    ("evict_write_p50", "us", False, 0.05),
]


def sh(*cmd: str, cwd: Path = RUST, env: dict[str, str] | None = None) -> str:
    out = subprocess.run(cmd, check=False, cwd=cwd, env={**os.environ, **(env or {})}, capture_output=True, text=True)
    if out.returncode != 0:
        sys.exit(f"FAILED: {' '.join(cmd)}\n{out.stdout[-3000:]}{out.stderr[-3000:]}")
    return out.stdout


def opt(name: str, default: str) -> str:
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default


def next_codename() -> str:
    used = {json.loads(p.read_text()).get("codename") for p in RELEASES.glob("*.json")}
    free = [c for c in CODENAMES if c not in used]
    if not free:
        sys.exit("out of codenames: add more to CODENAMES")
    return free[0]


def version_key(tag: str) -> tuple[int, ...]:
    return tuple(int(x) for x in tag.removeprefix("rust-v").split("."))


def release_tags() -> list[str]:
    return sorted(sh("git", "tag", "--list", "rust-v*", cwd=REPO).split(), key=version_key)


def quiet_machine() -> None:
    """Refuse to benchmark when the numbers would be noise: on battery (macOS throttles the CPU)
    or with the machine already busy. Override with --force."""
    if "--force" in sys.argv or os.environ.get("GITHUB_ACTIONS"):  # a CI runner is dedicated to the job
        return
    power = ""
    if sys.platform == "darwin":
        power = subprocess.run(["pmset", "-g", "batt"], check=False, capture_output=True, text=True).stdout
    if "Battery Power" in power:
        sys.exit("refusing to benchmark on battery power (CPU is throttled): plug in, or pass --force")
    load = os.getloadavg()[0]
    limit = (os.cpu_count() or 8) / 4
    if load > limit:
        sys.exit(f"refusing to benchmark: 1-minute load {load:.1f} > {limit:.0f}; wait for a quiet machine, or pass --force")


def remeasure(rounds: int, endpoint: str) -> None:
    """Re-run every release with today's harness, interleaved, plus real RAM in the same session,
    so the tables compare like with like. Each release keeps its at-release numbers too."""
    quiet_machine()
    tags = release_tags()
    harness_rev = sh("git", "rev-parse", "--short", "HEAD", cwd=REPO).strip()
    scratch = Path(tempfile.mkdtemp(prefix="s3ram-remeasure-"))
    try:
        bins = {}
        for tag in tags:
            sh("git", "worktree", "add", "--quiet", "--detach", str(scratch / tag), tag, cwd=REPO)
            bins[tag] = build_harness(scratch / tag / RUST.name, scratch / f"target-{tag}")
            print(f"   built {tag}")
        runs: dict[str, list[dict[str, float]]] = {t: [] for t in tags}
        for i in range(rounds):
            for tag in tags:
                runs[tag].append(run(bins[tag], endpoint))
            print(f"   round {i + 1}/{rounds} done")
        measure_ram(bins[tags[-1]])
    finally:
        for tag in tags:
            subprocess.run(["git", "worktree", "remove", "--force", str(scratch / tag)], check=False, cwd=REPO, capture_output=True)
        shutil.rmtree(scratch, ignore_errors=True)
    today = datetime.date.today().isoformat()
    for tag in tags:
        f = RELEASES / f"{tag.removeprefix('rust-v')}.json"
        record = json.loads(f.read_text())
        record["remeasured"] = {
            "date": today,
            "harness": harness_rev,
            "metrics": best_of(runs[tag]),
        }
        f.write_text(json.dumps(record, indent=2) + "\n")
    render_releases()


def last_release() -> str | None:
    tags = release_tags()
    return tags[-1] if tags else None


def build_harness(lib_root: Path, target: Path) -> Path:
    """Build the current harness against the crate at `lib_root`; return the binary path."""
    harness = lib_root / "bench" / "harness"
    if harness.resolve() != HARNESS:
        shutil.rmtree(harness, ignore_errors=True)
        shutil.copytree(HARNESS, harness, ignore=shutil.ignore_patterns("target"))
    sh("cargo", "build", "--release", "--quiet", cwd=harness, env={"CARGO_TARGET_DIR": str(target)})
    return target / "release" / "s3ram-bench"


def run(binary: Path, endpoint: str, *extra: str) -> dict[str, float]:
    return json.loads(sh(str(binary), "--reps", "1", "--endpoint", endpoint, *extra).strip().splitlines()[-1])


def measure_ram(binary: Path) -> dict[str, float]:
    """The same phases on plain memory of this machine: the yardstick every release is shown against."""
    ram = json.loads(sh(str(binary), "--reps", "3", "--backend", "ram").strip().splitlines()[-1])
    (RUST / "bench" / "ram.json").write_text(json.dumps({"date": datetime.date.today().isoformat(), "metrics": ram}, indent=2) + "\n")
    return ram


def times_ram(value: float, ram: float, higher: bool) -> str:
    """How many times worse than real RAM (1.0x = RAM speed)."""
    ratio = ram / value if higher else value / max(ram, 1e-9)
    return f"{ratio:,.0f}x" if ratio >= 10 else f"{ratio:.1f}x"


def shown(record: dict) -> dict[str, float]:
    """The numbers the tables show: the latest same-harness re-measure, else the at-release run."""
    return record.get("remeasured", {}).get("metrics") or record["metrics"]


def label(record: dict) -> str:
    mark = " †" if "remeasured" in record else ""
    name = f"{record['version']} *{record['codename']}*" if record.get("codename") else record["version"]
    return name + mark


def render_releases() -> None:
    rows = sorted((json.loads(p.read_text()) for p in RELEASES.glob("*.json")), key=lambda r: [int(x) for x in r["version"].split(".")])
    head = "| version | date | " + " | ".join(f"{k} {'↑' if hi else '↓'} ({u})" for k, u, hi, _ in METRICS) + " |"
    sep = "|" + "---|" * (len(METRICS) + 2)
    lines = [
        "# s3ram (Rust) releases",
        "",
        "Generated by `bench/release.py`. A release ships only if, run head to head against every earlier",
        "release on the same server, no metric is worse than the best of them (within a 5% noise margin,",
        "15% for p99) and at least one metric beats all of them beyond that margin.",
        "Arrows: higher or lower is better. Setup: local single-node RustFS (release, one data dir on a",
        "RAM disk, syncs off), loopback, Apple M5 Max; 256 MiB RAM, 1 MiB pages, 64 cached pages.",
        "Rows marked † were re-measured together with today's harness (`release.py --remeasure`), so they",
        "compare like with like; the numbers from release day stay in each `bench/releases/<version>.json`.",
        "",
        head,
        sep,
    ]
    ram_file = RUST / "bench" / "ram.json"
    ram = json.loads(ram_file.read_text()) if ram_file.exists() else None
    if ram:
        lines.append(f"| **real RAM** | {ram['date']} | " + " | ".join(f"**{ram['metrics'][k]:.2f}**" for k, *_ in METRICS) + " |")
    for r in rows:
        lines.append(f"| {label(r)} | {r['date']} | " + " | ".join(f"{shown(r)[k]:.2f}" for k, *_ in METRICS) + " |")
    if ram:
        lines += [
            "",
            "## Compared with real RAM",
            "",
            "Times slower than plain memory on the same machine running the same phases (1.0x = RAM speed).",
            'Real RAM\'s "cold" is a read after the CPU caches were flushed. Timer resolution is ~42 ns.',
            "",
            "| version | " + " | ".join(k for k, *_ in METRICS) + " |",
            "|" + "---|" * (len(METRICS) + 1),
        ]
        for r in rows:
            lines.append(f"| {label(r)} | " + " | ".join(times_ram(shown(r)[k], ram["metrics"][k], hi) for k, _, hi, _ in METRICS) + " |")
    lines += ["", "Each release's head-to-head numbers against its base are in `bench/releases/<version>.json`.", ""]
    (RUST / "RELEASES.md").write_text("\n".join(lines))


def best_of(runs: list[dict[str, float]]) -> dict[str, float]:
    """Each metric's best value across rounds (max if higher is better, else min)."""
    return {k: (max if hi else min)(r[k] for r in runs) for k, _, hi, _ in METRICS}


def judge(k: str, best_old: float, new: float) -> dict[str, float | str]:
    """Metric `k`'s change and status (WORSE / better / same) against `best_old`, by its margin."""
    higher, tol = next((hi, tol) for name, _, hi, tol in METRICS if name == k)
    ratio = new / best_old if higher else best_old / new
    status = "WORSE" if ratio < 1 - tol else ("better" if ratio > 1 + tol else "same")
    return {"best_old": best_old, "new": new, "change_pct": round((ratio - 1) * 100, 1), "status": status}


Runs = list[dict[str, float]]
Change = dict[str, Any]  # one metric's row in the report


def confirm(k: str, fresh_old: Runs, fresh_b: Runs) -> Change:
    """Re-judge metric `k`, first judged WORSE, on fresh rounds only: best-of over the new rounds
    of the baseline and of the candidate (a lucky first-pass round no longer decides). Still
    WORSE beyond the margin, or else "same"."""
    pick = max if next(hi for name, _, hi, _ in METRICS if name == k) else min
    result = judge(k, pick(r[k] for r in fresh_old), pick(r[k] for r in fresh_b))
    if result["status"] != "WORSE":
        result["status"] = "same"
    return {**result, "rounds": len(fresh_b), "baseline_rounds": [r[k] for r in fresh_old], "candidate_rounds": [r[k] for r in fresh_b]}


def fresh_rounds(run_one: Callable[[Path], dict[str, float]], old_bin: Path, b_bin: Path, rounds: int) -> tuple[Runs, Runs]:
    """`rounds` interleaved rounds of only the baseline and the candidate, baseline first."""
    old: Runs = []
    new: Runs = []
    for _ in range(rounds):
        old.append(run_one(old_bin))
        new.append(run_one(b_bin))
    return old, new


def qa(
    baselines: list[str],
    old: dict[str, dict[str, float]],
    b: dict[str, float],
    recheck: Callable[[str], tuple[Runs, Runs]] | None = None,
) -> tuple[dict[str, Change], bool]:
    """`recheck(baseline)` measures fresh rounds of that baseline and the candidate: run once per
    baseline holding the best value of any metric first judged WORSE (see `confirm`)."""
    changes: dict[str, Change] = {}
    for k, _, higher, tol in METRICS:
        best_tag = (max if higher else min)(baselines, key=lambda t: old[t][k])
        changes[k] = {**judge(k, old[best_tag][k], b[k]), "best_old_release": best_tag, "margin_pct": round(tol * 100)}
    if recheck:
        for tag in dict.fromkeys(c["best_old_release"] for c in changes.values() if c["status"] == "WORSE"):
            print(f"   confirming WORSE against {tag}: fresh rounds of it and the candidate")
            fresh_old, fresh_b = recheck(tag)
            for k, c in changes.items():
                if c["status"] == "WORSE" and c["best_old_release"] == tag and "confirm" not in c:
                    c["confirm"] = {**confirm(k, fresh_old, fresh_b), "first_status": "WORSE"}
                    c["status"] = c["confirm"]["status"]
    print(f"   {'metric':<16}{'best baseline':>22}{'candidate':>12}{'change':>9}")
    worse, better = [], []
    for k, unit, *_ in METRICS:
        c = changes[k]
        (worse if c["status"] == "WORSE" else better if c["status"] == "better" else []).append(k)
        shown = c["status"]
        if "confirm" in c:
            f = c["confirm"]
            shown = f"WORSE, {'still WORSE' if f['status'] == 'WORSE' else 'same'} on {f['rounds']} fresh rounds ({f['change_pct']:+.1f}%)"
        print(f"   {k:<16}{c['best_old']:>12.2f} {c['best_old_release']:>9}{c['new']:>12.2f}{c['change_pct']:>+8.1f}%  {shown} ({unit})")
    if worse or not better:
        print(f"   FAIL: {'worse than a baseline: ' + ', '.join(worse) if worse else 'no metric beat every baseline beyond its margin'}")
    return changes, not worse and bool(better)


def tree(ref: str) -> str:
    """The git tree id of rust/src at `ref` (same id = same library code)."""
    return sh("git", "rev-parse", f"{ref}:rust/src", cwd=REPO).strip()


def check_baselines(olds: list[str], check: bool, tree_of: Callable[[str], str]) -> list[str]:
    """Every release, plus main in --check mode when main holds unreleased library code
    that differs from the candidate (comparing the candidate against itself can never pass)."""
    baselines = list(olds)
    if check and olds and tree_of("main") not in (tree_of(olds[-1]), tree_of("HEAD")):
        baselines.append("main")  # merged but not yet released work must not regress either
    return baselines


def main() -> int:
    if sys.argv[1] == "--tag":
        return tag(sys.argv[2])
    if sys.argv[1] == "--remeasure":
        print(f"re-measuring {len(release_tags())} releases with the current harness")
        remeasure(int(opt("--rounds", "3")), opt("--endpoint", "http://127.0.0.1:9102"))
        print((RUST / "RELEASES.md").read_text())
        return 0
    if sys.argv[1] == "--ram-only":
        scratch = Path(tempfile.mkdtemp(prefix="s3ram-ram-"))
        try:
            measure_ram(build_harness(RUST, scratch / "target"))
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        render_releases()
        print((RUST / "RELEASES.md").read_text())
        return 0
    check = sys.argv[1] == "--check"
    version = "check" if check else sys.argv[1]
    if not check and not re.fullmatch(r"\d+\.\d+\.\d+", version):
        sys.exit("version must be X.Y.Z, or --check")
    rounds, endpoint = int(opt("--rounds", "5")), opt("--endpoint", "http://127.0.0.1:9102")
    confirm_rounds = int(opt("--confirm-rounds", "7"))
    olds = release_tags()
    base = olds[-1] if olds else None
    if f"rust-v{version}" in olds:
        sys.exit(f"rust-v{version} already released")
    baselines = check_baselines(olds, check, tree)

    quiet_machine()
    print("1. checks: fmt, clippy, tests")
    for root in (RUST, HARNESS):
        sh("cargo", "fmt", "--check", cwd=root)
        sh("cargo", "clippy", "--release", "--all-targets", "--quiet", "--", "-D", "warnings", cwd=root)
    sh("cargo", "test", "--release", "--quiet", env={"S3RAM_ENDPOINT": endpoint})
    print("   PASS")

    scratch = Path(tempfile.mkdtemp(prefix="s3ram-release-"))
    try:
        print(f"2. build: candidate and every baseline ({', '.join(baselines) or 'none: first release'})")
        b_bin = build_harness(RUST, scratch / "target-candidate")
        old_bins = {}
        for ref in baselines:
            sh("git", "worktree", "add", "--quiet", "--detach", str(scratch / ref), ref, cwd=REPO)
            old_bins[ref] = build_harness(scratch / ref / RUST.name, scratch / f"target-{ref}")

        print(f"3. measure: {rounds} rounds, all builds interleaved on the same server")
        old_runs: dict[str, list[dict[str, float]]] = {t: [] for t in baselines}
        b_runs = []
        for i in range(rounds):
            for ref in baselines:
                old_runs[ref].append(run(old_bins[ref], endpoint))
            b_runs.append(run(b_bin, endpoint))
            print(f"   round {i + 1}/{rounds} done")
        ram = None if check else measure_ram(b_bin)
        b = best_of(b_runs)
        print("4. QA rule: no metric worse than the best baseline, at least one better than all of them")
        print("   (each build scored by its best round: background load only ever slows a run down)")
        changes, passed = {}, True
        old: dict[str, dict[str, float]] = {}
        if baselines:
            old = {t: best_of(old_runs[t]) for t in baselines}
            changes, passed = qa(
                baselines,
                old,
                b,
                lambda t: fresh_rounds(lambda path: run(path, endpoint), old_bins[t], b_bin, confirm_rounds),
            )
        else:
            for k, unit, *_ in METRICS:
                print(f"   {k:<16}{b[k]:>14.2f} ({unit})")
        print("   PASS" if passed else "")
    finally:
        for ref in baselines:
            subprocess.run(["git", "worktree", "remove", "--force", str(scratch / ref)], check=False, cwd=REPO, capture_output=True)
        shutil.rmtree(scratch, ignore_errors=True)

    if check:
        report = {
            "date": datetime.date.today().isoformat(),
            "source_hash": source_hash(),
            "rounds": rounds,
            "confirm_rounds": confirm_rounds,
            "baselines": baselines,
            "verdict": "pass" if passed else "fail",
            "vs_all": changes,
            "baseline_metrics": old,
        }
        (BENCH / "pr-check.json").write_text(json.dumps(report, indent=2) + "\n")
        print(f"5. wrote bench/pr-check.json (verdict: {report['verdict']}): commit it with your change")
        return 0 if passed else 1
    if not passed:
        return 1
    codename = next_codename()
    record: dict = {
        "version": version,
        "codename": codename,
        "date": datetime.date.today().isoformat(),
        "base": base,
        "metrics": b,
        "ram": ram,
        "vs_all": changes,
        "old_releases": old,
    }

    print(f"5. release rust-v{version}")
    RELEASES.mkdir(exist_ok=True)
    (RELEASES / f"{version}.json").write_text(json.dumps(record, indent=2) + "\n")
    render_releases()
    cargo = RUST / "Cargo.toml"
    cargo.write_text(re.sub(r'(?m)^version = "[^"]+"', f'version = "{version}"', cargo.read_text(), count=1))
    sh("cargo", "check", "--quiet")
    # main only changes through pull requests: commit on a release branch, tag after the merge.
    sh("git", "switch", "--quiet", "-c", f"release/v{version}", cwd=REPO)
    sh("git", "add", "rust", cwd=REPO)
    sh("git", *AUTHOR, "commit", "--quiet", "-m", f'release(rust): v{version} "{codename}"', cwd=REPO)
    print(f"   committed on branch release/v{version}: push it, open a pull request, merge it, then run")
    print(f"   `uv run bench/release.py --tag {version}` on the updated main and push the tag")
    return 0


def tag(version: str) -> int:
    """Tag the merged release commit on main (the Release workflow publishes on the tag push)."""
    if sh("git", "branch", "--show-current", cwd=REPO).strip() != "main":
        sys.exit("run --tag on main, after the release pull request is merged and pulled")
    record = RELEASES / f"{version}.json"
    if not record.exists():
        sys.exit(f"{record.relative_to(REPO)} is not on main: merge the release pull request first")
    codename = json.loads(record.read_text())["codename"]
    sh("git", *AUTHOR, "tag", "-a", f"rust-v{version}", "-m", f's3ram rust v{version} "{codename}"', cwd=REPO)
    print(f'tagged rust-v{version} "{codename}": git push origin rust-v{version}')
    return 0


if __name__ == "__main__":
    sys.exit(main())
