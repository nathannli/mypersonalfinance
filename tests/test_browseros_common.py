import ast
import asyncio
import json
import logging
import os
import pty
import re
import tempfile
import termios
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from scripts import browseros_common as common

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
BANK_MODULE = re.compile(r"^scripts\.(\w+_browseros_bridge|download_\w+)$")
# The Amex bridge keeps two Amex-only names from its own downloader (C6).
ALLOWED = {
    ("amex_browseros_bridge", "scripts.download_amex_transactions"): {
        "ACTION_TIMEOUT_SECONDS",
        "wait_for_amex_sms_code",
    }
}


def bank_imports(path: Path) -> list[str]:
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names if BANK_MODULE.match(a.name)]
            continue
        if not isinstance(node, ast.ImportFrom) or not node.module:
            continue
        if node.module == "scripts":
            found += [
                f"scripts.{a.name}"
                for a in node.names
                if BANK_MODULE.match(f"scripts.{a.name}")
            ]
            continue
        module, names = node.module, {alias.name for alias in node.names}
        if BANK_MODULE.match(module) and not names <= ALLOWED.get(
            (path.stem, module), set()
        ):
            found.append(f"{module}: {sorted(names)}")
    return found


class TestNoCrossBankImports(unittest.TestCase):
    def test_bridges_and_common_import_no_other_bank(self):
        paths = sorted(SCRIPTS.glob("*_browseros_bridge.py"))
        self.assertTrue(paths)
        for path in [*paths, SCRIPTS / "browseros_common.py"]:
            with self.subTest(module=path.stem):
                self.assertEqual(bank_imports(path), [])


def function_bodies(path: Path) -> dict[str, str]:
    """Top-level function name -> AST of its body, docstring dropped."""
    bodies = {}
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = node.body
        if ast.get_docstring(node) is not None:
            body = body[1:]
        bodies[node.name] = ast.dump(ast.Module(body=body, type_ignores=[]))
    return bodies


class TestNoCopiedHelpers(unittest.TestCase):
    def test_no_bridge_function_repeats_a_common_body(self):
        shared = {
            body: name
            for name, body in function_bodies(SCRIPTS / "browseros_common.py").items()
        }
        for path in sorted(SCRIPTS.glob("*_browseros_bridge.py")):
            with self.subTest(module=path.stem):
                copies = [
                    f"{name} copies browseros_common.{shared[body]}"
                    for name, body in function_bodies(path).items()
                    if body in shared
                ]
                self.assertEqual(copies, [])


