import asyncio
import json
import os
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

from scripts import wealthsimple_browseros_bridge as bridge

TARGET = "https://my.wealthsimple.com/app/activity?account_ids=ca-cash-msb-abc"
LOGIN_URL = "https://my.wealthsimple.com/app/login?redirect=activity"


def page(url, body):
    return f"[UNTRUSTED_PAGE_CONTENT nonce=1 origin={url}] data\n{body}\n[END]"


LOGIN = page(
    LOGIN_URL,
    '- textbox "Email" [required] [ref=e6]\n'
    '- textbox "Password" [required] [ref=e8]\n'
    '- button "Log in" [ref=e11]\n'
    '- button "Log in with a passkey" [ref=e12]',
)
VERIFYING = page(LOGIN_URL, '- heading "Verifying that it’s you…" [level=1]')
PASSKEY = page(
    LOGIN_URL,
    '- heading "Use your passkey to verify that it’s you" [level=1]\n'
    '- button "Try another way" [ref=e18]\n'
    '- button "Verify with passkey" [ref=e19]',
)
AUTHENTICATOR = page(
    LOGIN_URL,
    '- heading "Check your authenticator" [level=1]\n'
    '- textbox "Enter your code" [ref=e20]\n'
    '- button "Submit" [disabled] [ref=e21]\n'
    '- checkbox "Don’t ask me for a code for the next 30 days" [ref=e23]',
)
ACTIVITY = page(TARGET, '- heading "Activity" [level=1]')
HOME = page("https://my.wealthsimple.com/app/home", '- heading "Home" [level=1]')


class ScriptedBrowserOS:
    """Answers snapshots from a script, repeating the last page."""

    def __init__(self, pages, rows=None):
        self.pages = list(pages)
        self.rows = list(rows or [])
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def call(self, tool_name, arguments):
        self.calls.append((tool_name, arguments))
        if tool_name == "snapshot":
            return self.pages.pop(0) if len(self.pages) > 1 else self.pages[0]
        if tool_name == "evaluate_in_page":
            state = self.rows.pop(0) if len(self.rows) > 1 else self.rows[0]
            return page(TARGET, json.dumps(state))
        if tool_name == "tabs":
            return "opened page 7"
        return "ok"

    def fills(self):
        return [
            field
            for name, args in self.calls
            if name == "act" and args["kind"] == "fill"
            for field in args["fields"]
        ]

    def clicks(self):
        return [
            args["ref"]
            for name, args in self.calls
            if name == "act" and args["kind"] == "click"
        ]


def authenticate(fake, **kwargs):
    return asyncio.run(
        bridge.authenticate(
            fake,
            7,
            TARGET,
            "me@example.com",
            "pw",
            "GEZDGNBVGY3TQOJQ",
            poll_seconds=0,
            **kwargs,
        )
    )


