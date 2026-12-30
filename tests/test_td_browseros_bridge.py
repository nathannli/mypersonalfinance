import asyncio
import os
import tempfile
import unittest
from contextlib import ExitStack
from datetime import date
from pathlib import Path
from unittest.mock import patch

from scripts import td_browseros_bridge as bridge


def page(url: str, body: str) -> str:
    return f"[UNTRUSTED_PAGE_CONTENT nonce=1 origin={url}] data\n{body}\n[END]"


class ScriptedTDBrowserOS:
    def __init__(self, pages, *, tabs_reply=None, download_reply=None, rows=None):
        self.pages = list(pages)
        self.rows = rows
        self.tabs_reply = (
            tabs_reply
            if tabs_reply is not None
            else {"page": 12, "contexts": [{"page": 88}]}
        )
        self.download_reply = download_reply
        self.calls = []
        self.timeouts = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def call(self, tool_name, arguments, *, timeout=None):
        self.calls.append((tool_name, arguments))
        self.timeouts.append(timeout)
        if tool_name == "tabs":
            return self.tabs_reply
        if tool_name == "snapshot":
            return self.pages.pop(0) if len(self.pages) > 1 else self.pages[0]
        if tool_name == "download":
            return self.download_reply
        if tool_name == "evaluate_in_page":
            return self.rows
        return {"changed": False, "kind": arguments.get("kind")}


