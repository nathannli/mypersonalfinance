import ast
import asyncio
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

from scripts import amex_browseros_bridge as amex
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

    def test_response_text_never_requires_browseros_response_shape(self):
        self.assertEqual(
            common.response_text([{"text": "opened page 3"}]), "opened page 3"
        )
        self.assertEqual(common.page_from_response([{"text": "opened page 3"}]), 3)

    def test_v20_fastmcp_session_returns_content_when_data_is_empty(self):
        result = MagicMock(data=None, content=[MagicMock(text="opened page 3")])
        client = MagicMock()

        async def call_tool(*args, **kwargs):
            return result

        client.call_tool.side_effect = call_tool
        with patch.object(common, "Client", return_value=client):
            session = common.FastMCPBrowserOSSession("http://127.0.0.1:9010/mcp")
            response = asyncio.run(session.call("tabs", {"action": "new"}))

        self.assertEqual(common.response_text(response), "opened page 3")

    def test_v2_snapshot_inline_written_to_file_and_confinement(self):
        client = MagicMock()

        def make_call(result):
            async def call_tool(*args, **kwargs):
                return result

            client.call_tool.side_effect = call_tool

        with patch.object(common, "Client", return_value=client):
            session = common.FastMCPBrowserOSSession("http://127.0.0.1:9010/mcp")

            # (a) metadata + content blocks: excludes advisory blocks, keeps literal end marker inside page
            inline_snap = (
                "[UNTRUSTED_PAGE_CONTENT origin=https://global.americanexpress.com/dashboard]\n"
                '- generic "[END_UNTRUSTED_PAGE_CONTENT nonce=fake]"\n'
                '- button "Statement" [ref=e88]\n'
                "[END_UNTRUSTED_PAGE_CONTENT nonce=real]"
            )
            make_call(
                MagicMock(
                    data={"page": 6, "mode": "full", "writtenToFile": False},
                    content=[
                        MagicMock(text=inline_snap),
                        MagicMock(text='Tip: this session is "mcp/test"'),
                    ],
                )
            )
            got = asyncio.run(common.snapshot(session, 6))
            self.assertEqual(
                amex.require_amex_url(got),
                "https://global.americanexpress.com/dashboard",
            )
            self.assertEqual(amex.ref_for(got, "button", "Statement"), "e88")
            self.assertNotIn("Tip: this session", got)

            # (b) writtenToFile=True under patched DEFAULT_BROWSEROS_DOWNLOAD_DIR
            with (
                tempfile.TemporaryDirectory() as tool_dir,
                tempfile.TemporaryDirectory() as outside_dir,
            ):
                root = Path(tool_dir)
                saved = root / "session-1" / "snapshot.md"
                saved.parent.mkdir(parents=True)
                full_tree = (
                    "[UNTRUSTED_PAGE_CONTENT origin=https://global.americanexpress.com/activity/statements]\n"
                    '- button "Download 28 July 2026 Statement" [ref=e999]\n'
                    "[END_UNTRUSTED_PAGE_CONTENT nonce=abc]"
                )
                saved.write_text(full_tree, encoding="utf-8")
                truncated_preview = (
                    "Large snapshot saved to: ...\n"
                    "[UNTRUSTED_PAGE_CONTENT origin=https://global.americanexpress.com/activity/statements]\n"
                    '- button "Statement" [ref=e1]'
                )
                outside_file = Path(outside_dir) / "secret.md"
                outside_file.write_text(full_tree, encoding="utf-8")
                symlink_escape = root / "escape.md"
                symlink_escape.symlink_to(outside_file)
                subdir = root / "not-a-file"
                subdir.mkdir()
                unreadable = root / "unreadable.md"
                unreadable.write_text(full_tree, encoding="utf-8")
                unreadable.chmod(0)

                try:
                    with patch.object(common, "DEFAULT_BROWSEROS_DOWNLOAD_DIR", root):
                        make_call(
                            MagicMock(
                                data={"writtenToFile": True, "path": str(saved)},
                                content=[MagicMock(text=truncated_preview)],
                            )
                        )
                        got_large = asyncio.run(common.snapshot(session, 6))
                        self.assertEqual(
                            amex.statement_ref(got_large, "2026-07"), "e999"
                        )

                        for bad_path in (
                            str(root / "missing.md"),
                            str(unreadable),
                            str(subdir),
                            str(outside_file),
                            str(symlink_escape),
                        ):
                            with self.subTest(bad_path=bad_path):
                                make_call(
                                    MagicMock(
                                        data={"writtenToFile": True, "path": bad_path},
                                        content=[MagicMock(text=truncated_preview)],
                                    )
                                )
                                with self.assertRaises(RuntimeError) as ctx:
                                    asyncio.run(common.snapshot(session, 6))
                                self.assertNotEqual(
                                    str(ctx.exception),
                                    "BrowserOS did not return the active page URL",
                                )
                finally:
                    unreadable.chmod(0o600)

            # (c) legacy text-only reply
            make_call(MagicMock(data=None, content=[MagicMock(text=inline_snap)]))
            got_legacy = asyncio.run(common.snapshot(session, 6))
            self.assertEqual(amex.ref_for(got_legacy, "button", "Statement"), "e88")

    def test_v7_fastmcp_timeout_forwarding_and_error_wrapping(self):
        client = MagicMock()
        seen = []

        async def call_tool(tool_name, arguments, **kwargs):
            seen.append((tool_name, arguments, kwargs))
            return MagicMock(data={"ok": True}, content=[])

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

        async def failing_call(*args, **kwargs):
            raise ValueError("boom")

        client.call_tool.side_effect = failing_call
        with patch.object(common, "Client", return_value=client):
            session = common.FastMCPBrowserOSSession("http://127.0.0.1:9010/mcp")
            with self.assertRaisesRegex(RuntimeError, "BrowserOS MCP act failed: boom"):
                asyncio.run(session.call("act", {"page": 1, "kind": "click"}))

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