@patch.object(bridge.asyncio, "sleep", AsyncMock())
class TestAuthenticate(unittest.TestCase):
    @patch.object(bridge.time, "time", return_value=1_000_000_005.0)
    def test_logs_in_through_try_another_way_and_totp(self, _time):
        fake = ScriptedBrowserOS(
            [
                LOGIN,
                VERIFYING,
                VERIFYING,
                PASSKEY,
                AUTHENTICATOR,
                AUTHENTICATOR,
                ACTIVITY,
            ]
        )

        authenticate(fake)

        fills = fake.fills()
        self.assertEqual(fills[0], {"ref": "e6", "value": "me@example.com"})
        self.assertEqual(fills[1], {"ref": "e8", "value": "pw"})
        self.assertEqual(
            fills[2],
            {
                "ref": "e20",
                "value": bridge.totp_code("GEZDGNBVGY3TQOJQ", 1_000_000_005.0),
            },
        )
        self.assertEqual(fake.clicks(), ["e11", "e18"])
        self.assertNotIn("e23", fake.clicks())

    def test_already_logged_in_sends_no_credentials(self):
        fake = ScriptedBrowserOS([ACTIVITY])

        authenticate(fake)

        self.assertEqual(fake.fills(), [])

    def test_logged_in_on_home_navigates_to_account_activity(self):
        fake = ScriptedBrowserOS([HOME, ACTIVITY])

        authenticate(fake)

        self.assertIn(("navigate", {"page": 7, "url": TARGET}), fake.calls)
        self.assertEqual(fake.fills(), [])

    def test_login_redirect_to_home_navigates_to_account_activity(self):
        fake = ScriptedBrowserOS([LOGIN, AUTHENTICATOR, AUTHENTICATOR, HOME, ACTIVITY])

        authenticate(fake)

        navigations = [args for name, args in fake.calls if name == "navigate"]
        self.assertEqual(navigations, [{"page": 7, "url": TARGET}])

    def test_activity_page_that_never_opens_exits(self):
        fake = ScriptedBrowserOS([HOME])

        with self.assertRaisesRegex(RuntimeError, "did not open the account activity"):
            authenticate(fake)

        navigations = [args for name, args in fake.calls if name == "navigate"]
        self.assertEqual(len(navigations), 2)

    def test_refuses_to_fill_outside_wealthsimple(self):
        for host in (
            "example.com",
            "evilwealthsimple.com",
            "wealthsimple.com.attacker.test",
        ):
            fake = ScriptedBrowserOS([LOGIN.replace("my.wealthsimple.com", host)])
            with self.assertRaisesRegex(RuntimeError, "outside wealthsimple.com"):
                authenticate(fake)
            self.assertEqual(fake.fills(), [])

    def test_other_challenge_exits(self):
        sms = page(
            LOGIN_URL, '- heading "We sent a text message to your phone" [level=1]'
        )
        fake = ScriptedBrowserOS([LOGIN, sms])

        with self.assertRaisesRegex(RuntimeError, "interactive security challenge"):
            authenticate(fake)

    def test_unchanging_unknown_screen_times_out_as_challenge(self):
        fake = ScriptedBrowserOS([LOGIN, VERIFYING])

        with self.assertRaisesRegex(RuntimeError, "interactive security challenge"):
            authenticate(fake, timeout=0.05)

    def test_rejected_totp_retries_next_step_once_then_exits(self):
        clock = iter(float(1_000_000_005 + 30 * n) for n in range(100))
        fake = ScriptedBrowserOS([LOGIN, AUTHENTICATOR])

        with patch.object(bridge.time, "time", side_effect=lambda: next(clock)):
            with self.assertRaisesRegex(RuntimeError, "TOTP code twice"):
                authenticate(fake)

        code_fills = [f for f in fake.fills() if f["ref"] == "e20"]
        self.assertEqual(len(code_fills), 2)

    def test_secrets_only_travel_in_fill_values(self):
        fake = ScriptedBrowserOS([LOGIN, AUTHENTICATOR, ACTIVITY])

        authenticate(fake)

        code = bridge.totp_code("GEZDGNBVGY3TQOJQ")
        for name, args in fake.calls:
            if name == "act" and args["kind"] == "fill":
                continue
            text = json.dumps(args)
            for secret in ("pw", "GEZDGNBVGY3TQOJQ", code):
                self.assertNotIn(f'"{secret}"', text)


class TestTotp(unittest.TestCase):
    # RFC 6238 appendix B, SHA-1 seed "12345678901234567890", last 6 digits.
    SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"

    def test_rfc6238_vectors(self):
        for at, expected in (
            (59, "287082"),
            (1111111109, "081804"),
            (1234567890, "005924"),
        ):
            self.assertEqual(bridge.totp_code(self.SECRET, at), expected)

    def test_ignores_spaces_and_case(self):
        self.assertEqual(
            bridge.totp_code("gezd gnbv gy3t qojq gezd gnbv gy3t qojq", 59), "287082"
        )


def rows(*items, load_more=True):
    return {
        "rows": [{"heading": d, "date": d, "spans": list(spans)} for d, spans in items],
        "loadMore": load_more,
    }