class TestBrowserOSCommon(unittest.TestCase):
    @patch.object(common, "endpoint_listening", side_effect=[False, True])
    @patch.object(common.subprocess, "run")
    def test_starts_browseros_when_mcp_endpoint_is_not_listening(
        self, run: MagicMock, endpoint_listening: MagicMock
    ) -> None:
        common.ensure_browseros_mcp("http://127.0.0.1:9010/mcp")

        run.assert_called_once_with(
            ["open", "-a", "BrowserOS neo"],
            check=True,
            timeout=10,
        )
        self.assertEqual(endpoint_listening.call_count, 2)

    @patch.object(common, "endpoint_listening", return_value=True)
    @patch.object(common.subprocess, "run")
    def test_does_not_restart_listening_browseros(
        self, run: MagicMock, _endpoint_listening: MagicMock
    ) -> None:
        common.ensure_browseros_mcp("http://127.0.0.1:9010/mcp")

        run.assert_not_called()

    def test_displayed_value_reads_nested_text_child(self):
        inline = '- textbox "X" [ref=e1]: "09/12/2026"'
        nested = (
            '  - textbox "From (DD/MM/YYYY)" [ref=e2]:\n'
            "    - text: 09/12/2026\n"
            '  - button "From" [ref=e3]'
        )
        self.assertEqual(common.displayed_value(inline, "e1"), "09/12/2026")
        self.assertEqual(common.displayed_value(nested, "e2"), "09/12/2026")
        self.assertIsNone(common.displayed_value(nested, "e3"))

    def test_response_text_never_requires_browseros_response_shape(self):
        self.assertEqual(
            common.response_text([{"text": "opened page 3"}]), "opened page 3"
        )
        self.assertEqual(common.page_from_response([{"text": "opened page 3"}]), 3)

    def test_v20_fastmcp_session_calls_run_and_decodes_page_id(self):
        client = MagicMock()
        seen = []

        async def call_tool(tool_name, arguments, **kwargs):
            seen.append((tool_name, arguments, kwargs))
            # Neo may append its own tip line after the JSON result.
            return MagicMock(
                content=[
                    MagicMock(
                        text=json.dumps({"page": 3})
                        + "\nTip: page.ariaSnapshot({ delta: true })"
                    )
                ],
                data=None,
            )

        client.call_tool.side_effect = call_tool
        with patch.object(common, "Client", return_value=client):
            session = common.FastMCPBrowserOSSession("http://127.0.0.1:9010/mcp")
            response = asyncio.run(
                session.call(
                    "tabs", {"action": "new", "url": "https://bank.test/login"}
                )
            )

        self.assertEqual(common.page_from_response(response), 3)
        self.assertEqual(seen[0][0], "run")
        self.assertEqual(seen[0][2], {})
        self.assertIn("context.newPage()", seen[0][1]["code"])
        self.assertIn("https://bank.test/login", seen[0][1]["code"])

    def test_v2_run_snapshot_restores_bridge_snapshot_text(self):
        aria = "\n".join(
            [
                '- heading "Activity" [level=1]',
                '- text: "Account:"',
                '- textbox "From" [ref=e4]: 10/08/2026',
                '- combobox "Select Statement Period" [ref=f12e8]:',
                '  - option "Oct 2026" [selected]',
                '  - option "Sep 2026"',
                "- 'button \"Download: CSV\" [ref=f12e9]'",
                '- link "Details" [ref=f9e3]',
            ]
        )
        replies = [
            {"url": "https://bank.test/activity", "snap": aria},
            {"value": None},
            {"value": None},
            {"value": []},
        ]
        client = MagicMock()
        calls = []

        async def call_tool(tool_name, arguments, **kwargs):
            calls.append((tool_name, arguments))
            return MagicMock(content=[MagicMock(text=json.dumps(replies.pop(0)))])

        client.call_tool.side_effect = call_tool
        with patch.object(common, "Client", return_value=client):
            session = common.FastMCPBrowserOSSession("http://127.0.0.1:9010/mcp")
            text = asyncio.run(common.snapshot(session, 6))
            self.assertEqual(common.page_url(text), "https://bank.test/activity")
            self.assertIn('- textbox "From" [ref=e4]: "10/08/2026"', text)
            self.assertIn(
                '- combobox "Select Statement Period" [ref=e900001]: "Oct 2026"',
                text,
            )
            self.assertIn('- option "Oct 2026" [selected] [ref=e800001]', text)
            self.assertIn('- option "Sep 2026" [ref=e800002]', text)
            self.assertIn('- button "Download: CSV" [ref=e900002]', text)
            self.assertIn('- link "Details" [ref=e900003]', text)
            self.assertEqual(
                [role for role, _, _ in common.controls(text)],
                ["textbox", "combobox", "option", "option", "button", "link"],
            )
            asyncio.run(
                session.call("act", {"page": 6, "kind": "click", "ref": "e800002"})
            )
            asyncio.run(
                session.call("act", {"page": 6, "kind": "click", "ref": "e900002"})
            )
            asyncio.run(
                session.call(
                    "evaluate_in_page",
                    {"page": 6, "func": "() => document.querySelectorAll('button')"},
                )
            )
        self.assertIn('getByRef("f12e8").selectOption("Sep 2026")', calls[1][1]["code"])
        self.assertIn('getByRef("f12e9").click()', calls[2][1]["code"])
        self.assertIn(
            "(() => document.querySelectorAll('button'))()", calls[3][1]["code"]
        )

    def test_v2b_run_snapshot_keeps_and_fills_combobox_values(self):
        aria = "\n".join(
            [
                '- combobox "Quick filters" [ref=f12e8]: "Custom"',
                '- combobox "Select Download Format" [ref=f12e9]: "old"',
                '  - option "Spreadsheet (.CSV)" [selected]',
                '  - option "Intuit Quicken"',
            ]
        )
        text = common._render_run_snapshot(aria, "https://bank.test/activity", {}, {})
        self.assertIn('- combobox "Quick filters" [ref=e900001]: "Custom"', text)
        self.assertIn(
            '- combobox "Select Download Format" [ref=e900002]: "Spreadsheet (.CSV)"',
            text,
        )

    def test_v3_evaluate_in_page_wraps_function_and_statement_scripts(self):
        replies = [{"value": ["row"]}, {"value": "ok"}]
        client = MagicMock()
        codes = []

        async def call_tool(tool_name, arguments, **kwargs):
            codes.append(arguments["code"])
            return MagicMock(content=[MagicMock(text=json.dumps(replies.pop(0)))])

        client.call_tool.side_effect = call_tool
        with patch.object(common, "Client", return_value=client):
            session = common.FastMCPBrowserOSSession("http://127.0.0.1:9010/mcp")
            rows = asyncio.run(
                session.call(
                    "evaluate_in_page",
                    {
                        "page": 4,
                        "func": "() => [...document.querySelectorAll('button')]",
                    },
                )
            )
            self.assertEqual(rows, ["row"])
            ok = asyncio.run(
                session.call(
                    "evaluate_in_page",
                    {"page": 4, "code": "return 'ok';", "maxChars": 100},
                )
            )
            self.assertEqual(ok, "ok")
        self.assertIn("p.evaluate(", codes[0])
        self.assertIn("() => [...document.querySelectorAll('button')]", codes[0])
        self.assertIn("(() => {", codes[1])
        self.assertIn("return 'ok';", codes[1])

    def test_v4_non_https_page_has_no_snapshot_origin(self):
        client = MagicMock()

        async def call_tool(tool_name, arguments, **kwargs):
            return MagicMock(
                content=[MagicMock(text=json.dumps({"url": "about:blank", "snap": ""}))]
            )

        client.call_tool.side_effect = call_tool
        with patch.object(common, "Client", return_value=client):
            session = common.FastMCPBrowserOSSession("http://127.0.0.1:9010/mcp")
            text = asyncio.run(common.snapshot(session, 6))
        self.assertEqual(text, "")
        with self.assertRaisesRegex(RuntimeError, common.NO_ACTIVE_PAGE_ERROR):
            common.page_url(text)

    def test_v7_fastmcp_timeout_forwarding_and_error_wrapping(self):
        client = MagicMock()
        seen = []

        async def call_tool(tool_name, arguments, **kwargs):
            seen.append((tool_name, arguments, kwargs))
            return MagicMock(
                content=[MagicMock(text=json.dumps({"path": "/tmp/out.csv"}))]
            )

        client.call_tool.side_effect = call_tool
        with patch.object(common, "Client", return_value=client):
            session = common.FastMCPBrowserOSSession("http://127.0.0.1:9010/mcp")
            asyncio.run(session.call("download", {"page": 1, "ref": "e1"}))
            asyncio.run(
                session.call("download", {"page": 1, "ref": "e1"}, timeout=None)
            )
            asyncio.run(session.call("download", {"page": 1, "ref": "e1"}, timeout=180))

        self.assertEqual(seen[0][2], {})
        self.assertEqual(seen[1][2], {})
        self.assertEqual(seen[2][2], {"timeout": 180})
        for tool_name, arguments, _ in seen:
            self.assertEqual(tool_name, "run")
            self.assertIn("waitForEvent('download'", arguments["code"])
        self.assertNotIn("timeout", seen[0][1])
        self.assertEqual(seen[2][1]["timeout"], 180_000)
        self.assertIn("timeout: 180000", seen[2][1]["code"])
        self.assertIn("timeout: 30000", seen[0][1]["code"])

        async def failing_call(*args, **kwargs):
            raise ValueError("boom")

        client.call_tool.side_effect = failing_call
        with patch.object(common, "Client", return_value=client):
            session = common.FastMCPBrowserOSSession("http://127.0.0.1:9010/mcp")
            with self.assertRaisesRegex(RuntimeError, "BrowserOS MCP act failed: boom"):
                asyncio.run(
                    session.call("act", {"page": 1, "kind": "click", "ref": "e1"})
                )

    def test_terminal_interrupt_restores_echo(self):
        master, slave = pty.openpty()
        previous = termios.tcgetattr(slave)

        def interrupt(*args):
            raise KeyboardInterrupt

        self.enterContext(patch.object(common.select, "select", interrupt))
        try:
            with self.assertRaises(KeyboardInterrupt):
                common.read_verification_code(
                    time.monotonic() + 1, fd=slave, error=RuntimeError
                )
            assert termios.tcgetattr(slave) == previous
        finally:
            os.close(master)
            os.close(slave)


