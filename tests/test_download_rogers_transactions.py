import csv
import tempfile
import unittest
from datetime import date
from pathlib import Path

from scripts import download_rogers_transactions as cli
from sources.csv.rogers import RogersStatement

HEADER = "Date,Reference Number,Activity Type,Amount,Merchant Name,Merchant Category Description\n"
SINCE, UNTIL = date(2026, 10, 1), date(2026, 10, 31)


class TestDownloadRogersTransactions(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp_path = Path(directory.name)

    def export(self, name: str, text: str) -> Path:
        path = self.tmp_path / name
        path.write_text(text)
        return path

    def test_combines_months_with_one_header_and_filters_the_range(self):
        september = self.export(
            "a.csv",
            HEADER
            + "2026-09-28,0001,TRANS,$3.00,TOO OLD,Retail\n"
            + "2026-10-02,0002,TRANS,$10.00,SHOP ONE,Retail\n",
        )
        october = self.export(
            "b.csv",
            HEADER
            + "2026-10-20,0003,TRANS,$4.50,SHOP TWO,Retail\n"
            + "2026-11-01,0004,TRANS,$5.00,TOO NEW,Retail\n",
        )
        target = self.tmp_path / "out" / "rogers.csv"
        rows = cli.combine_exports([september, october], SINCE, UNTIL, target)
        with target.open(newline="") as handle:
            written = list(csv.reader(handle))
        assert rows == 2
        assert written[0] == HEADER.strip().split(",")
        assert [row[1] for row in written[1:]] == ["0002", "0003"]
        df = RogersStatement(str(target)).get_df()
        assert df["merchant"].to_list() == ["SHOP ONE", "SHOP TWO"]

    def test_invalid_export_leaves_no_target(self):
        other_header = HEADER.replace("Amount", "Value")
        for name, texts in [
            ("bad-date", [HEADER + "10/02/2026,0001,TRANS,$1.00,X,Y\n"]),
            ("empty-range", [HEADER + "2026-12-02,0001,TRANS,$1.00,X,Y\n"]),
            ("no-header", [""]),
            (
                "header-mismatch",
                [
                    HEADER + "2026-10-02,0001,TRANS,$1.00,X,Y\n",
                    other_header + "2026-10-03,0002,TRANS,$1.00,X,Y\n",
                ],
            ),
        ]:
            with self.subTest(name=name):
                exports = [
                    self.export(f"{name}-{index}.csv", text)
                    for index, text in enumerate(texts)
                ]
                target = self.tmp_path / "target.csv"
                with self.assertRaises(RuntimeError):
                    cli.combine_exports(exports, SINCE, UNTIL, target)
                assert not target.exists()

    def test_collision(self):
        target = self.tmp_path / "target.csv"
        target.write_text("unchanged")
        raw = self.export("raw.csv", HEADER + "2026-10-02,0001,TRANS,$1.00,X,Y\n")
        with self.assertRaises(FileExistsError):
            cli.combine_exports([raw], SINCE, UNTIL, target)
        assert target.read_text() == "unchanged"
