"""V2: every bank's timeout, challenge and page-changed text, byte for byte."""

import asyncio
import unittest

from scripts import amex_browseros_bridge as amex
from scripts import browseros_common as common
from scripts import cibc_browseros_bridge as cibc
from scripts import rogers_browseros_bridge as rogers
from scripts import simplii_browseros_bridge as simplii
from scripts import td_browseros_bridge as td
from scripts import triangle_browseros_bridge as triangle
from scripts import wealthsimple_browseros_bridge as wealthsimple

TIMEOUTS = [
    (simplii, simplii.SimpliiError, "Timed out waiting for Simplii the export form"),
    (rogers, rogers.RogersError, "Timed out waiting for Rogers the export form"),
    (td, td.TdError, "Timed out waiting for TD the export form"),
    (cibc, cibc.CibcError, "Timed out waiting for CIBC the export form"),
    (
        triangle,
        triangle.TriangleError,
        "Timed out waiting for Triangle the export form",
    ),
]
CHALLENGES = [
    (
        simplii,
        "CAPTCHA",
        common.InteractiveChallengeError,
        "Simplii requires an interactive security challenge",
    ),
    (
        rogers,
        "Verify you are human",
        common.InteractiveChallengeError,
        "Rogers requires an interactive security challenge",
    ),
    (
        td,
        "CAPTCHA",
        common.InteractiveChallengeError,
        "TD requires an interactive security challenge",
    ),
    (
        wealthsimple,
        "Check your phone",
        wealthsimple.InteractiveChallengeError,
        "Wealthsimple requires an interactive security challenge",
    ),
    (
        amex,
        "Security verification",
        RuntimeError,
        "Amex requires an interactive security challenge",
    ),
]
PAGE_CHANGED = [
    (cibc, cibc.CibcError, "CIBC page changed: Download unavailable"),
    (triangle, triangle.TriangleError, "Triangle page changed: Download unavailable"),
]


class TestBankMessages(unittest.TestCase):
    def test_timeout(self):
        for bridge, error, message in TIMEOUTS:
            with self.subTest(bank=bridge.__name__):
                with self.assertRaises(RuntimeError) as raised:
                    asyncio.run(
                        bridge.wait_for(
                            None, 1, lambda _: True, "the export form", timeout=0
                        )
                    )
                self.assertIs(type(raised.exception), error)
                self.assertEqual(str(raised.exception), message)

    def test_challenge(self):
        for bridge, text, error, message in CHALLENGES:
            with self.subTest(bank=bridge.__name__):
                bridge.require_no_interactive_challenge('- heading "Welcome"')
                with self.assertRaises(RuntimeError) as raised:
                    bridge.require_no_interactive_challenge(f'- text "{text}"')
                self.assertIs(type(raised.exception), error)
                self.assertEqual(str(raised.exception), message)

    def test_amex_trust_device_passes_even_beside_a_marker(self):
        amex.require_no_interactive_challenge(
            "Security verification: trust device\ncaptcha"
        )

    def test_page_changed(self):
        for bridge, error, message in PAGE_CHANGED:
            with self.subTest(bank=bridge.__name__):
                with self.assertRaises(RuntimeError) as raised:
                    bridge.required('- button "Upload" [ref=e1]', "Download")
                self.assertIs(type(raised.exception), error)
                self.assertEqual(str(raised.exception), message)


if __name__ == "__main__":
    unittest.main()