@patch.object(bridge.asyncio, "sleep", AsyncMock())
class TestLoadUntil(unittest.TestCase):
    MORE = page(TARGET, '- button "Load more" [ref=e84]')
    ROW = ("Shop", "Purchase", "Wealthsimple credit card", "− $1.00 CAD")

    def test_clicks_load_more_until_older_than_since(self):
        first = rows(("September 28, 2026", self.ROW))
        second = rows(("September 28, 2026", self.ROW), ("August 1, 2026", self.ROW))
        fake = ScriptedBrowserOS([self.MORE], [first, second])

        loaded = asyncio.run(
            bridge.load_until(fake, 7, date(2026, 9, 1), poll_seconds=0)
        )

        self.assertEqual(len(loaded), 2)
        self.assertEqual(fake.clicks(), ["e84"])

    def test_stops_when_load_more_is_gone(self):
        fake = ScriptedBrowserOS(
            [self.MORE], [rows(("September 28, 2026", self.ROW), load_more=False)]
        )

        asyncio.run(bridge.load_until(fake, 7, date(2020, 1, 1), poll_seconds=0))

        self.assertEqual(fake.clicks(), [])

    def test_click_cap_exits(self):
        growing = [rows(*[("September 28, 2026", self.ROW)] * n) for n in range(1, 10)]
        fake = ScriptedBrowserOS([self.MORE], growing)

        with self.assertRaisesRegex(RuntimeError, "3 Load more clicks"):
            asyncio.run(
                bridge.load_until(
                    fake, 7, date(2020, 1, 1), max_clicks=3, poll_seconds=0
                )
            )

    def test_waits_for_list_to_render_before_reading(self):
        empty = rows(load_more=False)
        loaded = rows(("September 28, 2026", self.ROW), load_more=False)
        fake = ScriptedBrowserOS([self.MORE], [empty, empty, loaded])

        result = asyncio.run(
            bridge.load_until(fake, 7, date(2026, 9, 1), poll_seconds=0)
        )

        self.assertEqual(len(result), 1)

    def test_list_that_never_renders_exits(self):
        fake = ScriptedBrowserOS([self.MORE], [rows(load_more=False)])

        with self.assertRaisesRegex(RuntimeError, "activity to load"):
            asyncio.run(
                bridge.load_until(
                    fake, 7, date(2026, 9, 1), timeout=0.05, poll_seconds=0
                )
            )


class TestTransactions(unittest.TestCase):
    def test_maps_spans_and_drops_rows_before_since(self):
        state = rows(
            (
                "September 28, 2026",
                ("AMEX", "Pre-authorized debit", "Chequing • Hot", "− $5.00 CAD"),
            ),
            ("September 28, 2026", ("Transfer out", "Chequing • Hot", "− $2.00 CAD")),
            ("August 31, 2026", ("Old", "Purchase", "Card", "− $1.00 CAD")),
        )
        state["rows"].append(
            {
                "heading": "Pending",
                "date": None,
                "spans": ["Pend", "Purchase", "Card", "− $9.00 CAD"],
            }
        )

        result = bridge.transactions(state["rows"], date(2026, 9, 1))

        self.assertEqual(
            result,
            [
                {
                    "description": "AMEX",
                    "type": "Pre-authorized debit",
                    "amount": "− $5.00 CAD",
                    "date": "2026-09-28",
                },
                {
                    "description": "Transfer out",
                    "type": "Chequing • Hot",
                    "amount": "− $2.00 CAD",
                    "date": "2026-09-28",
                },
            ],
        )

    def test_non_cad_row_exits(self):
        state = rows(("September 28, 2026", ("Shop", "Purchase", "Card", "$5.00 USD")))
        with self.assertRaisesRegex(RuntimeError, "non-CAD"):
            bridge.transactions(state["rows"], date(2026, 9, 1))


