"""Unit tests for release.check_baselines and the WORSE confirmation: python3 -m unittest discover -s rust/bench -p "test_*.py"."""

import io
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from pr_check import confirmed
from release import METRICS, Runs, check_baselines, confirm, fresh_rounds, qa

OLDS = ["rust-v0.1.0", "rust-v0.2.0", "rust-v0.3.0"]


def trees(**ids: str) -> dict[str, str]:
    return {"rust-v0.1.0": "t1", "rust-v0.2.0": "t2", "rust-v0.3.0": "t3", **ids}


class CheckBaselinesTest(unittest.TestCase):
    def test_candidate_is_main_skips_main(self) -> None:
        # Regression: a manual run on main compared main against itself and could never pass.
        t = trees(main="t4", HEAD="t4")
        self.assertEqual(check_baselines(OLDS, True, t.__getitem__), OLDS)

    def test_pull_request_adds_unreleased_main(self) -> None:
        t = trees(main="t4", HEAD="t5")
        self.assertEqual(check_baselines(OLDS, True, t.__getitem__), [*OLDS, "main"])

    def test_main_equal_to_last_release_skips_main(self) -> None:
        t = trees(main="t3", HEAD="t5")
        self.assertEqual(check_baselines(OLDS, True, t.__getitem__), OLDS)

    def test_release_mode_never_adds_main(self) -> None:
        t = trees(main="t4", HEAD="t5")
        self.assertEqual(check_baselines(OLDS, False, t.__getitem__), OLDS)

    def test_first_release_has_no_baselines(self) -> None:
        self.assertEqual(check_baselines([], True, {"main": "a", "HEAD": "b"}.__getitem__), [])


K = "evict_write_p50"  # lower is better, 5% margin
HI = "seq_write"  # higher is better, 5% margin
P99 = "cold_4k_p99"  # lower is better, 15% margin


def runs(k: str, *values: float) -> Runs:
    return [{k: v} for v in values]


class ConfirmTest(unittest.TestCase):
    def test_real_regression_stays_worse(self) -> None:
        c = confirm(K, runs(K, 100, 101), runs(K, 110, 111))
        self.assertEqual((c["status"], c["rounds"], c["candidate_rounds"]), ("WORSE", 2, [110, 111]))

    def test_never_reports_better(self) -> None:
        self.assertEqual(confirm(K, runs(K, 100), runs(K, 50))["status"], "same")

    def test_higher_is_better_scores_the_max(self) -> None:
        # max: 100 vs 96 (-4%, same); min would be 90 vs 80 (-11%, WORSE).
        self.assertEqual(confirm(HI, runs(HI, 100, 90), runs(HI, 96, 80))["status"], "same")

    def test_lower_is_better_scores_the_min(self) -> None:
        # min: 100 vs 104 (same); max would be 130 vs 150 (WORSE).
        self.assertEqual(confirm(K, runs(K, 100, 130), runs(K, 104, 150))["status"], "same")

    def test_margin_edges(self) -> None:
        for k, old, new, status in [
            (HI, 100, 95.1, "same"),  # -4.9%
            (HI, 100, 94.9, "WORSE"),  # -5.1%
            (P99, 100, 100 / 0.86, "same"),  # -14%, inside the p99 margin of 15%
            (P99, 100, 100 / 0.84, "WORSE"),  # -16%
        ]:
            with self.subTest(k=k, new=new):
                self.assertEqual(confirm(k, runs(k, old), runs(k, new))["status"], status)


class FreshRoundsTest(unittest.TestCase):
    def test_interleaves_baseline_first(self) -> None:
        calls: list[Path] = []

        def fake_run(path: Path) -> dict[str, float]:
            calls.append(path)
            return {K: float(len(calls))}

        old, new = fresh_rounds(fake_run, Path("old"), Path("new"), 3)
        self.assertEqual(calls, [Path("old"), Path("new")] * 3)
        self.assertEqual(([r[K] for r in old], [r[K] for r in new]), ([1, 3, 5], [2, 4, 6]))


TAGS = ["rust-v0.1.0", "rust-v0.2.0", "rust-v0.3.0"]


