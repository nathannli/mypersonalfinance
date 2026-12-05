import asyncio
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from scripts import triangle_browseros_bridge as bridge

LOGIN = "/content/dashpublic/en/login.html"
VERIFY = bridge.VERIFICATION_PATH
SUMMARY = "/content/dash/en/private/Summary.html"
DETAILS = "/content/dash/en/private/Details.html"
OPTIONS = ["Current", "November 08, 2026", "October 08, 2026", "September 08, 2026"]


def page(path, body="", host=bridge.HOST):
    return f"[UNTRUSTED_PAGE_CONTENT origin=https://{host}{path}]\n{body}"


def details(selected="Current", disabled=True):
    options = "\n".join(
        f'      - option " {name} " [ref=e{10 + i}]' for i, name in enumerate(OPTIONS)
    )
    state = " [disabled]" if disabled else ""
    return page(
        DETAILS,
        '- tab "Transactions" [ref=e1]\n'
        f'    - combobox "STATEMENT PERIOD" [collapsed] [ref=e2]: "{selected}"\n'
        "      - MenuListPopup\n"
        f"{options}\n"
        '    - combobox "TYPE OF TRANSACTIONS" [collapsed] [ref=e3]: "All"\n'
        '      - combobox "DOWNLOAD TYPE:" [collapsed] [ref=e4]: "Download type:"\n'
        f'      - button "DOWNLOAD "{state} [ref=e5]',  # live name has a trailing space
    )


class Session:
    def __init__(self, snapshots):
        self.snapshots = iter(snapshots)
        self.calls = []

    async def call(self, name, args, **kwargs):
        self.calls.append((name, args))
        if name == "snapshot":
            return next(self.snapshots)
        return ""