class TestWriteCsv(unittest.TestCase):
    ROW = {
        "description": "Shop",
        "type": "Purchase",
        "amount": "− $1.00 CAD",
        "date": "2026-09-28",
    }

    def test_writes_header_and_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            saved = bridge.write_csv([self.ROW], Path(directory) / "ws.csv")
            self.assertEqual(
                saved.read_text(encoding="utf-8").splitlines(),
                [
                    "description,type,amount,date",
                    "Shop,Purchase,− $1.00 CAD,2026-09-28",
                ],
            )
            self.assertEqual(sorted(os.listdir(directory)), ["ws.csv"])

    def test_refuses_overwrite_and_leaves_no_partial_file(self):
        with tempfile.TemporaryDirectory() as directory:
            existing = Path(directory) / "ws.csv"
            existing.write_bytes(b"keep")
            with self.assertRaises(FileExistsError):
                bridge.write_csv([self.ROW], existing)
            self.assertEqual(existing.read_bytes(), b"keep")
            self.assertEqual(os.listdir(directory), ["ws.csv"])


class TestRunScrape(unittest.TestCase):
    @patch.object(bridge.asyncio, "sleep", AsyncMock())
    def test_closes_tab_when_login_fails(self):
        fake = ScriptedBrowserOS([page("https://example.com/login", "")])

        with self.assertRaises(RuntimeError):
            asyncio.run(
                bridge.run_scrape(
                    "app/activity?account_ids=x",
                    date(2026, 9, 1),
                    "e",
                    "p",
                    "S",
                    session_factory=lambda endpoint: fake,
                )
            )

        self.assertIn(("tabs", {"action": "close", "page": 7}), fake.calls)


class TestDisplayedTotal(unittest.TestCase):
    def tile(self, name):
        return page("https://my.wealthsimple.com/app/x", f'- button "{name}" [ref=e1]')

    def test_reads_amount_and_window(self):
        for window, start, end in (
            ("Jan. 1, 2026 – Dec. 31, 2026", date(2026, 1, 1), date(2026, 12, 31)),
            ("Mar. 3, 2026 – Mar. 1, 2027", date(2026, 3, 3), date(2027, 3, 1)),
        ):
            with self.subTest(window=window):
                current = self.tile(f"TFSA contributions $1,234.56 CAD {window}")

                self.assertEqual(
                    bridge.displayed_total(current, "TFSA"),
                    (Decimal("1234.56"), start, end),
                )

    def test_missing_button_names_the_plan(self):
        with self.assertRaisesRegex(RuntimeError, "TFSA contributions"):
            bridge.displayed_total(self.tile("RRSP contributions"), "TFSA")


class FakeWealthsimple(ScriptedBrowserOS):
    """A logged-in site whose page follows navigation and clicks."""

    BOXES = (
        ("e30", "TFSA"),
        ("e31", "FHSA"),
        ("e40", "Old TFSA · TFSA Closed Archived"),
        ("e41", "Hot · Chequing"),
    )

    def __init__(self, export, *, tiles=("TFSA", "RRSP")):
        super().__init__([ACTIVITY])
        self.export = export
        self.tiles = tiles
        self.url = ""
        self.clicked = set()

    def checked(self):
        return [
            args["ref"]
            for name, args in self.calls
            if name == "act" and args["kind"] == "check"
        ]

    def body(self):
        if self.url.endswith("/app/home"):
            link = "https://my.wealthsimple.com/app/account-details"
            body = f'- link "TFSA $1.00" [ref=e2] [url="{link}/tfsa-abc"]\n'
            if "e3" in self.clicked:
                return body + f'- link "RRSP $1.00" [ref=e4] [url="{link}/rrsp-abc"]'
            return body + '- button "RRSP 2 accounts" [collapsed] [ref=e3]'
        if "/account-details/" in self.url:
            plan = self.url.split("/")[-1][:4].upper()
            body = '- button "View account details" [ref=e5]'
            if "e5" in self.clicked and plan in self.tiles:
                body += (
                    f'\n- button "{plan} contributions $150.00 CAD '
                    'Jan. 1, 2026 – Dec. 31, 2026" [ref=e6]'
                )
            return body
        if "e13" in self.clicked:
            boxes = self.BOXES if "e14" in self.clicked else self.BOXES[:2]
            state = "" if self.checked() else " [disabled]"
            return "\n".join(
                [f'- checkbox "{name}" [ref={ref}]' for ref, name in boxes]
                + ['- button "Closed / Archived (2)" [ref=e14]']
                + [f'- button "Download CSV"{state} [ref=e15]']
            )
        if "e10" not in self.clicked:
            return '- button "Download activities" [ref=e10]'
        body = '- combobox "Select period" [ref=e11]: "Select period Last 3 months"\n'
        if "e11" in self.clicked and "e12" not in self.clicked:
            body += '  - option "Last 12 months" [ref=e12]\n'
        return body + '- button "Next" [ref=e13]'

    async def call(self, tool_name, arguments, *, timeout=None):
        self.calls.append((tool_name, arguments))
        if tool_name == "tabs":
            self.url = arguments.get("url", self.url)
            return "opened page 7"
        if tool_name == "navigate":
            self.url = arguments["url"]
            self.clicked = {"e3"} & self.clicked
        if tool_name == "act" and arguments["kind"] == "click":
            self.clicked.add(arguments["ref"])
        if tool_name == "snapshot":
            return page(self.url, self.body())
        if tool_name == "download":
            return {"path": str(self.export)}
        return "ok"


