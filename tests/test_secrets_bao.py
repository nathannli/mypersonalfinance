"""Tests for the OpenBao secret loader. No test reaches the network."""

from __future__ import annotations

import ast
import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

import secrets_bao
from secrets_bao import (
    EXPECTED_NAMES,
    BaoSecretsError,
    fetch_bao_secrets,
    load_bao_secrets,
)


def _literal_names(node, constants):
    """String names in a load call, resolving module-level constants."""
    if isinstance(node, ast.Constant):
        return {node.value} if isinstance(node.value, str) else set()
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        found = set()
        for element in node.elts:
            found |= _literal_names(element, constants)
        return found
    if isinstance(node, ast.Name) and node.id in constants:
        return {constants[node.id]}
    return set()


class ExpectedNamesAreRequestedTest(unittest.TestCase):
    """Every name Bao holds is asked for by some caller."""

    def test_every_expected_name_is_requested(self):
        from config import CONFIG_SECRET_NAMES

        root = Path(__file__).resolve().parents[1]
        files = [root / "config.py"]
        for package in ("scripts", "services"):
            files.extend(sorted((root / package).rglob("*.py")))
        trees = [ast.parse(path.read_text(encoding="utf-8")) for path in files]

        constants = {}
        for tree in trees:
            for node in tree.body:
                if (
                    isinstance(node, ast.Assign)
                    and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name)
                    and isinstance(node.value, ast.Constant)
                    and isinstance(node.value.value, str)
                ):
                    constants[node.targets[0].id] = node.value.value

        requested = set(CONFIG_SECRET_NAMES)
        for tree in trees:
            file_constants = {
                node.targets[0].id: node.value.value
                for node in tree.body
                if isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            }
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                name = getattr(func, "id", None) or getattr(func, "attr", None)
                if name not in {
                    "load_bao_secrets",
                    "fetch_bao_secrets",
                    "read_env",
                }:
                    continue
                for arg in node.args:
                    requested |= _literal_names(arg, {**constants, **file_constants})

        self.assertEqual(set(EXPECTED_NAMES) - requested, set())


class FakeRunner:
    """Stand in for the SSH call and record the command it received."""

    def __init__(
        self,
        *,
        returncode: int = 0,
        stdout: str = "",
        stderr: str = "",
        raises: BaseException | None = None,
    ) -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.raises = raises
        self.calls: list[list[str]] = []

    def __call__(self, command, timeout):
        self.calls.append(list(command))
        if self.raises is not None:
            raise self.raises
        return subprocess.CompletedProcess(
            command, self.returncode, self.stdout, self.stderr
        )

    @property
    def script(self) -> str:
        return self.calls[-1][-1]


class BaoTestCase(unittest.TestCase):
    def setUp(self) -> None:
        patcher = patch.dict(os.environ, {}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)


class TestNameMapping(BaoTestCase):
    def test_a_renamed_path_lands_on_the_repository_name(self):
        runner = FakeRunner(stdout='{"name": "WEALTHSIMPLE_EMAIL", "value": "e"}\n')

        applied = load_bao_secrets(["WS_EMAIL"], runner=runner)

        self.assertEqual(applied, {"WS_EMAIL": "e"})
        self.assertEqual(os.environ["WS_EMAIL"], "e")

    def test_the_remote_script_asks_for_the_bao_name(self):
        runner = FakeRunner(
            stdout='{"name": "TRANSACTION_LLM_API_KEY", "value": "k"}\n'
        )

        load_bao_secrets(["LLM_API_KEY"], runner=runner)

        self.assertIn("for name in TRANSACTION_LLM_API_KEY;", runner.script)
        self.assertNotIn("for name in LLM_API_KEY;", runner.script)


class TestScopedFetch(BaoTestCase):
    def test_no_ssh_when_every_name_is_already_set(self):
        os.environ["AMEX_USER"] = "u"
        os.environ["AMEX_PASSWORD"] = "p"
        runner = FakeRunner()

        applied = load_bao_secrets(["AMEX_USER", "AMEX_PASSWORD"], runner=runner)

        self.assertEqual(applied, {})
        self.assertEqual(runner.calls, [])

    def test_only_the_missing_names_are_requested(self):
        os.environ["AMEX_USER"] = "u"
        runner = FakeRunner(stdout='{"name": "AMEX_PASSWORD", "value": "p"}\n')

        load_bao_secrets(["AMEX_USER", "AMEX_PASSWORD"], runner=runner)

        self.assertIn("AMEX_PASSWORD", runner.script)
        self.assertNotIn("AMEX_USER", runner.script)


