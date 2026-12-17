# /// script
# requires-python = ">=3.12"
# ///
"""A/B regression gate: run the accepted binary (A) and the candidate (B) interleaved on the same
server, compare medians, fail if any metric of B is worse than A beyond its tolerance.

usage: uv run bench/gate.py LABEL A_BIN B_BIN [--rounds 3] [--a-env K=V,...] [--b-env K=V,...]
On PASS the candidate's medians are appended to bench/progress.jsonl.
"""

import json
import os
import statistics
import subprocess
import sys
from pathlib import Path

METRICS = [  # name, unit, higher_is_better, tolerance
    ("seq_write", "MiB/s", True, 0.10),
    ("cold_seq_read", "MiB/s", True, 0.10),
    ("cold_4k_p50", "us", False, 0.10),
    ("cold_4k_p99", "us", False, 0.25),
    ("mixed_4k", "us/op", False, 0.10),
    ("hot_read_1b", "ns/op", False, 0.10),
    ("hot_write_1b", "ns/op", False, 0.10),
    ("hot_copy_1mib", "GiB/s", True, 0.10),
]


def opt(name: str, default: str) -> str:
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default


def env(spec: str) -> dict[str, str]:
    extra = dict(kv.split("=", 1) for kv in spec.split(",") if kv)
    return {**os.environ, **extra}


def run(binary: str, environ: dict[str, str]) -> dict[str, float]:
    out = subprocess.run([binary, "--reps", "1", "--json"], env=environ, check=True, capture_output=True, text=True)
    return json.loads(out.stdout.strip().splitlines()[-1])


def main() -> int:
    label, a_bin, b_bin = sys.argv[1:4]
    rounds = int(opt("--rounds", "3"))
    a_env, b_env = env(opt("--a-env", "")), env(opt("--b-env", ""))
    a_runs, b_runs = [], []
    for _ in range(rounds):
        a_runs.append(run(a_bin, a_env))
        b_runs.append(run(b_bin, b_env))
    a = {k: statistics.median(r[k] for r in a_runs) for k, *_ in METRICS}
    b = {k: statistics.median(r[k] for r in b_runs) for k, *_ in METRICS}
    print(f"gate {label}: A={Path(a_bin).name} vs B={Path(b_bin).name}, {rounds} interleaved rounds, correctness asserted in every run")
    print(f"{'metric':<15}{'A (accepted)':>14}{'B (candidate)':>15}{'change':>9}")
    failed = []
    for k, unit, higher, tol in METRICS:
        ratio = b[k] / a[k] if higher else a[k] / b[k]
        status = "REGRESSED" if ratio < 1 - tol else ("better" if ratio > 1 + tol else "same")
        if status == "REGRESSED":
            failed.append(k)
        print(f"{k:<15}{a[k]:>14.2f}{b[k]:>15.2f}{(ratio - 1) * 100:>+8.1f}%  {status} ({unit})")
    if failed:
        print(f"GATE: FAIL ({', '.join(failed)})")
        return 1
    with open(Path(__file__).with_name("progress.jsonl"), "a") as f:
        f.write(json.dumps({"label": label, "metrics": b}) + "\n")
    print("GATE: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
