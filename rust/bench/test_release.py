"""Unit tests for release.check_baselines: python3 -m unittest discover -s rust/bench -p "test_*.py"."""

import unittest

from release import check_baselines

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


if __name__ == "__main__":
    unittest.main()
