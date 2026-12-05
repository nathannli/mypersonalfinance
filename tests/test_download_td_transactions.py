import csv
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from scripts import download_td_transactions as cli

SINCE, UNTIL = date(2026, 10, 1), date(2026, 10, 31)


class TestDownloadTdTransactions(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp_path = Path(directory.name).resolve()

    def export(self, name: str, text: str) -> Path:
        path = self.tmp_path / "raw" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
        return path

    def test_combines_periods_in_each_accounts_date_format(self):
        for account, old, kept, new in [
            ("visa", "09/30/2026", ["10/02/2026", "10/20/2026"], "11/01/2026"),
            ("debit", "2026-09-30", ["2026-10-02", "2026-10-20"], "2026-11-01"),
        ]:
            with self.subTest(account=account):
                first = self.export(
                    f"{account}-a.csv",
                    f"{old},TOO OLD,3.00,,1.00\n{kept[0]},SHOP ONE,10.00,,1.00\n",
                )
                second = self.export(
                    f"{account}-b.csv",
                    f"{kept[1]},SHOP TWO,4.50,,1.00\n{new},TOO NEW,5.00,,1.00\n",
                )
                target = self.tmp_path / f"{account}.csv"
                rows = cli.combine_exports(
                    [first, second], SINCE, UNTIL, target, account=account
                )
                with target.open(newline="") as handle:
                    assert [row[0] for row in csv.reader(handle)] == kept
                assert rows == 2

    def test_invalid_export_leaves_no_target(self):
        for account, text in [
            ("visa", "2026-10-02,SHOP ONE,1.00,,1.00\n"),
            ("debit", "10/02/2026,SHOP ONE,1.00,,1.00\n"),
            ("debit", "2026-12-02,SHOP ONE,1.00,,1.00\n"),
        ]:
            with self.subTest(account=account, text=text):
                raw = self.export("bad.csv", text)
                target = self.tmp_path / "target.csv"
                with self.assertRaises(RuntimeError):
                    cli.combine_exports([raw], SINCE, UNTIL, target, account=account)
                assert not target.exists()

    def test_run_hands_the_account_to_the_bridge_seam(self):
        raw = self.export("debit.csv", "2026-10-02,SHOP ONE,10.00,,1.00\n")
        calls = []

        async def scrape(*args):
            calls.append(args)
            return [raw]

        self.enterContext(patch.object(cli, "run_scrape", scrape))
        self.enterContext(patch.object(cli, "credentials", lambda: ("user", "pass")))
        with self.assertLogs(cli.logger):
            target = cli.run(self.tmp_path / "out", "finance", "debit", SINCE, UNTIL)
        assert calls == [("debit", SINCE, UNTIL, "user", "pass")]
        assert target.name == f"td-debit-2026-10-01-{date.today().isoformat()}.csv"