class TestTDBrowserOSBridge(unittest.TestCase):
    def test_v8_td_structured_tabs_opaque_act_and_download_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            downloaded = Path(directory) / "accountactivity.csv"
            downloaded.write_text("2026-10-05,Shop,10.00,,100.00\n")
            accounts = page(
                "https://easyweb.td.com/accounts",
                '- link "Logout" [ref=e1]\n- link "Joint C$ Cheq A/c" [ref=e2]',
            )
            cheq = page(
                "https://easyweb.td.com/accounts/cheq",
                '- combobox "Quick filters" [ref=e3]: "Last 30 days"\n'
                '- button "Filter" [ref=e4]\n'
                '- button "Download" [ref=e5]',
            )
            filter_panel = page(
                "https://easyweb.td.com/accounts/cheq",
                '- textbox "From" [ref=e6]\n'
                '- textbox "To" [ref=e7]\n'
                '- button "Apply filters" [ref=e8]',
            )
            filtered = page(
                "https://easyweb.td.com/accounts/cheq",
                '- combobox "Quick filters" [ref=e3]: "Custom"\n'
                '- cell "Oct 5, 2026"\n'
                '- button "Download" [ref=e5]',
            )
            dialog = page(
                "https://easyweb.td.com/accounts/cheq",
                '- dialog "Download Your Transaction Activity"\n'
                '- combobox "Select Download Format" [ref=e9]: "Spreadsheet (.CSV)"\n'
                '- button "Download" [ref=e10]',
            )
            browser = ScriptedTDBrowserOS(
                [accounts, accounts, cheq, filter_panel, filtered, dialog, accounts],
                download_reply={"path": str(downloaded), "page": 12},
            )
            with patch.dict(
                os.environ,
                {
                    "BROWSEROS_MCP_URL": "http://127.0.0.1:9010/mcp",
                    "BROWSEROS_DOWNLOAD_DIR": directory,
                },
            ):
                files = asyncio.run(
                    bridge.run_download(
                        "debit",
                        date(2026, 10, 1),
                        date(2026, 10, 31),
                        "user",
                        "pass",
                        session_factory=lambda _: browser,
                    )
                )
            try:
                self.assertEqual(len(files), 1)
                self.assertTrue(files[0].exists())
            finally:
                for f in files:
                    f.unlink(missing_ok=True)
                    f.parent.rmdir()

            download_timeouts = [
                timeout
                for (name, _), timeout in zip(browser.calls, browser.timeouts)
                if name == "download"
            ]
            self.assertEqual(download_timeouts, [180])
            self.assertIn(("tabs", {"action": "close", "page": 12}), browser.calls)
            # A stray offers mask is cleared before the date fill it would block.
            steps = [
                "clear"
                if name == "evaluate_in_page"
                and args["func"] == bridge.CLEAR_STRAY_OFFERS_MASK
                else args.get("kind")
                for name, args in browser.calls
                if name in ("evaluate_in_page", "act")
            ]
            self.assertEqual(steps[steps.index("fill") - 1], "clear")

    def test_td_offers_dialog_is_dismissed_before_opening_the_account(self):
        offers = page(
            "https://easyweb.td.com/accounts",
            '- heading "My Accounts" [ref=e1]\n'
            '- link "No thanks" [ref=e2]\n'
            '- link "Joint C$ Cheq A/c" [ref=e3]',
        )
        accounts = page(
            "https://easyweb.td.com/accounts",
            '- heading "My Accounts" [ref=e1]\n- link "Joint C$ Cheq A/c" [ref=e3]',
        )
        cheq = page(
            "https://easyweb.td.com/accounts/cheq",
            '- combobox "Quick filters" [ref=e4]: "Last 30 days"\n'
            '- button "Filter" [ref=e5]',
        )
        browser = ScriptedTDBrowserOS([offers, accounts, cheq])
        activity = asyncio.run(bridge.open_account(browser, 12, offers, "debit"))
        self.assertTrue(bridge.is_authenticated_page(offers))
        self.assertIn('combobox "Quick filters"', activity)
        clicks = [
            args["ref"]
            for name, args in browser.calls
            if name == "act" and args.get("kind") == "click"
        ]
        self.assertEqual(clicks, ["e2", "e3"])

    LOGIN = "https://authentication.td.com/uap-ui/"
    FORM = '- textbox "Username or Access Card" [ref=e1]\n- textbox "Password" [ref=e2]'

    def chooser(self, *suffixes):
        # The chooser may leave the sign-on form in the snapshot behind it.
        # TD keeps the masked number out of the tree; rows() gives the page text.
        rows = "".join(
            f'\n- generic "Row{suffix}" [ref=g{suffix}]'
            f'\n- button "Call me" [ref=c{suffix}]'
            f'\n- button "Text me" [ref=e{suffix}]'
            for suffix in suffixes
        )
        return page(self.LOGIN, self.FORM + rows)

    @staticmethod
    def rows(*suffixes):
        return [f"+1 (•••) ••• - {s}Row{s} Call me Text me" for s in suffixes]

    def test_td_verification_texts_only_the_approved_number(self):
        code_page = page(self.LOGIN, '- textbox "Security code" [ref=e7]')
        signed_in = page("https://easyweb.td.com/accounts", '- link "Logout" [ref=e9]')
        chooser = self.chooser("1111", "3333", "2222")
        browser = ScriptedTDBrowserOS(
            [page(self.LOGIN, self.FORM), chooser, code_page, code_page, signed_in],
            rows=self.rows("1111", "3333", "2222"),
        )
        notices = []
        with (
            patch.dict(os.environ, {"TD_VERIFICATION_PHONE_SUFFIX": "3333"}),
            patch.object(bridge, "wait_for_sms_code", return_value="123456"),
        ):
            asyncio.run(
                bridge.authenticate(
                    browser, 12, "user", "pass", poll_seconds=0, notify=notices.append
                )
            )
        acts = [args for name, args in browser.calls if name == "act"]
        self.assertEqual([a["ref"] for a in acts if a["kind"] == "click"], ["e3333"])
        self.assertIn(
            [{"ref": "e7", "value": "123456"}], [a.get("fields") for a in acts]
        )
        self.assertEqual(notices, [])

    def test_td_verification_without_a_usable_number_clicks_nothing(self):
        # Number not offered, then variable unset.
        for suffix in ("3333", ""):
            browser = ScriptedTDBrowserOS(
                [page(self.LOGIN, self.FORM), self.chooser("1111", "2222")],
                rows=self.rows("1111", "2222"),
            )
            with (
                patch.dict(os.environ, {"TD_VERIFICATION_PHONE_SUFFIX": suffix}),
                patch.object(bridge, "load_bao_secrets"),
                self.assertRaises(bridge.InteractiveChallengeError),
            ):
                asyncio.run(
                    bridge.authenticate(browser, 12, "user", "pass", poll_seconds=0)
                )
            kinds = [args.get("kind") for name, args in browser.calls if name == "act"]
            self.assertNotIn("click", kinds)

    def test_v1_td_malformed_tabs_fails_without_cleanup(self):
        browser = ScriptedTDBrowserOS(
            [], tabs_reply={"contexts": [{"page": 9, "text": "opened page 9"}]}
        )
        with self.assertRaises(RuntimeError):
            asyncio.run(
                bridge.run_download(
                    "debit",
                    date(2026, 10, 1),
                    date(2026, 10, 31),
                    "user",
                    "pass",
                    session_factory=lambda _: browser,
                )
            )
        self.assertEqual([name for name, _ in browser.calls], ["tabs"])

    def test_text_me_button_picks_row_by_page_text(self):
        chooser = (
            '- generic "Work" [ref=e1]\n'
            '  - button "Call me" [ref=e2]\n'
            '  - button "Text me" [ref=e3]\n'
            '- generic "Home" [ref=e4]\n'
            '  - button "Call me" [ref=e5]\n'
            '  - button "Text me" [ref=e6]'
        )
        rows = [
            "+1 (•••) ••• - 1111Work Call me Text me",
            "+1 (•••) ••• - 2222Home Call me Text me",
        ]
        self.assertEqual(bridge.text_me_button(chooser, rows, "2222"), "e6")
        self.assertIsNone(bridge.text_me_button(chooser, rows, "3333"))
        self.assertIsNone(bridge.text_me_button(chooser, rows[:1], "1111"))

    # The periods TD offered on 2026-12-05; the last one had just opened.
    VISA_LABELS = [
        "Aug 05, 2026 - Sep 04, 2026",
        "Sep 05, 2026 - Oct 06, 2026",
        "Oct 07, 2026 - Nov 04, 2026",
        "Nov 05, 2026 - Dec 04, 2026",
        "Dec 05, 2026 to today",
    ]

    def visa_export(self, workdir, fail):
        """Run export_visa with every browser interaction scripted by `fail`."""

        async def click(session, page, ref):
            return None

        async def resolved(session, page, predicate, description, **kwargs):
            return ""

        async def snapshot(session, page):
            return ""

        async def opener(*args, **kwargs):
            return ""

        def options(current):
            return [
                (label, f"e{index}") for index, label in enumerate(self.VISA_LABELS)
            ]

        async def choose(session, page, current):
            return current

        async def export(session, page, current, workdir, label):
            return fail(label, workdir)

        with ExitStack() as stack:
            for name, replacement in (
                ("click", click),
                ("wait_for", resolved),
                ("snapshot", snapshot),
                ("open_account", opener),
                ("open_download_dialog", opener),
                ("open_period_list", opener),
                ("period_options", options),
                ("choose_csv", choose),
                ("export_current", export),
            ):
                stack.enter_context(patch.object(bridge, name, replacement))
            return asyncio.run(
                bridge.export_visa(
                    None, 12, "", date(2026, 9, 1), date(2026, 12, 5), workdir
                )
            )

    def test_visa_skips_the_period_td_has_no_data_for(self):
        def fail(label, workdir):
            if label == "visa-5":
                raise RuntimeError(
                    "BrowserOS MCP download failed: download failed: "
                    "Download was canceled"
                )
            path = workdir / f"{label}.csv"
            path.write_text("2026-09-10,Shop,10.00\n")
            return path

        with (
            tempfile.TemporaryDirectory() as directory,
            self.assertLogs(bridge.logger, level="WARNING") as logs,
        ):
            files = self.visa_export(Path(directory), fail)
            self.assertEqual(
                [path.name for path in files],
                [f"visa-{index}.csv" for index in range(1, 5)],
            )
        self.assertIn("Dec 05, 2026 to today", "\n".join(logs.output))

    def test_visa_fails_when_no_period_has_data(self):
        def fail(label, workdir):
            raise RuntimeError(
                "BrowserOS MCP download failed: download failed: Download was canceled"
            )

        with (
            tempfile.TemporaryDirectory() as directory,
            self.assertRaises(bridge.TdError),
            self.assertLogs(bridge.logger, level="WARNING"),
        ):
            self.visa_export(Path(directory), fail)

    def test_visa_page_change_still_aborts_the_export(self):
        def fail(label, workdir):
            raise bridge.TdError(
                "TD page changed: the dialog download button is unavailable"
            )

        with (
            tempfile.TemporaryDirectory() as directory,
            self.assertRaises(bridge.TdError),
        ):
            self.visa_export(Path(directory), fail)


if __name__ == "__main__":
    unittest.main()
