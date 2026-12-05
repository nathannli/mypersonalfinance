import csv
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from scripts import download_triangle_transactions as cli

TITLE = "MY ACCOUNT TRANSACTIONS\nStart Date,End Date,Current Balance,Available Credit\n2026-10-01,2026-10-31,1.00,2.00\n"
HEADER = "REF,TRANSACTION DATE,POSTED DATE,TYPE,DESCRIPTION,Category,AMOUNT\n"


def export(path: Path, *rows: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(TITLE + HEADER + "".join(f"{row}\n" for row in rows))
    return path


class TestDownloadTriangleTransactions(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp_path = Path(directory.name)

    def scrape_returns(self, exports):
        async def scrape(*args):
            return exports

        self.enterContext(patch.object(cli, "run_scrape", scrape))
        self.enterContext(patch.object(cli, "credentials", lambda: ("user", "pass")))

    def test_combines_filters_and_parses(self):
        raw = self.tmp_path / "raw"
        first = export(
            raw / "a.csv",
            "#R1,2026-10-02,2026-10-03,PURCHASE,SHOP ONE,Retail,10.00",
            "#R2,2026-10-05,2026-10-06,PAYMENT,BANK PAYMENT, ,-10.00",
            "#R0,2026-09-28,2026-10-01,PURCHASE,TOO OLD,Retail,3.00",
        )
        second = export(
            raw / "b.csv",
            "#R1,2026-10-02,2026-10-03,PURCHASE,SHOP ONE,Retail,10.00",
            "#R3,2026-10-20,2026-10-22,RETURN,SHOP TWO,Retail,-4.50",
        )
        self.scrape_returns([first, second])
        with self.assertLogs(cli.logger, level="INFO") as logs:
            target = cli.run(
                self.tmp_path / "out",
                "parents_finance",
                date(2026, 10, 1),
                date(2026, 10, 31),
            )
        with target.open() as handle:
            refs = [row[0] for row in csv.reader(handle)][2:]
        assert refs == ["#R1", "#R2", "#R3"]
        df = cli.CanadianTireStatement(str(target)).get_df()
        assert df["merchant"].to_list() == ["SHOP ONE", "SHOP TWO"]
        output = "\n".join(logs.output)
        assert "--type canadian_tire" in output
        assert "--database parents_finance" in output
        assert "pending" in output
        assert not first.exists() and not second.exists()

    def test_invalid_export_leaves_no_target(self):
        target = self.tmp_path / "target.csv"
        for name, text in [
            (
                "no-header",
                "MY ACCOUNT TRANSACTIONS\n#R1,2026-10-02,2026-10-03,PURCHASE,X,Y,1\n",
            ),
            ("bad-date", TITLE + HEADER + "#R1,10/02/2026,2026-10-03,PURCHASE,X,Y,1\n"),
            (
                "bad-money",
                TITLE + HEADER + "#R1,2026-10-02,2026-10-03,PURCHASE,X,Y,1e999\n",
            ),
            ("short", TITLE + HEADER + "#R1,2026-10-02,PURCHASE,X,1\n"),
            (
                "empty-range",
                TITLE + HEADER + "#R1,2026-12-02,2026-12-03,PURCHASE,X,Y,1\n",
            ),
        ]:
            with self.subTest(name=name):
                raw = self.tmp_path / f"{name}.csv"
                raw.write_text(text)
                with self.assertRaises(RuntimeError):
                    cli.combine_exports(
                        [raw], date(2026, 10, 1), date(2026, 10, 31), target
                    )
                assert not target.exists()

    def test_collision(self):
        target = self.tmp_path / "target.csv"
        target.write_text("unchanged")
        raw = export(
            self.tmp_path / "raw.csv",
            "#R1,2026-10-02,2026-10-03,PURCHASE,X,Y,1",
        )
        with self.assertRaises(FileExistsError):
            cli.combine_exports([raw], date(2026, 10, 1), date(2026, 10, 31), target)
        assert target.read_text() == "unchanged"

    def test_preflight_before_credentials(self):
        self.enterContext(
            patch.object(cli, "credentials", lambda: self.fail("credentials reached"))
        )
        with self.assertRaises(ValueError):
            cli.run(
                self.tmp_path, "parents_finance", date(2026, 2, 1), date(2026, 1, 1)
            )
        with self.assertRaises(ValueError):
            cli.run(
                Path(cli.__file__).parents[1] / "out",
                "parents_finance",
                date(2026, 1, 1),
            )

    def test_import_does_not_connect_to_postgres(self):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                """
import psycopg
import sqlalchemy

def forbidden(*args, **kwargs):
    raise AssertionError("Database connection attempted")
psycopg.connect = forbidden
sqlalchemy.create_engine = forbidden
import scripts.download_triangle_transactions
import scripts.triangle_browseros_bridge
""",
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
