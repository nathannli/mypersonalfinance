"""Smoke tests for the `python -m scripts.*` command entry points."""

import subprocess
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
COMMANDS = (
    "scripts.load_transactions",
    "scripts.validate_transaction_llm_gold",
    "scripts.categorize_etransfers",
    "scripts.review_transaction_research",
    "scripts.research_transaction_merchants",
    "scripts.pipeline_reminder",
    "scripts.download_wealthsimple_contributions",
    "scripts.load_registered_contributions",
)


class TestScriptEntryPoints(unittest.TestCase):
    def test_each_command_prints_help(self):
        for command in COMMANDS:
            with self.subTest(command=command):
                result = subprocess.run(
                    [sys.executable, "-m", command, "--help"],
                    cwd=PROJECT_ROOT,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("usage:", result.stdout.lower())
