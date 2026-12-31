"""TFSA, RRSP and FHSA contributions from Wealthsimple's activity CSV export."""

import csv
import logging
from collections import Counter
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import NamedTuple

# TFSA and RRSP start with the first complete year. FHSA needs lifetime history.
FIRST_TAX_YEAR = 2026
PLANS = ("TFSA", "RRSP", "FHSA")
logger = logging.getLogger(__name__)
REQUIRED_COLUMNS = (
    "effective_date",
    "account_id",
    "account_type",
    "activity_type",
    "activity_sub_type",
    "currency",
    "net_cash_amount",
)


class Contribution(NamedTuple):
    date: date
    plan: str
    account: str
    tax_year: int
    amount: Decimal
    seq: int
    account_name: str | None = None


class DisplayedTotal(NamedTuple):
    amount: Decimal
    start: date
    end: date


def tax_year(plan: str, day: date) -> int:
    """RRSP deposits up to the 60th day of a year count for the year before."""
    if plan == "RRSP":
        deadline = date(day.year, 1, 1) + timedelta(days=59)
        if deadline.weekday() >= 5:
            deadline += timedelta(days=7 - deadline.weekday())
        if day <= deadline:
            return day.year - 1
    return day.year


def parse_export(path: Path) -> list[Contribution]:
    contributions = []
    seen: Counter[tuple] = Counter()
    skipped: Counter[int] = Counter()
    with path.open(newline="", encoding="utf-8-sig") as source:
        reader = csv.DictReader(source)
        missing = set(REQUIRED_COLUMNS) - set(reader.fieldnames or ())
        if missing:
            raise RuntimeError(
                f"Wealthsimple export is missing columns: {', '.join(sorted(missing))}"
            )
        for row in reader:
            plan = row["account_type"]
            sub_type = row["activity_sub_type"]
            if plan not in PLANS or row["activity_type"] != "MoneyMovement":
                continue
            # A move between the holder's own TFSAs.
            if sub_type == "TRANSFER_TF":
                continue
            try:
                day = date.fromisoformat(row["effective_date"])
                amount = Decimal(row["net_cash_amount"])
                if not amount.is_finite():
                    raise ValueError
            except (InvalidOperation, ValueError):
                raise RuntimeError(
                    f"Wealthsimple export has an unreadable {plan} {sub_type} row "
                    f"dated {row['effective_date']!r}"
                ) from None
            if amount < 0:
                continue
            if sub_type != "EFT" or row["currency"] != "CAD":
                raise RuntimeError(
                    f"Unknown {plan} money movement on {day}: "
                    f"{sub_type} in {row['currency']}"
                )
            year = tax_year(plan, day)
            if plan != "FHSA" and year < FIRST_TAX_YEAR:
                skipped[year] += 1
                continue
            key = (day, plan, row["account_id"], amount)
            seen[key] += 1
            account_name = (row.get("account_name") or "").strip() or None
            contributions.append(
                Contribution(
                    day,
                    plan,
                    row["account_id"],
                    year,
                    amount,
                    seen[key],
                    account_name,
                )
            )
    if skipped:
        logger.warning(
            "%d contribution(s) belong to tax years before %s and are not loaded: %s",
            sum(skipped.values()),
            FIRST_TAX_YEAR,
            ", ".join(f"{year}: {count}" for year, count in sorted(skipped.items())),
        )
    return contributions


def reconcile(
    rows: list[Contribution], totals: dict[str, DisplayedTotal]
) -> list[Contribution]:
    """Match each plan to Wealthsimple's total; return rows outside its window."""
    missing = {row.plan for row in rows} - set(totals)
    if missing:
        raise RuntimeError(
            f"No Wealthsimple contribution total for {', '.join(sorted(missing))}"
        )
    unverified = []
    for plan, total in totals.items():
        in_window = Decimal(0)
        for row in rows:
            if row.plan != plan:
                continue
            if total.start <= row.date <= total.end:
                in_window += row.amount
            else:
                unverified.append(row)
        if in_window != total.amount:
            raise RuntimeError(
                f"{plan} contributions do not match: export has {in_window}, "
                f"Wealthsimple shows {total.amount} for {total.start} to {total.end}"
            )
    return unverified
