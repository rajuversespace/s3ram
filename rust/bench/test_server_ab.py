"""Unit tests for server_ab.compare: python3 -m unittest discover -s rust/bench -p "test_*.py"."""

import unittest

from release import METRICS
from server_ab import NOT_GATED, compare, table

BASE = {k: 100.0 for k, *_ in METRICS}
HIGHER = {k: hi for k, _, hi, _ in METRICS}


def scaled(metric: str, factor: float) -> dict[str, float]:
    """BASE with `metric` made `factor` times better (factor < 1: worse)."""
    new = dict(BASE)
    new[metric] = 100.0 * factor if HIGHER[metric] else 100.0 / factor
    return new


class CompareTest(unittest.TestCase):
    def test_identical_is_same(self) -> None:
        changes, worse, better = compare(BASE, dict(BASE))
        self.assertEqual((worse, better), ([], []))
        self.assertTrue(all(c["status"] == "same" for c in changes.values()))

    def test_worse_beyond_margin(self) -> None:
        for metric in ("seq_write", "cold_4k_p50"):  # higher and lower is better
            changes, worse, better = compare(BASE, scaled(metric, 0.9))
            self.assertEqual(worse, [metric])
            self.assertEqual(better, [])
            self.assertEqual(changes[metric]["status"], "WORSE")

    def test_better_beyond_margin(self) -> None:
        for metric in ("cold_seq_read", "mixed_4k"):
            changes, worse, better = compare(BASE, scaled(metric, 1.1))
            self.assertEqual((worse, better), ([], [metric]))
            self.assertEqual(changes[metric]["status"], "better")

    def test_exactly_at_margin_is_same(self) -> None:
        for metric in ("seq_write", "cold_4k_p50"):
            for factor in (0.95, 1.05):
                changes, worse, better = compare(BASE, scaled(metric, factor))
                self.assertEqual((worse, better), ([], []), (metric, factor))
                self.assertEqual(changes[metric]["status"], "same")

    def test_p99_has_wider_margin(self) -> None:
        _, worse, _ = compare(BASE, scaled("cold_4k_p99", 0.9))
        self.assertEqual(worse, [])
        _, worse, _ = compare(BASE, scaled("cold_4k_p99", 0.8))
        self.assertEqual(worse, ["cold_4k_p99"])

    def test_client_only_metrics_reported_not_gated(self) -> None:
        self.assertEqual(NOT_GATED, {"hot_read_1b", "hot_write_1b", "hot_copy_1mib"})
        for metric in sorted(NOT_GATED):
            for factor in (0.5, 2.0):
                changes, worse, better = compare(BASE, scaled(metric, factor))
                self.assertEqual((worse, better), ([], []), (metric, factor))
                self.assertFalse(changes[metric]["gated"])
                self.assertEqual(changes[metric]["status"], "WORSE" if factor < 1 else "better")
        self.assertIn("not gated", table(compare(BASE, scaled("hot_read_1b", 0.5))[0]))


if __name__ == "__main__":
    unittest.main()