class TestTriangleBrowserOSBridge(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp_path = Path(directory.name)
        self.enterContext(patch.object(bridge.asyncio, "sleep", self.no_sleep))

    @staticmethod
    async def no_sleep(_):
        return None

    def test_origin(self):
        for host in ["www.ctfs.com.evil.test", "ctfs.com", "evil.test"]:
            with self.subTest(host=host):
                with self.assertRaises(bridge.TriangleError):
                    bridge.require_origin(page(LOGIN, host=host))
        assert bridge.require_origin(page(LOGIN)) == LOGIN

    def test_site_errors(self):
        for text in ["CAPTCHA", "Incorrect username", "Your code has expired"]:
            with self.subTest(text=text):
                with self.assertRaisesRegex(bridge.TriangleError, "site error"):
                    bridge.check_page(page(LOGIN, text))

    def test_periods(self):
        cases = [
            (
                date(2026, 10, 1),
                date(2026, 12, 4),
                ["October 08, 2026", "November 08, 2026", "Current"],
            ),
            (date(2026, 11, 9), date(2026, 12, 4), ["Current"]),
            (
                date(2026, 9, 1),
                date(2026, 9, 30),
                ["September 08, 2026", "October 08, 2026"],
            ),
            (date(2026, 8, 1), date(2026, 8, 31), ["September 08, 2026"]),
        ]
        for since, until, expected in cases:
            with self.subTest(since=since, until=until):
                assert (
                    bridge.periods_to_fetch(
                        [f" {name} " for name in OPTIONS], since, until
                    )
                    == expected
                )
        with self.assertLogs(bridge.logger, level="WARNING"):
            bridge.periods_to_fetch(OPTIONS, date(2026, 1, 1), date(2026, 9, 1))
        with self.assertRaises(bridge.TriangleError):
            bridge.periods_to_fetch(
                ["November 08, 2026"], date(2026, 1, 1), date(2026, 9, 1)
            )

    def test_period_options_reads_only_its_box(self):
        assert bridge.period_options(details()) == [f" {name} " for name in OPTIONS]

    def test_login_then_code_once(self):
        login = page(
            LOGIN,
            '- textbox "Username" [required] [ref=e1]\n'
            '- textbox "Password" [required] [ref=e2]\n'
            '- button "Sign In" [ref=e3]',
        )
        verify = page(
            VERIFY,
            '- textbox [required] [ref=e4]\n- button "CANCEL" [ref=e5]\n- button "SUBMIT" [ref=e6]',
        )
        signed = page(SUMMARY, '- button "LOGOUT" [ref=e7]')
        session = Session([login, login, verify, verify, verify, signed, signed])
        alerts = []
        self.enterContext(patch.object(bridge, "send_alert", alerts.append))
        self.enterContext(
            patch.object(
                bridge, "read_verification_code", lambda deadline, **kw: "12345678"
            )
        )
        asyncio.run(bridge.authenticate(session, 1, "user", "password"))
        fills = [a for n, a in session.calls if n == "act" and a["kind"] == "fill"]
        assert [len(f["fields"]) for f in fills] == [2, 1]
        assert all(f["sensitive"] is True for f in fills)
        assert fills[1]["fields"][0]["ref"] == "e4"
        clicks = [
            a["ref"] for n, a in session.calls if n == "act" and a["kind"] == "click"
        ]
        assert clicks == ["e3", "e6"]
        assert len(alerts) == 1 and "12345678" not in alerts[0]

    def test_rejected_code_is_not_retried(self):
        verify = page(
            VERIFY, '- textbox [required] [ref=e4]\n- button "SUBMIT" [ref=e6]'
        )
        moved = page(LOGIN, "")
        session = Session([verify, verify, verify, moved, verify])
        self.enterContext(patch.object(bridge, "send_alert", lambda _: None))
        self.enterContext(
            patch.object(
                bridge, "read_verification_code", lambda deadline, **kw: "123456"
            )
        )
        with self.assertRaisesRegex(bridge.TriangleError, "rejected or expired"):
            asyncio.run(bridge.authenticate(session, 1, "user", "password"))

    def test_signed_in_skips_credentials(self):
        self.enterContext(
            patch.object(bridge, "send_alert", lambda _: self.fail("alert"))
        )
        session = Session([page(SUMMARY, '- button "LOGOUT" [ref=e1]')])
        asyncio.run(bridge.authenticate(session, 1, "user", "password"))
        assert not [c for c in session.calls if c[0] == "act"]

    def test_export_downloads_each_needed_period(self):
        raws = []

        def fake_download(_):
            raw = self.tmp_path / f"Transactions{len(raws)}.csv"
            raw.write_text("synthetic")
            raws.append(raw)
            return raw

        self.enterContext(patch.object(bridge, "download_path", fake_download))
        nov = "November 08, 2026"
        snapshots = [
            details(),  # details page loaded
            details(),  # statement periods listed
            details(nov),  # period selected
            details(nov, disabled=False),  # CSV chosen
            details(nov, disabled=False),  # Current not shown yet
            details("Current", disabled=False),
            details("Current", disabled=False),
        ]
        session = Session(snapshots)
        result = asyncio.run(
            bridge.export_activity(
                session,
                1,
                date(2026, 11, 1),
                date(2026, 12, 4),
                self.tmp_path / "private",
            )
        )
        selects = [
            a["value"] for n, a in session.calls if n == "act" and a["kind"] == "select"
        ]
        assert selects == [nov, "CSV", "Current", "CSV"]
        downloads = [a["ref"] for n, a in session.calls if n == "download"]
        assert downloads == ["e5", "e5"]
        assert [p.name for p in result] == ["triangle-0.csv", "triangle-1.csv"]
        assert not any(raw.exists() for raw in raws)

    def test_task_tab_cleanup(self):
        for fails in [False, True]:
            with self.subTest(fails=fails):

                class OwnedSession(Session):
                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *args):
                        pass

                    async def call(self, name, args, **kwargs):
                        if name == "tabs" and args["action"] == "new":
                            self.calls.append((name, args))
                            return "Created page 42"
                        return await super().call(name, args, **kwargs)

                session = OwnedSession([page(SUMMARY, '- button "LOGOUT" [ref=e1]')])

                async def authenticate(*args):
                    if fails:
                        raise bridge.TriangleError("Synthetic failure")

                async def export(session, page_id, since, until, workdir):
                    artifact = workdir / "triangle-0.csv"
                    artifact.write_text("synthetic")
                    return [artifact]

                self.enterContext(patch.object(bridge, "authenticate", authenticate))
                self.enterContext(patch.object(bridge, "export_activity", export))
                self.enterContext(
                    patch(
                        "scripts.browseros_common.browseros_mcp_url",
                        lambda: "http://127.0.0.1/mcp",
                    )
                )
                args = (date(2026, 10, 1), date(2026, 10, 31), "u", "p")
                if fails:
                    with self.assertRaises(bridge.TriangleError):
                        asyncio.run(
                            bridge.run_download(
                                *args, session_factory=lambda _: session
                            )
                        )
                else:
                    artifacts = asyncio.run(
                        bridge.run_download(*args, session_factory=lambda _: session)
                    )
                    artifacts[0].unlink()
                    artifacts[0].parent.rmdir()
                assert ("tabs", {"action": "close", "page": 42}) in session.calls
                assert (
                    "act",
                    {"page": 42, "kind": "click", "ref": "e1"},
                ) in session.calls


if __name__ == "__main__":
    unittest.main()
