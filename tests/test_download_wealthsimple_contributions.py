import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

from scripts import download_wealthsimple_contributions as downloader
from services.registered_contributions import DisplayedTotal

EXPORT = (
    "effective_date,account_id,account_type,activity_type,activity_sub_type,"
    "currency,net_cash_amount\n"
    "2026-05-01,ACCT1,TFSA,MoneyMovement,EFT,CAD,100\n"
    "2026-05-02,ACCT1,TFSA,MoneyMovement,EFT,CAD,50\n"
)


@patch.object(downloader, "credentials", return_value=("e", "p", "t"))
class TestRun(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.output = Path(directory.name) / "out"
        self.raw = Path(directory.name) / "raw" / "export.csv"
        self.raw.parent.mkdir()
        self.raw.write_text(EXPORT, encoding="utf-8")
        self.target = self.output / f"ws-contributions-{date.today().isoformat()}.csv"

    def run_with_total(self, amount):
        total = DisplayedTotal(Decimal(amount), date(2026, 1, 1), date(2026, 12, 31))
        export = AsyncMock(return_value=(self.raw, {"TFSA": total}))
        with patch.object(downloader, "run_contributions_export", export):
            return downloader.run(self.output)

    def test_reconciled_export_is_moved(self, _credentials):
        with self.assertLogs(downloader.logger) as logs:
            saved = self.run_with_total("150")

        self.assertEqual(saved, self.target.resolve())
        self.assertEqual(saved.read_text(encoding="utf-8"), EXPORT)
        self.assertFalse(self.raw.exists())
        self.assertIn("scripts.load_registered_contributions", logs.output[-1])

    def test_mismatch_leaves_no_file(self, _credentials):
        with self.assertRaisesRegex(RuntimeError, "do not match"):
            self.run_with_total("149.99")

        self.assertFalse(self.target.exists())
        self.assertFalse(self.raw.exists())

    def test_existing_destination_is_refused_before_login(self, _credentials):
        self.output.mkdir()
        self.target.write_text("old", encoding="utf-8")

        with patch.object(downloader, "run_contributions_export") as export:
            with self.assertRaises(FileExistsError):
                downloader.run(self.output)

        export.assert_not_called()
        self.assertEqual(self.target.read_text(encoding="utf-8"), "old")

    def test_exports_from_first_tax_year_through_today(self, _credentials):
        total = DisplayedTotal(Decimal("150"), date(2026, 1, 1), date(2026, 12, 31))
        export = AsyncMock(return_value=(self.raw, {"TFSA": total}))
        with patch.object(downloader, "run_contributions_export", export):
            downloader.run(self.output)

        export.assert_awaited_once_with(
            "e",
            "p",
            "t",
            start_date=date(2025, 1, 1),
            end_date=date.today(),
        )

    def test_start_year_sets_the_export_start_date(self, _credentials):
        total = DisplayedTotal(Decimal("150"), date(2026, 1, 1), date(2026, 12, 31))
        export = AsyncMock(return_value=(self.raw, {"TFSA": total}))
        with patch.object(downloader, "run_contributions_export", export):
            downloader.run(self.output, 2026)

        export.assert_awaited_once_with(
            "e",
            "p",
            "t",
            start_date=date(2026, 1, 1),
            end_date=date.today(),
        )

    def test_start_year_before_2025_is_refused(self, _credentials):
        with self.assertRaisesRegex(ValueError, "before 2025"):
            downloader.run(self.output, 2024)


if __name__ == "__main__":
    unittest.main()
