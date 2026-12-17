# /// script
# requires-python = ">=3.12"
# ///
"""Release notes for one release, from its committed record: `python3 bench/release_notes.py 0.3.0`.

Prints Markdown: title line first (`# ...`), then the head-to-head against the previous release and
the comparison with real RAM. Used by .github/workflows/release.yml; stdlib only.
"""

import json
import sys
from pathlib import Path

BENCH = Path(__file__).resolve().parent
METRICS = [  # name, unit, higher_is_better (same order as release.py)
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


def times(value: float, ram: float, higher: bool) -> str:
    ratio = ram / value if higher else value / max(ram, 1e-9)
    return f"{ratio:,.0f}x" if ratio >= 10 else f"{ratio:.1f}x"


def main() -> int:
    version = sys.argv[1].removeprefix("rust-v")
    r = json.loads((BENCH / "releases" / f"{version}.json").read_text())
    name = f"s3ram rust v{version}" + (f" — {r['codename']}" if r.get("codename") else "")
    out = [f"# {name}", ""]
    if r.get("vs_all"):
        out += [
            "Shipped because, run head to head against every earlier release on the same server, no metric",
            "was worse than the best of them (within its noise margin) and at least one beat all of them.",
            "",
            f"| metric | best earlier release | v{version} | change |",
            "|---|---|---|---|",
        ]
        for k, unit, _ in METRICS:
            c = r["vs_all"][k]
            mark = {"better": " **better than all**", "same": "", "WORSE": " WORSE"}[c["status"]]
            out.append(f"| {k} ({unit}) | {c['best_old']:.2f} ({c['best_old_release']}) | {c['new']:.2f} | {c['change_pct']:+.1f}%{mark} |")
    elif r.get("vs_base"):
        out += [
            f"Shipped because, run head to head against `{r['base']}` on the same server, no metric got worse",
            "beyond its noise tolerance and at least one got better (the QA rule).",
            "",
            f"| metric | {r['base']} | v{version} | change |",
            "|---|---|---|---|",
        ]
        for k, unit, _ in METRICS:
            c = r["vs_base"].get(k)
            if c:
                mark = {"better": " **better**", "same": "", "WORSE": " WORSE"}[c["status"]]
                out.append(f"| {k} ({unit}) | {c['base']:.2f} | {c['new']:.2f} | {c['change_pct']:+.1f}%{mark} |")
    else:
        out += ["First release: the baseline every later release is gated against."]
    shown = r.get("remeasured", {}).get("metrics") or r["metrics"]
    ram_file = BENCH / "ram.json"
    if ram_file.exists():
        ram = json.loads(ram_file.read_text())["metrics"]
        out += [
            "",
            "## Compared with real RAM",
            "",
            "Same phases on plain memory of the same machine (1.0x = RAM speed).",
            "",
            "| metric | real RAM | this release | slower than RAM |",
            "|---|---|---|---|",
        ]
        out += [f"| {k} ({unit}) | {ram[k]:.2f} | {shown[k]:.2f} | {times(shown[k], ram[k], hi)} |" for k, unit, hi in METRICS]
    out += ["", "All releases and the method: [`rust/RELEASES.md`](https://github.com/rajuversespace/s3ram/blob/main/rust/RELEASES.md)."]
    print("\n".join(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