@patch.object(bridge.asyncio, "sleep", AsyncMock())
class TestRunContributionsExport(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.export = Path(directory.name) / "activities-export.csv"
        self.export.write_text("raw", encoding="utf-8")
        for patcher in (
            patch.dict(os.environ, {"BROWSEROS_DOWNLOAD_DIR": directory.name}),
            patch.object(bridge, "ACTION_TIMEOUT_SECONDS", 0.05),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_export(self, fake):
        saved, totals = asyncio.run(
            bridge.run_contributions_export(
                "me@example.com", "pw", "GEZDGNBV", session_factory=lambda _: fake
            )
        )
        self.addCleanup(saved.parent.rmdir)
        self.addCleanup(saved.unlink)
        return saved, totals

    def test_returns_export_and_both_totals(self):
        fake = FakeWealthsimple(self.export)

        saved, totals = self.run_export(fake)

        self.assertEqual(saved.read_text(encoding="utf-8"), "raw")
        self.assertFalse(self.export.exists())
        self.assertEqual(set(totals), {"TFSA", "RRSP"})
        self.assertIn("e12", fake.clicks())

    def test_checks_open_and_closed_registered_accounts_only(self):
        fake = FakeWealthsimple(self.export)

        self.run_export(fake)

        self.assertEqual(fake.checked(), ["e30", "e40"])

    def test_expands_collapsed_plan(self):
        fake = FakeWealthsimple(self.export)

        self.run_export(fake)

        visited = [args["url"] for name, args in fake.calls if name == "navigate"]
        self.assertIn("e3", fake.clicks())
        self.assertTrue(any(url.endswith("/rrsp-abc") for url in visited))

    def test_expired_session_logs_in_after_the_late_redirect(self):
        class ExpiredSession(FakeWealthsimple):
            early = [page("https://my.wealthsimple.com/app/activity", ""), LOGIN]

            async def call(self, tool_name, arguments, *, timeout=None):
                reply = await super().call(tool_name, arguments, timeout=timeout)
                if tool_name == "snapshot" and "e11" not in self.clicked:
                    if self.url.endswith("/app/activity") and self.early:
                        return self.early.pop(0) if len(self.early) > 1 else LOGIN
                if arguments.get("ref") == "e11":
                    self.early = []
                return reply

        fake = ExpiredSession(self.export)

        self.run_export(fake)

        self.assertEqual(fake.fills()[0], {"ref": "e6", "value": "me@example.com"})

    def test_account_page_without_url_yet_is_retried(self):
        class SlowAccountPage(FakeWealthsimple):
            blank = 1

            async def call(self, tool_name, arguments, *, timeout=None):
                reply = await super().call(tool_name, arguments, timeout=timeout)
                if tool_name == "snapshot" and "/account-details/" in self.url:
                    if self.blank:
                        self.blank = 0
                        return "loading"
                return reply

        _, totals = self.run_export(SlowAccountPage(self.export))

        self.assertEqual(set(totals), {"TFSA", "RRSP"})

    def test_missing_tile_closes_tab(self):
        fake = FakeWealthsimple(self.export, tiles=("TFSA",))

        with self.assertRaisesRegex(RuntimeError, "RRSP contributions"):
            self.run_export(fake)

        self.assertIn(("tabs", {"action": "close", "page": 7}), fake.calls)
        self.assertNotIn("download", [name for name, _ in fake.calls])


class TestReadRowsCompatibility(unittest.TestCase):
    def test_v3_read_rows_inline_spilled_and_legacy_wrapped(self):
        from unittest.mock import MagicMock
        from scripts import browseros_common as shared

        payload = {
            "rows": [
                {
                    "heading": "September 28, 2026",
                    "date": "September 28, 2026",
                    "spans": ["Shop", "Purchase", "Card", "− $1.00 CAD"],
                }
            ],
            "loadMore": False,
        }
        payload_json = json.dumps(payload)
        client = MagicMock()

        def set_result(result):
            async def call_tool(*args, **kwargs):
                return result

            client.call_tool.side_effect = call_tool

        with patch.object(shared, "Client", return_value=client):
            session = shared.FastMCPBrowserOSSession("http://127.0.0.1:9010/mcp")

            # Inline structured value
            set_result(
                MagicMock(
                    data={"changed": False, "page": 7, "value": payload_json},
                    content=[MagicMock(text=page(TARGET, payload_json))],
                )
            )
            self.assertEqual(asyncio.run(bridge.read_rows(session, 7)), payload)

            # Spilled result.json under DEFAULT_BROWSEROS_DOWNLOAD_DIR
            with tempfile.TemporaryDirectory() as tool_dir:
                root = Path(tool_dir)
                saved = root / "s1" / "result.json"
                saved.parent.mkdir(parents=True)
                saved.write_text(
                    json.dumps(
                        {
                            "isError": False,
                            "structuredContent": {"value": payload_json},
                        }
                    ),
                    encoding="utf-8",
                )
                with patch.object(shared, "DEFAULT_BROWSEROS_DOWNLOAD_DIR", root):
                    set_result(
                        MagicMock(
                            data={"writtenToFile": True, "path": str(saved)},
                            content=[],
                        )
                    )
                    self.assertEqual(asyncio.run(bridge.read_rows(session, 7)), payload)

                    # Truncated JSON in saved file raises
                    saved.write_text(
                        json.dumps(
                            {
                                "isError": False,
                                "structuredContent": {"value": '{"rows": ['},
                            }
                        ),
                        encoding="utf-8",
                    )
                    with self.assertRaises(RuntimeError):
                        asyncio.run(bridge.read_rows(session, 7))

                    # isError=True raises
                    saved.write_text(
                        json.dumps(
                            {
                                "isError": True,
                                "structuredContent": {"value": payload_json},
                            }
                        ),
                        encoding="utf-8",
                    )
                    with self.assertRaises(RuntimeError):
                        asyncio.run(bridge.read_rows(session, 7))

            # None value raises
            set_result(MagicMock(data={"changed": False}, content=[]))
            with self.assertRaises(RuntimeError):
                asyncio.run(bridge.read_rows(session, 7))

            # Missing rows/loadMore raises
            set_result(MagicMock(data={"value": '{"rows": []}'}, content=[]))
            with self.assertRaises(RuntimeError):
                asyncio.run(bridge.read_rows(session, 7))

        # Legacy wrapped string with missing [END raises
        bad_wrapped = f"[UNTRUSTED_PAGE_CONTENT nonce=1 origin={TARGET}] data\n{payload_json}\nTip: trailing"
        fake_bad = ScriptedBrowserOS([ACTIVITY])

        async def bad_call(tool_name, arguments):
            return bad_wrapped

        fake_bad.call = bad_call
        with self.assertRaises(RuntimeError):
            asyncio.run(bridge.read_rows(fake_bad, 7))

        # Verify maxChars is 150000
        self.assertEqual(bridge.EVALUATE_MAX_CHARS, 150_000)


if __name__ == "__main__":
    unittest.main()
