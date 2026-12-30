import asyncio
import os
import pty
import termios
import time

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import cibc_browseros_bridge as bridge


def page(host, body=""):
    return f"[UNTRUSTED_PAGE_CONTENT origin=https://{host}]\n{body}"


class Session:
    def __init__(self, snapshots):
        self.snapshots = iter(snapshots)
        self.calls = []

    async def call(self, name, args, **kwargs):
        self.calls.append((name, args))
        if name == "snapshot":
            return next(self.snapshots)
        return ""


class TestCibcBrowserOSBridge(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp_path = Path(directory.name)

    def test_secret_origin(self):
        for host in [
            "secure.cibc.com.evil.test",
            "www.cibconline.cibc.com",
            "www.cibc.com",
            "evil.test",
        ]:
            with self.subTest(host=host):
                with self.assertRaises(RuntimeError):
                    bridge.require_origin(page(host), secret=True)

    def test_sign_on_link_clicked_from_public_page(self):
        start = page(
            bridge.START_HOST,
            '- link "Sign on to CIBC Online Banking." [ref=e1]',
        )
        signed = page(bridge.EXPORT_HOST, '- button "Sign out" [ref=e2]')
        session = Session([start, start, signed])
        asyncio.run(bridge.authenticate(session, 1, "user", "password"))
        self.assertEqual(
            session.calls[1],
            ("act", {"page": 1, "kind": "click", "ref": "e1"}),
        )

    def test_offer_page_dismissed_before_sign_in(self):
        offer = page(
            bridge.EXPORT_HOST,
            '- heading "Earn a $100 Digital Costco Shop Card" [level=1]\n'
            '- button "No thanks." [ref=e3]',
        )
        signed = page(bridge.EXPORT_HOST, '- button "Sign out" [ref=e4]')
        session = Session([offer, signed])
        asyncio.run(bridge.authenticate(session, 1, "user", "password"))
        self.assertEqual(
            session.calls[1],
            ("act", {"page": 1, "kind": "click", "ref": "e3"}),
        )

    def test_offer_page_retries_after_cooldown(self):
        offer = page(
            bridge.EXPORT_HOST,
            '- button "No thanks." [ref=e3]',
        )
        signed = page(bridge.EXPORT_HOST, '- button "Sign out" [ref=e4]')
        session = Session([offer, offer, signed])
        self.enterContext(patch.object(bridge, "OFFER_RETRY_SECONDS", 0))
        asyncio.run(bridge.authenticate(session, 1, "user", "password"))
        clicks = [
            args
            for name, args in session.calls
            if name == "act" and args["kind"] == "click"
        ]
        self.assertEqual(
            clicks,
            [
                {"page": 1, "kind": "click", "ref": "e3"},
                {"page": 1, "kind": "click", "ref": "e3"},
            ],
        )

    def test_transition_snapshot_without_origin_is_tolerated(self):
        offer = page(
            bridge.EXPORT_HOST,
            '- button "No thanks." [ref=e3]',
        )
        signed = page(bridge.EXPORT_HOST, '- button "Sign out" [ref=e4]')
        session = Session([offer, "loading", signed])
        asyncio.run(bridge.authenticate(session, 1, "user", "password"))
        clicks = [
            args
            for name, args in session.calls
            if name == "act" and args["kind"] == "click"
        ]
        self.assertEqual(clicks, [{"page": 1, "kind": "click", "ref": "e3"}])

    def test_remembered_card_uses_different_card(self):
        remembered = page(
            bridge.LOGIN_HOST,
            '- button "Sign on with a different card" [ref=e1]',
        )
        card = page(
            bridge.LOGIN_HOST,
            '- textbox "Card number" [ref=e2]\n- button "Continue" [ref=e3]',
        )
        signed = page(bridge.EXPORT_HOST, '- button "Sign out" [ref=e4]')
        session = Session([remembered, remembered, card, card, signed])
        asyncio.run(bridge.authenticate(session, 1, "user", "password"))
        self.assertEqual(
            session.calls[1],
            ("act", {"page": 1, "kind": "click", "ref": "e1"}),
        )
        fills = [
            args
            for name, args in session.calls
            if name == "act" and args["kind"] == "fill"
        ]
        assert len(fills) == 1 and fills[0]["fields"][0]["value"] == "user"

    def test_login_uses_canonical_keys(self):
        current = page(
            bridge.LOGIN_HOST,
            '- textbox "Password (case sensitive)" [ref=e1]\n- button "Sign on" [ref=e2]',
        )
        signed = page(bridge.EXPORT_HOST, '- button "Sign out" [ref=e3]')
        session = Session([current, current, signed])
        asyncio.run(bridge.authenticate(session, 1, "user", "password"))
        keys = [
            a["key"] for n, a in session.calls if n == "act" and a["kind"] == "press"
        ]
        assert keys == ["Escape", "Enter"]

    def test_sole_card(self):
        one = '- option "CIBC MasterCard XXXX" [ref=e1]'
        assert bridge.mastercard_option(one) == "CIBC MasterCard XXXX"
        for body in ["", one + '\n- option "CIBC MasterCard YYYY" [ref=e2]']:
            with self.assertRaises(RuntimeError):
                bridge.mastercard_option(body)

    def test_actual_terminal_timeout_restores_echo(self):
        master, slave = pty.openpty()
        before = termios.tcgetattr(slave)
        start = time.monotonic()
        try:
            with self.assertRaisesRegex(RuntimeError, "Timed out"):
                bridge.read_verification_code(
                    time.monotonic() + 0.08, fd=slave, error=bridge.CibcError
                )
            assert time.monotonic() - start < 1
            assert termios.tcgetattr(slave) == before
        finally:
            os.close(master)
            os.close(slave)

    def test_terminal_timeout_discards_partial_secret(self):
        import threading

        master, slave = pty.openpty()
        previous = termios.tcgetattr(slave)

        def enter():
            while termios.tcgetattr(slave)[3] & termios.ECHO:
                time.sleep(0.001)
            os.write(master, b"123456")

        thread = threading.Thread(target=enter)
        thread.start()
        try:
            with self.assertRaisesRegex(bridge.CibcError, "Timed out"):
                bridge.read_verification_code(
                    time.monotonic() + 0.2, fd=slave, error=bridge.CibcError
                )
            thread.join(timeout=1)
            assert not thread.is_alive()
            assert termios.tcgetattr(slave) == previous
            os.write(master, b"\n")
            assert os.read(slave, 1024) == b"\n"
        finally:
            os.close(master)
            os.close(slave)

    def test_hidden_terminal_input(self):
        import threading

        master, slave = pty.openpty()

        def enter():
            time.sleep(0.05)
            assert not termios.tcgetattr(slave)[3] & termios.ECHO
            os.write(master, b"bad\n123456\n")

        thread = threading.Thread(target=enter)
        thread.start()
        try:
            assert (
                bridge.read_verification_code(
                    time.monotonic() + 1, fd=slave, error=bridge.CibcError
                )
                == "123456"
            )
            assert termios.tcgetattr(slave)[3] & termios.ECHO
        finally:
            thread.join()
            os.close(master)
            os.close(slave)

    def test_no_terminal(self):
        self.enterContext(patch.object(os, "isatty", lambda fd: False))
        with self.assertRaisesRegex(RuntimeError, "interactive"):
            bridge.read_verification_code(time.monotonic() + 1, error=bridge.CibcError)

    def test_authenticated_skips_code_and_alert(self):
        self.enterContext(
            patch.object(bridge, "send_alert", lambda _: self.fail("alert"))
        )
        self.enterContext(
            patch.object(
                bridge, "read_verification_code", lambda _, error: self.fail("input")
            )
        )
        session = Session([page(bridge.EXPORT_HOST, '- button "Sign out" [ref=e1]')])
        asyncio.run(bridge.authenticate(session, 1, "user", "password"))
        assert not [c for c in session.calls if c[0] == "act"]

    def test_code_once_and_missing_alert_warning(self):
        with self.assertLogs(bridge.logger, level="INFO") as logs:
            current = page(
                bridge.LOGIN_HOST,
                '- textbox "Verification code" [ref=e1]\n- button "Continue" [ref=e2]',
            )
            signed = page(bridge.EXPORT_HOST, '- button "Sign out" [ref=e3]')
            session = Session([current, current, current, signed, signed])
            alerts = []
            self.enterContext(patch.dict(os.environ))
            os.environ.pop("DISCORD_ALERT_URL", None)
            self.enterContext(patch.object(bridge, "load_bao_secrets"))
            self.enterContext(patch.object(bridge, "send_alert", alerts.append))
            self.enterContext(
                patch.object(
                    bridge, "read_verification_code", lambda deadline, error: "123456"
                )
            )
            asyncio.run(bridge.authenticate(session, 1, "user", "password"))
            fills = [
                args
                for name, args in session.calls
                if name == "act" and args["kind"] == "fill"
            ]
            assert len(fills) == 1
            assert fills[0]["sensitive"] is True
            assert len(alerts) == 1 and "123456" not in alerts[0]
            assert "reminder not delivered" in "\n".join(logs.output)
            assert "123456" not in "\n".join(logs.output)

    def test_site_errors(self):
        for text in [
            "CAPTCHA",
            "invalid code",
            "code has expired",
            "date range is invalid",
            "not available for this account",
        ]:
            with self.subTest(text=text):
                with self.assertRaisesRegex(RuntimeError, "site error"):
                    bridge.check_page(page(bridge.LOGIN_HOST, text))

    def test_task_tab_cleanup(self):
        for fails in [False, True]:
            with self.subTest(fails=fails):
                from datetime import date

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

                session = OwnedSession(
                    [page(bridge.EXPORT_HOST, '- button "Sign out" [ref=e1]')]
                )

                async def authenticate(*args):
                    if fails:
                        raise bridge.CibcError("Synthetic failure")

                async def export(session, page_id, since, until, workdir):
                    artifact = workdir / "cibc.csv"
                    artifact.write_text("synthetic")
                    return [artifact]

                self.enterContext(patch.object(bridge, "authenticate", authenticate))
                self.enterContext(patch.object(bridge, "export_activity", export))
                self.enterContext(
                    patch("scripts.browseros_common.SIGN_OUT_SETTLE_SECONDS", 0)
                )
                self.enterContext(
                    patch(
                        "scripts.browseros_common.browseros_mcp_url",
                        lambda: "http://127.0.0.1/mcp",
                    )
                )
                if fails:
                    with self.assertRaises(bridge.CibcError):
                        asyncio.run(
                            bridge.run_download(
                                date(2026, 10, 1),
                                date(2026, 10, 31),
                                "u",
                                "p",
                                session_factory=lambda _: session,
                            )
                        )
                else:
                    artifacts = asyncio.run(
                        bridge.run_download(
                            date(2026, 10, 1),
                            date(2026, 10, 31),
                            "u",
                            "p",
                            session_factory=lambda _: session,
                        )
                    )
                    artifacts[0].unlink()
                    artifacts[0].parent.rmdir()
                assert ("tabs", {"action": "close", "page": 42}) in session.calls
                assert not any(
                    n == "tabs" and a.get("page") not in (None, 42)
                    for n, a in session.calls
                )

    def test_terminal_eof_restores_echo(self):
        import threading

        master, slave = pty.openpty()
        previous = termios.tcgetattr(slave)

        def enter():
            time.sleep(0.05)
            os.write(master, b"\x04")

        thread = threading.Thread(target=enter)
        thread.start()
        try:
            with self.assertRaisesRegex(bridge.CibcError, "input ended"):
                bridge.read_verification_code(
                    time.monotonic() + 1, fd=slave, error=bridge.CibcError
                )
            assert termios.tcgetattr(slave) == previous
        finally:
            thread.join()
            os.close(master)
            os.close(slave)

    def test_export_sets_six_dates_and_csv(self):
        tmp_path = self.tmp_path
        from datetime import date

        names = [
            "Account:",
            "From month",
            "From day",
            "From year",
            "To month",
            "To day",
            "To year",
            "Financial management software:",
        ]
        body = "\n".join(
            f'- combobox "{name}" [ref=e{i}]' for i, name in enumerate(names)
        )
        body += '\n- option "CIBC MasterCard XXXX" [ref=e20]\n- button "Download Transactions" [ref=e21]\n- generic [ref=e22] [cursor=pointer]: All within date range'
        current = page(bridge.EXPORT_HOST, body)
        session = Session([current] * 11)
        raw = tmp_path / "download.csv"
        raw.write_text("synthetic")
        self.enterContext(patch.object(bridge, "download_path", lambda _: raw))
        result = asyncio.run(
            bridge.export_activity(
                session, 1, date(2026, 10, 1), date(2026, 10, 31), tmp_path / "private"
            )
        )
        selects = [
            a["value"] for n, a in session.calls if n == "act" and a["kind"] == "select"
        ]
        assert selects == [
            "CIBC MasterCard XXXX",
            "October",
            "1",
            "2026",
            "October",
            "31",
            "2026",
            "Spreadsheet (CSV)",
        ]
        assert any(
            n == "act" and a["kind"] == "click" and a["ref"] == "e22"
            for n, a in session.calls
        )
        assert result[0].exists() and not raw.exists()
