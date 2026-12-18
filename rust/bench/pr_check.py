# /// script
# requires-python = ">=3.12"
# ///
"""Verify a pull request's metrics report: `python3 rust/bench/pr_check.py` (stdlib only).

`uv run bench/release.py --check` writes rust/bench/pr-check.json: the QA-rule result of the
working tree against every release, plus a hash of rust/src. This script, run by the Metrics
workflow, passes when the library is unchanged, or when the report passed AND was made from
exactly the rust/src in the pull request (a stale report fails).
"""

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

RUST = Path(__file__).resolve().parents[1]
REPORT = RUST / "bench" / "pr-check.json"


def source_hash() -> str:
    """sha256 over every file under rust/src: its path, then its bytes."""
    h = hashlib.sha256()
    for f in sorted(p for p in (RUST / "src").rglob("*") if p.is_file()):
        h.update(f.relative_to(RUST).as_posix().encode() + b"\0")
        h.update(f.read_bytes())
    return h.hexdigest()


def confirmed(c: dict[str, Any]) -> str:
    """Both verdicts of a metric first judged WORSE and then re-measured, else nothing."""
    f = c.get("confirm")
    if not f:
        return ""
    return f" (confirmed: first WORSE {c['change_pct']:+.1f}%, fresh {f['rounds']} rounds {f['change_pct']:+.1f}%)"


def main() -> int:
    if not REPORT.exists():
        print("FAIL: rust/src changed but rust/bench/pr-check.json is missing.")
        print("Run `uv run bench/release.py --check` in rust/ and commit the report.")
        return 1
    r = json.loads(REPORT.read_text())
    if r["source_hash"] != source_hash():
        print("FAIL: pr-check.json was made from different rust/src than this pull request.")
        print("Re-run `uv run bench/release.py --check` on your final code and commit the report.")
        return 1
    print(f"report: {r['date']}, {r['rounds']} rounds against {', '.join(r['baselines'])}")
    for k, c in r["vs_all"].items():
        print(
            f"  {k:<16}{c['best_old']:>12.2f} ({c['best_old_release']}) -> {c['new']:>10.2f}  {c['change_pct']:+6.1f}%  {c['status']}{confirmed(c)}"
        )
    if r["verdict"] != "pass":
        print("FAIL: the QA rule failed: no metric may be worse than the best baseline, one must beat all.")
        return 1
    print("PASS: QA rule met on this exact code. The maintainer re-runs the gate before merging.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
