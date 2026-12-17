#!/usr/bin/env python3
"""s3ram against s3backer and mmapurl on one S3 server: the harness phases, best of N rounds.

Rounds are interleaved (each round runs every tool once, in a rotated order) so a slow patch on
the shared machine hits every tool, not one. Per metric the best round counts. A metric a tool
cannot express is null, shown as n/a.

    compare.py --harness H --driver D --rivals ~/rivals [--ram] [--json out.json]

Prints a markdown table (append it to $GITHUB_STEP_SUMMARY).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent

# (name, unit, higher_is_better), as in rust/bench/harness/src/main.rs
METRICS = [
    ("seq_write", "MiB/s", True),
    ("cold_seq_read", "MiB/s", True),
    ("cold_4k_p50", "us", False),
    ("cold_4k_p99", "us", False),
    ("mixed_4k", "us/op", False),
    ("hot_read_1b", "ns/op", False),
    ("hot_write_1b", "ns/op", False),
    ("hot_copy_1mib", "GiB/s", True),
    ("evict_write_p50", "us", False),
]

Result = dict[str, float | None]
TOOL_TIMEOUT_S = 40 * 60  # one tool, one round; a hung FUSE mount must not eat the job


def run_json(cmd: list[str], env: dict[str, str]) -> Result:
    print("+", " ".join(cmd), file=sys.stderr, flush=True)
    out = subprocess.run(cmd, env=env, check=True, stdout=subprocess.PIPE, text=True, timeout=TOOL_TIMEOUT_S).stdout
    last = out.strip().splitlines()[-1]
    parsed: Result = json.loads(last)
    return parsed


def s3(env: dict[str, str], endpoint: str, method: str, path: str, *extra: str) -> None:
    """One signed request with curl's SigV4 (no AWS CLI needed)."""
    user = f"{env['AWS_ACCESS_KEY_ID']}:{env['AWS_SECRET_ACCESS_KEY']}"
    cmd = ["curl", "-sS", "-o", "/dev/null", "-w", "%{http_code}", "--aws-sigv4"]
    cmd += ["aws:amz:us-east-1:s3", "--user", user, "-X", method, *extra, f"{endpoint}/{path}"]
    code = subprocess.run(cmd, check=True, capture_output=True, text=True).stdout
    if method == "PUT" and not extra and code == "409":  # bucket exists already
        return
    if not code.startswith("2"):  # DELETE answers 204
        raise RuntimeError(f"{method} /{path}: HTTP {code}")


def best(rounds: list[Result]) -> Result:
    out: Result = {}
    for name, _, higher in METRICS:
        vals = [v for r in rounds if (v := r.get(name)) is not None]
        out[name] = (max(vals) if higher else min(vals)) if vals else None
    return out


def fmt(v: float | None) -> str:
    if v is None:
        return "n/a"
    return f"{v:.3g}" if v < 100 else f"{v:.0f}"


