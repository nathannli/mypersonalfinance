"""Needs the Docker copy: `scripts/local_test_db.py up`, then CONTRIBUTIONS_TEST_DB=1."""

import os
import unittest
from datetime import date
from decimal import Decimal

import psycopg

from scripts.load_registered_contributions import load
from scripts.local_test_db import LOCAL_URI
from services.registered_contributions import Contribution
from utils.repo_paths import repo_root

DDL_FILES = ("registered_contributions", "contribution_room", "contribution_status")


def row(
    amount="100",
    *,
    day=date(2026, 5, 1),
    year=2026,
    seq=1,
    account_name=None,
):
    return Contribution(day, "TFSA", "ACCT1", year, Decimal(amount), seq, account_name)


@unittest.skipUnless(
    os.environ.get("CONTRIBUTIONS_TEST_DB") == "1", "needs the Docker test database"
)
class TestLoad(unittest.TestCase):
    def setUp(self):
        self.conn = psycopg.connect(f"{LOCAL_URI}/finance")
        self.addCleanup(self.conn.close)
        self.addCleanup(self.conn.rollback)
        self.conn.execute("CREATE SCHEMA contributions_test")
        self.conn.execute("SET search_path TO contributions_test")
        for name in DDL_FILES:
            path = repo_root() / "ddl" / "finance" / f"{name}.sql"
            self.conn.execute(path.read_text(encoding="utf-8"))

    def stored(self):
        return self.conn.execute(
            "SELECT date, amount, tax_year, seq FROM registered_contributions "
            "ORDER BY date, seq"
        ).fetchall()

    def status(self):
        return self.conn.execute(
            "SELECT room, contributed, remaining FROM contribution_status"
        ).fetchall()

    def names(self):
        return [
            stored[0]
            for stored in self.conn.execute(
                "SELECT account_name FROM registered_contributions ORDER BY date, seq"
            ).fetchall()
        ]

    def add_room(self, room):
        self.conn.execute(
            "INSERT INTO contribution_room VALUES ('TFSA', 2026, %s)", (room,)
        )

    def test_twins_are_both_stored(self):
        load(self.conn, [row(seq=1), row(seq=2)])

        self.assertEqual([stored[3] for stored in self.stored()], [1, 2])

    def test_reload_adds_nothing(self):
        load(self.conn, [row(), row(seq=2)])
        load(self.conn, [row(), row(seq=2)])

        self.assertEqual(len(self.stored()), 2)

    def test_changed_tax_year_updates_row(self):
        load(self.conn, [row()])
        load(self.conn, [row(year=2027)])

        self.assertEqual([stored[2] for stored in self.stored()], [2027])

    def test_account_name_is_stored_and_kept_on_reload(self):
        load(self.conn, [row(account_name="Automated Investing TFSA")])
        self.assertEqual(self.names(), ["Automated Investing TFSA"])

        load(self.conn, [row(account_name="TFSA")])
        self.assertEqual(self.names(), ["Automated Investing TFSA"])

        load(self.conn, [row()])
        self.assertEqual(self.names(), ["Automated Investing TFSA"])

    def test_missing_account_name_is_filled_on_reload(self):
        load(self.conn, [row()])
        self.assertEqual(self.names(), [None])

        load(self.conn, [row(account_name="TFSA")])
        self.assertEqual(self.names(), ["TFSA"])

    def test_remaining_subtracts_contributions(self):
        self.add_room(200)
        load(self.conn, [row("150")])
        self.assertEqual(self.status(), [(200, 150, 50)])

        load(self.conn, [row("150"), row("100", day=date(2026, 6, 1))])
        self.assertEqual(self.status(), [(200, 250, -50)])

    def test_year_without_room_is_visible(self):
        load(self.conn, [row("150")])

        self.assertEqual(self.status(), [(None, 150, None)])

    def test_changed_date_stops(self):
        load(self.conn, [row(), row("50", day=date(2026, 5, 10))])
        before = self.stored()
        (bad_id,) = self.conn.execute(
            "SELECT id FROM registered_contributions WHERE amount = 50"
        ).fetchone()

        with self.assertRaisesRegex(RuntimeError, rf"id {bad_id}\b"):
            load(self.conn, [row(), row("50", day=date(2026, 5, 11))])

        self.assertEqual(self.stored(), before)

    def test_older_file_stops(self):
        load(self.conn, [row(), row("50", day=date(2026, 6, 1))])

        with self.assertRaisesRegex(RuntimeError, "2026-06-01"):
            load(self.conn, [row()])

    def test_empty_file_stops(self):
        with self.assertRaisesRegex(RuntimeError, "no contributions"):
            load(self.conn, [])


if __name__ == "__main__":
    unittest.main()