HOME = (
    '[UNTRUSTED_PAGE_CONTENT origin=https://bank.test/home]\n- link "Sign out" [ref=e9]'
)


class TabSession:
    def __init__(self, tabs_reply="Created page 42", close_fails=False):
        self.tabs_reply = tabs_reply
        self.close_fails = close_fails
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def call(self, name, args, **kwargs):
        self.calls.append((name, args))
        if name == "tabs" and args["action"] == "new":
            return self.tabs_reply
        if name == "tabs" and self.close_fails:
            raise RuntimeError("tab already gone")
        return HOME if name == "snapshot" else ""

    def tabs(self):
        return [args for name, args in self.calls if name == "tabs"]

    def clicks(self):
        return [args["ref"] for name, args in self.calls if name == "act"]


class TestTaskTab(unittest.TestCase):
    """V3-V5: one owned tab, origin-gated sign-out, folder gone on failure."""

    def setUp(self):
        self.enterContext(patch.object(common, "SIGN_OUT_SETTLE_SECONDS", 0))
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(common.tempfile, "tempdir", root))
        self.root = Path(root)

    def run_tab(self, session, body, origin_check=lambda _: None):
        async def go():
            async with common.task_tab(
                lambda _: session,
                "https://bank.test/login",
                bank="Bank",
                log=logging.getLogger("bank_browseros_bridge"),
                workdir_prefix="bank-export-",
                origin_check=origin_check,
                sign_out_names=("Sign out",),
                sign_out_roles=("link",),
            ) as (_, page, workdir):
                self.assertEqual(page, 42)
                return await body(workdir)

        return asyncio.run(go())

    def test_success_signs_out_and_closes_only_its_tab(self):
        session = TabSession()

        async def body(workdir):
            (workdir / "export.csv").write_text("synthetic")
            return workdir

        workdir = self.run_tab(session, body)
        self.assertEqual(session.clicks(), ["e9"])
        self.assertEqual(
            session.tabs(),
            [
                {"action": "new", "url": "https://bank.test/login"},
                {"action": "close", "page": 42},
            ],
        )
        self.assertTrue((workdir / "export.csv").exists())

    def test_failure_removes_the_folder_and_still_closes_its_tab(self):
        session = TabSession()

        async def body(workdir):
            (workdir / "export.csv").write_text("synthetic")
            raise RuntimeError("Synthetic failure")

        with self.assertRaisesRegex(RuntimeError, "Synthetic failure"):
            self.run_tab(session, body)
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual(session.clicks(), ["e9"])
        self.assertEqual(session.tabs()[1:], [{"action": "close", "page": 42}])

    def test_off_origin_page_is_not_signed_out(self):
        session = TabSession()

        def origin_check(_):
            raise RuntimeError("Refusing action outside bank.test")

        async def body(workdir):
            return None

        with self.assertLogs("bank_browseros_bridge", "WARNING") as logs:
            self.run_tab(session, body, origin_check)
        self.assertEqual(session.clicks(), [])
        self.assertEqual(
            [r.getMessage() for r in logs.records],
            ["Bank sign-out could not be confirmed"],
        )
        self.assertEqual(session.tabs()[1:], [{"action": "close", "page": 42}])

    def test_close_failure_is_logged(self):
        async def body(workdir):
            return None

        with self.assertLogs("bank_browseros_bridge", "WARNING") as logs:
            self.run_tab(TabSession(close_fails=True), body)
        self.assertEqual(
            [r.getMessage() for r in logs.records],
            ["Bank task tab could not be closed"],
        )

    def test_unparsed_tab_closes_nothing_and_removes_the_folder(self):
        session = TabSession(tabs_reply={"contexts": []})

        async def body(workdir):
            self.fail("body must not run")

        with self.assertRaises(RuntimeError):
            self.run_tab(session, body)
        self.assertEqual([name for name, _ in session.calls], ["tabs"])
        self.assertEqual(list(self.root.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
