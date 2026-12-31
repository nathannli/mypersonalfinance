import csv
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

from services.registered_contributions import (
    Contribution,
    DisplayedTotal,
    parse_export,
    reconcile,
    tax_year,
)

COLUMNS = (
    "effective_date,effective_time,settlement_date,account_id,account_name,"
    "account_type,activity_type,activity_sub_type,description,direction,symbol,"
    "name,currency,quantity,unit_price,commission,net_cash_amount"
).split(",")


def movement(amount, **overrides):
    return {
        "effective_date": "2026-05-01",
        "account_id": "ACCT1",
        "account_type": "TFSA",
        "activity_type": "MoneyMovement",
        "activity_sub_type": "EFT",
        "currency": "CAD",
        "net_cash_amount": amount,
        **overrides,
    }


def contribution(amount, *, plan="TFSA", day=date(2026, 5, 1), seq=1):
    return Contribution(day, plan, "ACCT1", 2026, Decimal(amount), seq)


def total(amount, year=2026):
    return DisplayedTotal(Decimal(amount), date(year, 1, 1), date(year, 12, 31))


class TestTaxYear(unittest.TestCase):
    def test_tax_year_follows_plan_rules(self):
        for plan, day, year in (
            ("TFSA", date(2026, 1, 1), 2026),
            ("RRSP", date(2025, 1, 20), 2024),
            ("RRSP", date(2026, 3, 2), 2025),  # Mar 1, 2026 is a Sunday
            ("RRSP", date(2026, 3, 3), 2026),
            ("RRSP", date(2027, 3, 1), 2026),
            ("RRSP", date(2028, 2, 29), 2027),  # leap year: 60th day
            ("RRSP", date(2028, 3, 1), 2028),
        ):
            with self.subTest(plan=plan, day=day):
                self.assertEqual(tax_year(plan, day), year)


class TestParseExport(unittest.TestCase):
    def parse(self, *rows, columns=COLUMNS):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "export.csv"
            with path.open("w", newline="", encoding="utf-8-sig") as output:
                writer = csv.DictWriter(output, columns, extrasaction="ignore")
                writer.writeheader()
                writer.writerows(rows)
            return parse_export(path)

    def test_closed_and_open_accounts_count(self):
        rows = self.parse(
            movement("100", account_name="Automated Investing TFSA"),
            movement("50", account_id="ACCT2"),
        )

        self.assertEqual(
            rows,
            [
                Contribution(
                    date(2026, 5, 1),
                    "TFSA",
                    "ACCT1",
                    2026,
                    Decimal("100"),
                    1,
                    "Automated Investing TFSA",
                ),
                Contribution(
                    date(2026, 5, 1), "TFSA", "ACCT2", 2026, Decimal("50"), 1, None
                ),
            ],
        )

    def test_internal_move_is_ignored(self):
        rows = self.parse(
            movement("-70", activity_sub_type="TRANSFER_TF"),
            movement("70", activity_sub_type="TRANSFER_TF"),
        )

        self.assertEqual(rows, [])

    def test_withdrawal_is_ignored(self):
        self.assertEqual(self.parse(movement("-25")), [])

    def test_same_day_twins_get_seq(self):
        rows = self.parse(movement("100"), movement("100.00"))

        self.assertEqual([row.seq for row in rows], [1, 2])

    def test_other_accounts_and_trades_are_ignored(self):
        rows = self.parse(
            movement("100", account_type="RESP"),
            movement("100", activity_type="Trade", activity_sub_type="SELL"),
        )

        self.assertEqual(rows, [])

    def test_fhsa_keeps_history_and_uses_calendar_years(self):
        rows = self.parse(
            movement("100", account_type="FHSA", effective_date="2025-12-31"),
            movement("50", account_type="FHSA", effective_date="2026-01-01"),
        )

        self.assertEqual([row.tax_year for row in rows], [2025, 2026])
        self.assertEqual(reconcile(rows, {"FHSA": total("50")}), rows[:1])

    def test_rows_before_first_tax_year_are_dropped(self):
        with self.assertLogs("services.registered_contributions", "WARNING") as logs:
            self.assertEqual(
                self.parse(movement("100", effective_date="2025-12-30")), []
            )
        self.assertIn(
            "1 contribution(s) belong to tax years before 2026", logs.output[0]
        )
        self.assertIn("2025: 1", logs.output[0])

    def test_early_rrsp_counts_for_previous_year_and_warns(self):
        with self.assertLogs("services.registered_contributions", "WARNING") as logs:
            rows = self.parse(
                movement("100", account_type="RRSP", effective_date="2026-01-15"),
                movement("200", effective_date="2026-05-01"),
            )
        self.assertEqual(len(rows), 1)
        self.assertIn(
            "1 contribution(s) belong to tax years before 2026", logs.output[0]
        )
        self.assertIn("2025: 1", logs.output[0])

    def test_unknown_movement_stops(self):
        with self.assertRaisesRegex(RuntimeError, "WIRE"):
            self.parse(movement("100", activity_sub_type="WIRE"))

    def test_non_cad_stops(self):
        with self.assertRaisesRegex(RuntimeError, "USD"):
            self.parse(movement("100", currency="USD"))

    def test_missing_column_stops(self):
        columns = [name for name in COLUMNS if name != "net_cash_amount"]

        with self.assertRaisesRegex(RuntimeError, "net_cash_amount"):
            self.parse(movement("100"), columns=columns)

    def test_unreadable_amount_stops(self):
        for amount in ("", "NaN", "abc"):
            with (
                self.subTest(amount=amount),
                self.assertRaisesRegex(RuntimeError, "2026-05-01"),
            ):
                self.parse(movement(amount))


class TestReconcile(unittest.TestCase):
    def test_exact_match_returns_no_unverified_rows(self):
        rows = [contribution("100"), contribution("50")]

        self.assertEqual(reconcile(rows, {"TFSA": total("150")}), [])

    def test_mismatch_names_plan_and_both_sums(self):
        with self.assertRaisesRegex(RuntimeError, r"TFSA.*150\b.*149\.99"):
            reconcile([contribution("150")], {"TFSA": total("149.99")})

    def test_rows_outside_window_are_returned(self):
        row = contribution("100")

        self.assertEqual(reconcile([row], {"TFSA": total("0", 2027)}), [row])

    def test_missing_plan_total_stops(self):
        with self.assertRaisesRegex(RuntimeError, "RRSP"):
            reconcile([contribution("100", plan="RRSP")], {"TFSA": total("0")})


if __name__ == "__main__":
    unittest.main()
