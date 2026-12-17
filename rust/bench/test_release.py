"""Unit tests for release.check_baselines and the WORSE confirmation: python3 -m unittest discover -s rust/bench -p "test_*.py"."""

import io
import unittest
from collections.abc import Callable
from contextlib import redirect_stdout
from typing import Any

from release import METRICS, check_baselines, confirm, qa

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


def runs(*values: float) -> list[dict[str, float]]:
    return [{K: v} for v in values]


def rounds_of(pairs: list[tuple[float, float]]) -> Callable[[], tuple[dict[str, float], dict[str, float]]]:
    """A fake runner: each call is one interleaved round, (baseline, candidate)."""
    it = iter(pairs)

    def one_round() -> tuple[dict[str, float], dict[str, float]]:
        o, b = next(it)
        return {K: o}, {K: b}

    return one_round


class ConfirmTest(unittest.TestCase):
    def test_real_regression_stays_worse(self) -> None:
        c = confirm(K, runs(110, 111, 112), runs(100, 101, 102), rounds_of([(100, 110)] * 7), 7)
        self.assertEqual(c["status"], "WORSE")
        self.assertEqual(c["candidate_rounds"], [110] * 7)

    def test_one_off_lucky_baseline_round_becomes_same(self) -> None:
        # Regression: CI run 50066254265 failed evict_write_p50 on one lucky baseline round
        # (92.22 vs 103.27) that the next run did not reproduce. The candidate's first rounds
        # were all disturbed; given as many rounds again it reaches its own floor.
        c = confirm(K, runs(110, 111, 112), runs(100, 120, 121), rounds_of([(120, 112), (121, 101), (119, 113)]), 3)
        self.assertEqual(c["status"], "same")
        self.assertEqual((c["best_old"], c["new"]), (100, 101))

    def test_confirmation_never_reports_better(self) -> None:
        c = confirm(K, runs(110), runs(100), rounds_of([(100, 50)]), 1)
        self.assertEqual(c["status"], "same")


class QaConfirmTest(unittest.TestCase):
    def setUp(self) -> None:
        good = {k: (200.0 if hi else 50.0) for k, _, hi, _ in METRICS}  # beats the baseline
        self.old = {"rust-v0.3.0": {k: 100.0 for k, *_ in METRICS}}
        self.b = {**good, K: 110.0}  # 10% worse on K, better on the rest

    def qa(self, status: str) -> tuple[dict[str, Any], bool, list[tuple[str, str]]]:
        calls: list[tuple[str, str]] = []

        def recheck(k: str, tag: str) -> dict[str, Any]:
            calls.append((k, tag))
            return {"best_old": 100.0, "new": 101.0, "change_pct": -1.0, "status": status, "rounds": 7}

        with redirect_stdout(io.StringIO()):
            changes, passed = qa(["rust-v0.3.0"], self.old, self.b, recheck)
        return changes, passed, calls

    def test_only_worse_metrics_are_rechecked_and_both_verdicts_recorded(self) -> None:
        changes, passed, calls = self.qa("same")
        self.assertEqual(calls, [(K, "rust-v0.3.0")])
        self.assertTrue(passed)
        self.assertEqual(changes[K]["status"], "same")
        self.assertEqual(changes[K]["confirm"]["first"]["status"], "WORSE")
        self.assertEqual(changes[K]["confirm"]["rounds"], 7)

    def test_confirmed_worse_still_fails(self) -> None:
        changes, passed, _ = self.qa("WORSE")
        self.assertFalse(passed)
        self.assertEqual(changes[K]["status"], "WORSE")


if __name__ == "__main__":
    unittest.main()