def first_pass(**overrides: dict[str, float]) -> dict[str, dict[str, float]]:
    """Every baseline at 100 on every metric, then per-tag overrides."""
    return {t: {**{k: 100.0 for k, *_ in METRICS}, **overrides.get(t.replace("rust-v", "v").replace(".", "_"), {})} for t in TAGS}


def candidate(**values: float) -> dict[str, float]:
    """Better than 100 on every metric (so the gate can pass), then overrides."""
    return {**{k: (200.0 if hi else 50.0) for k, _, hi, _ in METRICS}, **values}


class QaConfirmTest(unittest.TestCase):
    def qa(
        self, old: dict[str, dict[str, float]], b: dict[str, float], fresh: dict[str, tuple[Runs, Runs]]
    ) -> tuple[dict[str, Any], bool, list[str]]:
        calls: list[str] = []

        def recheck(tag: str) -> tuple[Runs, Runs]:
            calls.append(tag)
            return fresh[tag]

        with redirect_stdout(io.StringIO()):
            changes, passed = qa(TAGS, old, b, recheck)
        return changes, passed, calls

    def test_lucky_first_pass_baseline_round_no_longer_decides(self) -> None:
        # Regression: CI run 50076722685 failed hot_read_1b on one lucky baseline round.
        old = first_pass(v0_1_0={K: 90.0})
        changes, passed, calls = self.qa(old, candidate(**{K: 100.0}), {"rust-v0.1.0": (runs(K, 100, 102), runs(K, 101, 103))})
        c = changes[K]
        self.assertTrue(passed)
        self.assertEqual((calls, c["status"], c["confirm"]["first_status"]), (["rust-v0.1.0"], "same", "WORSE"))
        # first-pass numbers stay on the row; the fresh ones live only under confirm.
        self.assertEqual((c["best_old"], c["new"], c["confirm"]["best_old"], c["confirm"]["new"]), (90.0, 100.0, 100, 101))

    def test_good_first_pass_candidate_round_does_not_rescue_a_fresh_regression(self) -> None:
        old = first_pass(v0_1_0={K: 90.0})
        changes, passed, _ = self.qa(old, candidate(**{K: 95.0}), {"rust-v0.1.0": (runs(K, 100), runs(K, 110))})
        self.assertFalse(passed)
        self.assertEqual(changes[K]["status"], "WORSE")

    def test_one_pass_per_best_holding_baseline(self) -> None:
        # seq_write (higher) and hot_read_1b best in v0.2.0, evict_write (lower) best in v0.3.0.
        old = first_pass(v0_2_0={HI: 300.0, "hot_read_1b": 10.0}, v0_3_0={K: 10.0})
        both = {HI: 300.0, "hot_read_1b": 10.0, K: 10.0}
        fresh = {t: ([both], [both]) for t in ("rust-v0.2.0", "rust-v0.3.0")}
        changes, passed, calls = self.qa(old, candidate(**{HI: 250.0, "hot_read_1b": 12.0, K: 12.0}), fresh)
        self.assertEqual(calls, ["rust-v0.2.0", "rust-v0.3.0"])
        self.assertEqual({k: changes[k]["status"] for k in (HI, "hot_read_1b", K)}, dict.fromkeys((HI, "hot_read_1b", K), "same"))
        self.assertTrue(passed)

    def test_same_or_better_metrics_are_never_rechecked(self) -> None:
        changes, passed, calls = self.qa(first_pass(), candidate(**{K: 102.0}), {})
        self.assertEqual((calls, changes[K]["status"], "confirm" in changes[K], passed), ([], "same", False, True))


class PrCheckConfirmedTest(unittest.TestCase):
    def test_prints_both_verdicts(self) -> None:
        c = {"change_pct": -10.7, "confirm": {"rounds": 7, "change_pct": 0.8}}
        self.assertEqual(confirmed(c), " (confirmed: first WORSE -10.7%, fresh 7 rounds +0.8%)")
        self.assertEqual(confirmed({"change_pct": 1.0}), "")


if __name__ == "__main__":
    unittest.main()
