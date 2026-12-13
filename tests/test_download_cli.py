"""Safety checks every BrowserOS downloader gets from scripts.download_cli.

One table row per bank and account, with synthetic exports only.
"""

import io
import stat
import tempfile
import unittest
from contextlib import redirect_stderr
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

from scripts import download_cibc_transactions as cibc
from scripts import download_cli
from scripts.browseros_common import InteractiveChallengeError
from scripts.simplii_browseros_bridge import SimpliiError
from scripts.td_browseros_bridge import TdError
from scripts import download_rogers_transactions as rogers
from scripts import download_simplii_transactions as simplii
from scripts import download_td_transactions as td
from scripts import download_triangle_transactions as triangle
from scripts.cibc_browseros_bridge import CibcError
from scripts.triangle_browseros_bridge import TriangleError

SINCE, UNTIL = "2026-10-01", "2026-10-31"
TODAY = date.today().isoformat()
TRIANGLE_HEAD = (
    "MY ACCOUNT TRANSACTIONS\n"
    "REF,TRANSACTION DATE,POSTED DATE,TYPE,DESCRIPTION,Category,AMOUNT\n"
)
ROGERS_HEAD = (
    "Date,Reference Number,Activity Type,Amount,Merchant Name,"
    "Merchant Category Description\n"
)
USAGE = "[-h] --output-dir OUTPUT_DIR --database {finance,parents_finance} "
DATES = "--since YYYY-MM-DD [--until YYYY-MM-DD] [--show-browser-error]"
SIMPLII = (Path(__file__).parent / "fixtures" / "simplii_visa.csv").read_text()


@dataclass
class Bank:
    module: ModuleType
    account: str | None
    export: str
    bad_export: str
    target: str
    card_type: str
    bank_error: Exception
    usage: str
    one_file: bool = False

    @property
    def name(self) -> str:
        return f"{self.module.SPEC.bank}-{self.account}".replace(" ", "-")

    def scrape_result(self, exports: list[Path]):
        return exports[0] if self.one_file else exports


BANKS = [
    Bank(
        cibc,
        None,
        "2026-10-01,SHOP ONE,10.00,,XXXX\n",
        "2026-10-01,SHOP ONE,1\n",
        f"cibc-mc-{SINCE}-{UNTIL}.csv",
        "cibc_mc",
        CibcError("CIBC rejected the verification code; rerun"),
        USAGE + DATES,
    ),
    Bank(
        triangle,
        None,
        TRIANGLE_HEAD + "#R1,2026-10-02,2026-10-03,PURCHASE,SHOP ONE,Retail,10.00\n",
        TRIANGLE_HEAD + "#R1,10/02/2026,2026-10-03,PURCHASE,SHOP ONE,Retail,1\n",
        f"triangle-{SINCE}-{UNTIL}.csv",
        "canadian_tire",
        TriangleError("Triangle rejected the verification code; rerun"),
        USAGE + DATES,
    ),
    Bank(
        rogers,
        None,
        ROGERS_HEAD + "2026-10-02,0001,TRANS,$10.00,SHOP ONE,Retail\n",
        ROGERS_HEAD + "10/02/2026,0001,TRANS,$10.00,SHOP ONE,Retail\n",
        f"rogers-{SINCE}-{TODAY}.csv",
        "rogers",
        InteractiveChallengeError(
            "Rogers Bank requires an interactive security challenge"
        ),
        USAGE + DATES,
    ),
    *(
        Bank(
            td,
            account,
            f"{day},SHOP ONE,10.00,,100.00\n",
            "2026-13-45,SHOP ONE,10.00,,100.00\n",
            f"td-{account}-{SINCE}-{TODAY}.csv",
            f"td_{account}",
            TdError("TD rejected the login credentials"),
            USAGE + "--account {visa,debit} " + DATES,
        )
        for account, day in [("visa", "10/02/2026"), ("debit", "2026-10-02")]
    ),
    *(
        Bank(
            simplii,
            account,
            SIMPLII,
            "Date, Description, Amount\n10/02/2026, SHOP ONE, 12.34\n",
            f"simplii-{account}-{SINCE}-{TODAY}.csv",
            f"simplii_{account}",
            SimpliiError("Simplii exported a non-CSV artifact"),
            USAGE + "--account {visa,debit} " + DATES,
            one_file=True,
        )
        for account in ("visa", "debit")
    ),
]


