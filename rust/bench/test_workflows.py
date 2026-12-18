"""Unit tests for the workflows: python3 -m unittest discover -s rust/bench -p "test_*.py"."""

import unittest
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
BASH_DEFAULT = "defaults:\n  run:\n"


class WorkflowShellTest(unittest.TestCase):
    def test_every_workflow_runs_bash_with_pipefail(self) -> None:
        # Regression: without `shell: bash` a step runs `bash -e` without pipefail, so
        # `pr_check.py | tee` passed the required Metrics check even when the QA rule failed.
        files = sorted(WORKFLOWS.glob("*.yml"))
        self.assertTrue(files)
        for f in files:
            text = f.read_text()
            start = text.find(BASH_DEFAULT)
            self.assertNotEqual(start, -1, f"{f.name}: no top-level defaults.run")
            block = text[start : text.find("\njobs:", start)]
            self.assertIn("    shell: bash\n", block, f"{f.name}: defaults.run.shell is not bash")
            for line in text.splitlines():
                if line.strip().startswith("shell:"):
                    self.assertEqual(line.strip(), "shell: bash", f"{f.name}: {line.strip()}")


class RustfsPinTest(unittest.TestCase):
    def test_only_metrics_yml_pins_rustfs(self) -> None:
        # The RustFS bump workflow rewrites the pin in metrics.yml only; a second copy would go stale.
        for f in sorted(WORKFLOWS.glob("*.yml")):
            if f.name == "metrics.yml":
                continue
            for line in f.read_text().splitlines():
                self.assertFalse(line.strip().startswith("RUSTFS_SHA:"), f"{f.name} pins RustFS: read it from metrics.yml")


if __name__ == "__main__":
    unittest.main()
