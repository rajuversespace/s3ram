# /// script
# requires-python = ">=3.12"
# ///
"""A/B two RustFS servers with the same s3ram build: is the new server at least as fast?

    uv run bench/server_ab.py --old http://127.0.0.1:9102 --new http://127.0.0.1:9103
                              [--rounds 7] [--out bench/server-ab.json] [--force]

Used by the RustFS bump workflow before it moves the pinned RustFS commit.

1. Builds the benchmark harness once, against the working tree (same client for both servers).
2. Runs it against the old and the new server interleaved for --rounds rounds (order alternates
   each round); every run asserts correctness.
3. Scores each server by its best round per metric (background load only slows a run down).
4. Rule: no server-bound metric worse on the new server than on the old one beyond its margin.
   The hot_* metrics never reach the server (client cache only), so they are reported, not gated.
   Metrics better beyond the margin are reported. Exit 1 if any gated metric is worse.
"""

from __future__ import annotations

import datetime
import json
import shutil
import sys
import tempfile
from pathlib import Path

from release import METRICS, RUST, best_of, build_harness, opt, quiet_machine, run

# Served from the client's page cache: a server change cannot move them, only machine noise can.
NOT_GATED = {"hot_read_1b", "hot_write_1b", "hot_copy_1mib"}


def compare(old: dict[str, float], new: dict[str, float]) -> tuple[dict[str, dict], list[str], list[str]]:
    """Per-metric change of `new` against `old`, plus the gated metrics worse and better beyond the margin."""
    changes, worse, better = {}, [], []
    for k, unit, higher, tol in METRICS:
        ratio = new[k] / old[k] if higher else old[k] / new[k]
        status = "WORSE" if ratio < 1 - tol else ("better" if ratio > 1 + tol else "same")
        gated = k not in NOT_GATED
        if gated and status == "WORSE":
            worse.append(k)
        elif gated and status == "better":
            better.append(k)
        changes[k] = {
            "unit": unit,
            "old": old[k],
            "new": new[k],
            "change_pct": round((ratio - 1) * 100, 1),
            "status": status,
            "margin_pct": round(tol * 100),
            "gated": gated,
        }
    return changes, worse, better


def table(changes: dict[str, dict]) -> str:
    """Markdown table for the job summary and the pull request body."""
    lines = ["| metric | old | new | change | status |", "|---|---|---|---|---|"]
    for k, c in changes.items():
        status = c["status"] if c["gated"] else f"{c['status']} (client-only, not gated)"
        lines.append(f"| {k} ({c['unit']}) | {c['old']:.2f} | {c['new']:.2f} | {c['change_pct']:+.1f}% | {status} |")
    return "\n".join(lines)


def main() -> int:
    if "--help" in sys.argv or "-h" in sys.argv:
        print(__doc__)
        return 0
    if "--old" not in sys.argv or "--new" not in sys.argv:
        sys.exit("usage: server_ab.py --old URL --new URL [--rounds 7] [--out FILE] [--force]")
    old_ep, new_ep = opt("--old", ""), opt("--new", "")
    rounds = int(opt("--rounds", "7"))
    out = Path(opt("--out", str(RUST / "bench" / "server-ab.json")))

    quiet_machine()
    scratch = Path(tempfile.mkdtemp(prefix="s3ram-server-ab-"))
    try:
        print("1. build: harness against the working tree")
        binary = build_harness(RUST, scratch / "target")
        print(f"2. measure: {rounds} rounds, old ({old_ep}) and new ({new_ep}) interleaved")
        runs: dict[str, list[dict[str, float]]] = {"old": [], "new": []}
        endpoints = {"old": old_ep, "new": new_ep}
        for i in range(rounds):
            for side in ("old", "new") if i % 2 == 0 else ("new", "old"):
                runs[side].append(run(binary, endpoints[side]))
            print(f"   round {i + 1}/{rounds} done")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    old, new = best_of(runs["old"]), best_of(runs["new"])
    changes, worse, better = compare(old, new)
    passed = not worse
    print("3. rule: no server-bound metric worse on the new server than on the old one beyond its margin")
    print(table(changes))
    print(f"   {'PASS' if passed else 'FAIL'}: worse: {', '.join(worse) or 'none'}; better: {', '.join(better) or 'none'}")

    report = {
        "date": datetime.date.today().isoformat(),
        "rounds": rounds,
        "old_endpoint": old_ep,
        "new_endpoint": new_ep,
        "verdict": "pass" if passed else "fail",
        "worse": worse,
        "better": better,
        "changes": changes,
        "table": table(changes),
    }
    out.write_text(json.dumps(report, indent=2) + "\n")
    print(f"4. wrote {out}")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