class TestDownloadCli(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name).resolve()

    def argv(self, bank: Bank, output_dir: Path) -> list[str]:
        argv = ["--output-dir", str(output_dir), "--database", "parents_finance"]
        if bank.account:
            argv += ["--account", bank.account]
        return argv + ["--since", SINCE, "--until", UNTIL]

    def stage(self, bank: Bank, text: str) -> Path:
        raw = self.tmp / "raw" / "export.csv"
        raw.parent.mkdir(exist_ok=True)
        raw.write_text(text)
        return raw

    def patch_bank(self, bank: Bank, result=None, error=None) -> list[tuple]:
        calls = []

        async def scrape(*args):
            calls.append(args)
            if error is not None:
                raise error
            return bank.scrape_result(result)

        self.enterContext(patch.object(bank.module, "run_scrape", scrape))
        self.enterContext(
            patch.object(bank.module, "credentials", lambda: ("user", "pass"))
        )
        return calls

    def main(self, bank: Bank, argv: list[str]) -> tuple[int, str]:
        with self.assertLogs(bank.module.logger, level="INFO") as logs:
            code = bank.module.main(argv)
        return code, "\n".join(logs.output)

    def test_writes_the_golden_file_owner_only_and_prints_the_loader(self):
        # V2, V6
        for bank in BANKS:
            with self.subTest(bank=bank.name):
                raw = self.stage(bank, bank.export)
                self.patch_bank(bank, [raw])
                out = self.tmp / bank.name
                code, output = self.main(bank, self.argv(bank, out))
                target = out / bank.target
                self.assertEqual(code, 0, output)
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
                self.assertIn(
                    "Load manually: uv run --frozen python -m scripts.load_transactions "
                    f"--type {bank.card_type} --filepath {target} "
                    "--database parents_finance",
                    output,
                )
                self.assertEqual([path.name for path in out.iterdir()], [bank.target])
                self.assertFalse(raw.exists())

    def test_refuses_an_output_dir_inside_the_repository(self):
        # V1
        inside = download_cli.REPOSITORY / "statements"
        for bank in BANKS:
            with self.subTest(bank=bank.name):
                self.enterContext(
                    patch.object(
                        bank.module,
                        "credentials",
                        lambda: self.fail("credentials read"),
                    )
                )
                code, output = self.main(bank, self.argv(bank, inside))
                self.assertEqual(code, 1)
                self.assertIn("Keep --output-dir outside the repository", output)
                self.assertFalse(inside.exists())

    def test_masks_unexpected_browser_errors_and_passes_the_banks_own(self):
        # V3
        for bank in BANKS:
            with self.subTest(bank=bank.name):
                # BrowserOS transport failures arrive as plain RuntimeError.
                self.patch_bank(bank, error=RuntimeError("raw page text token-123"))
                code, output = self.main(bank, self.argv(bank, self.tmp / "out"))
                self.assertEqual(code, 1)
                self.assertIn(
                    f"ERROR: {bank.module.SPEC.bank} browser download failed; ",
                    output,
                )
                self.assertNotIn("token-123", output)

                argv = self.argv(bank, self.tmp / "out") + ["--show-browser-error"]
                code, output = self.main(bank, argv)
                self.assertEqual(code, 1)
                self.assertIn("(RuntimeError: raw page text token-123)", output)

                self.patch_bank(bank, error=bank.bank_error)
                code, output = self.main(bank, self.argv(bank, self.tmp / "out"))
                self.assertEqual(code, 1)
                self.assertIn(f"ERROR: {bank.bank_error}", output)

    def test_never_overwrites_and_fails_before_the_browser(self):
        # V4
        for bank in BANKS:
            with self.subTest(bank=bank.name):
                out = self.tmp / bank.name
                out.mkdir()
                (out / bank.target).write_text("unchanged")
                calls = self.patch_bank(bank, [])
                code, output = self.main(bank, self.argv(bank, out))
                self.assertEqual(code, 1)
                self.assertIn("Refusing to overwrite existing file", output)
                self.assertEqual(calls, [])
                self.assertEqual((out / bank.target).read_text(), "unchanged")

    def test_a_bad_export_leaves_no_target_and_no_raw_export(self):
        # V5, through the bank's combine step and through parser validation
        for bank in BANKS:
            for name, text, validation in [
                ("combine", bank.bad_export, None),
                ("parser", bank.export, ValueError("raw parser text")),
            ]:
                with self.subTest(bank=bank.name, failure=name):
                    raw = self.stage(bank, text)
                    self.patch_bank(bank, [raw])
                    if validation:
                        self.enterContext(
                            patch.object(
                                download_cli,
                                "validate_download",
                                side_effect=validation,
                            )
                        )
                    out = self.tmp / f"{bank.name}-{name}"
                    code, output = self.main(bank, self.argv(bank, out))
                    self.assertEqual(code, 1)
                    self.assertFalse((out / bank.target).exists())
                    self.assertFalse(raw.exists())
                    self.assertNotIn("Load manually", output)
                    self.assertNotIn("raw parser text", output)

    def test_flags_and_interrupt_exit_code_are_unchanged(self):
        # V7: usage text captured from each command before the refactor.
        for bank in BANKS:
            with self.subTest(bank=bank.name):
                parser = download_cli.parser(bank.module.SPEC)
                parser.prog = "cmd"
                self.assertEqual(
                    " ".join(parser.format_usage().split()),
                    f"usage: cmd {bank.usage}",
                )
                with (
                    self.assertRaises(SystemExit) as exit_,
                    redirect_stderr(io.StringIO()),
                ):
                    parser.parse_args(self.argv(bank, self.tmp)[:-4])
                self.assertEqual(exit_.exception.code, 2)

                self.patch_bank(bank, error=KeyboardInterrupt())
                code, output = self.main(bank, self.argv(bank, self.tmp / "out"))
                self.assertEqual(code, 130)
                self.assertIn("Interrupted.", output)

    def test_shared_writer_removes_a_partly_written_target(self):
        # V5 for the shared writer: a write that fails after the file exists.
        target = self.tmp / "target.csv"
        with self.assertRaises(TypeError):
            download_cli.write_private(target, "not bytes")
        self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