def table(results: dict[str, Result]) -> str:
    tools = list(results)
    lines = [
        "| metric | unit | better | " + " | ".join(tools) + " |",
        "|---|---|---|" + "---|" * len(tools),
    ]
    for name, unit, higher in METRICS:
        cells = " | ".join(fmt(results[t].get(name)) for t in tools)
        lines.append(f"| {name} | {unit} | {'higher' if higher else 'lower'} | {cells} |")
    return "\n".join(lines)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--endpoint", default="http://127.0.0.1:9102")
    p.add_argument("--harness", required=True, help="s3ram-bench binary")
    p.add_argument("--driver", required=True, help="rivals-driver binary")
    p.add_argument("--rivals", default=str(Path.home() / "rivals"), help="setup.sh PREFIX")
    p.add_argument("--rounds", type=int, default=3)
    p.add_argument("--size-mib", type=int, default=256)
    p.add_argument("--page-kib", type=int, default=1024)
    p.add_argument("--cache-pages", type=int, default=64)
    p.add_argument(
        "--fuse-hot-ops",
        type=int,
        default=200_000,
        help="hot byte ops per pass for s3backer (each is a FUSE round trip; per-op mean)",
    )
    p.add_argument("--tools", default="s3ram,s3backer,mmapurl")
    p.add_argument("--ram", action="store_true", help="add the real RAM row")
    p.add_argument("--json", help="write per-round and best results here")
    a = p.parse_args()

    env = dict(os.environ)
    env.setdefault("AWS_ACCESS_KEY_ID", "rfsdemo")
    env.setdefault("AWS_SECRET_ACCESS_KEY", "rfsdemo-secret-key")
    rivals = Path(a.rivals)
    shape = ["--size-mib", str(a.size_mib), "--page-kib", str(a.page_kib)]
    shape += ["--cache-pages", str(a.cache_pages)]
    tools = a.tools.split(",") + (["ram"] if a.ram else [])
    state = Path(tempfile.mkdtemp(prefix="rivals-"))

    if "mmapurl" in tools:
        # mmapurl maps an existing object: upload the bytes every round starts from (rep 0)
        data = state / "data.bin"
        subprocess.run([a.driver, "gen", *shape, "--out", str(data)], check=True)
        s3(env, a.endpoint, "PUT", "rivals-mmapurl")
        s3(env, a.endpoint, "PUT", "rivals-mmapurl/data.bin", "-T", str(data))
        data.unlink()
    if "s3backer" in tools:
        s3(env, a.endpoint, "PUT", "rivals-s3backer")

    def s3backer_env(rnd: int) -> dict[str, str]:
        e = dict(env)
        e.update(
            S3BACKER=str(rivals / "bin" / "s3backer"),
            ENDPOINT=a.endpoint,
            BUCKET="rivals-s3backer",
            PREFIX=f"{state.name}/round{rnd}/",  # a fresh volume per round, like a new upload
            MNT=str(state / "mnt"),
            STATE=str(state / "s3backer"),
            SIZE_MIB=str(a.size_mib),
            PAGE_KIB=str(a.page_kib),
            CACHE_PAGES=str(a.cache_pages),
        )
        return e

    def run(tool: str, rnd: int) -> Result:
        if tool == "s3ram":
            return run_json([a.harness, "--endpoint", a.endpoint, "--reps", "1", *shape], env)
        if tool == "ram":
            return run_json([a.harness, "--backend", "ram", "--reps", "1", *shape], env)
        if tool == "mmapurl":
            e = dict(env, MMAPURL_ENDPOINT=a.endpoint, AWS_DEFAULT_REGION="us-east-1")
            cmd = [a.driver, "--backend", "mmapurl", "--lib", str(rivals / "lib" / "libmmapurl.so")]
            return run_json([*cmd, "--url", "s3://rivals-mmapurl/data.bin", *shape], e)
        if tool == "s3backer":
            e = s3backer_env(rnd)
            ctl = str(HERE / "s3backer.sh")
            subprocess.run([ctl, "up"], env=e, check=True)
            try:
                cmd = [a.driver, "--backend", "file", "--path", str(state / "mnt" / "file")]
                cmd += ["--drop-cmd", f"{ctl} cycle", "--hot-ops", str(a.fuse_hot_ops)]
                return run_json([*cmd, *shape], e)
            finally:
                subprocess.run([ctl, "down"], env=e, check=True)
                subprocess.run([ctl, "erase"], env=e, check=True)
        raise ValueError(f"unknown tool {tool}")

    rounds: dict[str, list[Result]] = {t: [] for t in tools}
    for rnd in range(a.rounds):
        order = tools[rnd % len(tools) :] + tools[: rnd % len(tools)]
        for tool in order:
            rounds[tool].append(run(tool, rnd))

    if "mmapurl" in tools:
        s3(env, a.endpoint, "DELETE", "rivals-mmapurl/data.bin")

    results = {t: best(rs) for t, rs in rounds.items()}
    if a.json:
        Path(a.json).write_text(json.dumps({"best": results, "rounds": rounds}, indent=1) + "\n")
    print(table(results))
    return 0


if __name__ == "__main__":
    sys.exit(main())