class TestMarker(BaoTestCase):
    def test_a_second_call_does_not_repeat_the_ssh(self):
        runner = FakeRunner(stdout='{"name": "AMEX_USER", "value": "u"}\n')

        load_bao_secrets(["AMEX_USER"], runner=runner)
        load_bao_secrets(["AMEX_USER"], runner=runner)

        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(os.environ["MPF_BAO_LOADED"], "AMEX_USER")

    def test_the_marker_lists_every_loaded_name(self):
        runner = FakeRunner(
            stdout='{"name": "AMEX_USER", "value": "u"}\n'
            '{"name": "AMEX_PASSWORD", "value": "p"}\n'
        )

        load_bao_secrets(["AMEX_USER", "AMEX_PASSWORD"], runner=runner)

        self.assertEqual(os.environ["MPF_BAO_LOADED"], "AMEX_PASSWORD,AMEX_USER")


class TestValues(BaoTestCase):
    def test_an_empty_value_is_not_set(self):
        runner = FakeRunner(stdout='{"name": "AMEX_USER", "value": ""}\n')

        applied = load_bao_secrets(["AMEX_USER"], runner=runner)

        self.assertEqual(applied, {})
        self.assertNotIn("AMEX_USER", os.environ)

    def test_a_missing_path_is_skipped(self):
        runner = FakeRunner(stdout='{"name": "AMEX_USER", "missing": true}\n')

        applied = load_bao_secrets(["AMEX_USER"], runner=runner)

        self.assertEqual(applied, {})
        self.assertNotIn("AMEX_USER", os.environ)

    def test_fetch_returns_empty_for_an_empty_path(self):
        runner = FakeRunner(stdout='{"name": "AMEX_USER", "value": ""}\n')

        stored = fetch_bao_secrets(["AMEX_USER"], runner=runner)

        self.assertEqual(stored, {"AMEX_USER": ""})


class TestFailures(BaoTestCase):
    def test_a_sealed_server_names_the_fix(self):
        runner = FakeRunner(returncode=2, stderr="sealed\n")

        with self.assertRaises(BaoSecretsError) as raised:
            load_bao_secrets(["AMEX_USER"], runner=runner)

        self.assertIn("sealed", str(raised.exception))
        self.assertIn("bao-unseal", str(raised.exception))

    def test_a_missing_token_names_the_fix(self):
        runner = FakeRunner(returncode=3, stderr="no-token\n")

        with self.assertRaises(BaoSecretsError) as raised:
            load_bao_secrets(["AMEX_USER"], runner=runner)

        self.assertIn("bao-login", str(raised.exception))

    def test_an_unreachable_host_names_the_host(self):
        runner = FakeRunner(returncode=255, stderr="ssh: connect failed\n")

        with self.assertRaises(BaoSecretsError) as raised:
            load_bao_secrets(["AMEX_USER"], runner=runner)

        self.assertIn("rpi4", str(raised.exception))

    def test_a_timeout_is_reported(self):
        runner = FakeRunner(raises=subprocess.TimeoutExpired("ssh", 1))

        with self.assertRaisesRegex(BaoSecretsError, "did not answer"):
            load_bao_secrets(["AMEX_USER"], runner=runner)

    def test_an_error_never_contains_a_value(self):
        runner = FakeRunner(
            returncode=1,
            stdout='{"name": "AMEX_USER", "value": "super-secret"}\n',
            stderr="boom\n",
        )

        with self.assertRaises(BaoSecretsError) as raised:
            load_bao_secrets(["AMEX_USER"], runner=runner)

        self.assertNotIn("super-secret", str(raised.exception))

    def test_a_non_json_line_is_rejected(self):
        runner = FakeRunner(stdout="not json\n")

        with self.assertRaisesRegex(BaoSecretsError, "not JSON"):
            load_bao_secrets(["AMEX_USER"], runner=runner)

    def test_a_record_without_a_name_is_rejected(self):
        runner = FakeRunner(stdout='{"value": "x"}\n')

        with self.assertRaisesRegex(BaoSecretsError, "without a name"):
            load_bao_secrets(["AMEX_USER"], runner=runner)


class TestRemoteScript(BaoTestCase):
    def test_the_script_checks_status_and_token_first(self):
        runner = FakeRunner(stdout='{"name": "AMEX_USER", "value": "u"}\n')

        load_bao_secrets(["AMEX_USER"], runner=runner)

        self.assertIn("bao status", runner.script)
        self.assertIn("bao token lookup", runner.script)
        self.assertIn("bao kv get -mount=secret -format=json", runner.script)

    def test_the_ssh_call_is_batch_mode(self):
        runner = FakeRunner(stdout='{"name": "AMEX_USER", "value": "u"}\n')

        load_bao_secrets(["AMEX_USER"], runner=runner)

        command = runner.calls[0]
        self.assertEqual(command[0], "ssh")
        self.assertIn("BatchMode=yes", command)
        self.assertIn(secrets_bao.BAO_HOST, command)


if __name__ == "__main__":
    unittest.main()
