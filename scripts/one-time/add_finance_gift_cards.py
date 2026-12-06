"""Add `Shopping / Gift Cards` for the Amazon gift cards bought at groceries.

User direction 2026-12-05: every Longo's / Metro purchase whose amount is an
exact multiple of $50 is an Amazon gift card. A normal grocery receipt at those
stores never is. The 37 matching rows are reclassified by
`reclassify_finance_expenses.py`; this migration only creates the bucket.

No expense row is touched here, and `parents_finance` is not touched.

Take the backup first (outside the repository):

    pg_dump --no-owner "$POSTGRES_CONNECTION_STRING/finance" \\
      > /tmp/finance-before-gift-cards.sql

Usage:
    uv run --frozen python scripts/one-time/add_finance_gift_cards.py --dry-run
    uv run --frozen python scripts/one-time/add_finance_gift_cards.py
"""

from __future__ import annotations

import argparse
import sys

import psycopg

from config import Config

DATABASE = "finance"
VARIABLE_ID = 1
NEW_ID = 41
NEW_NAME = "Gift Cards"
NEW_CATEGORY = "Shopping"
EXPECTED_BEFORE = 40
EXPECTED_AFTER = 41


def subcategory_state(cur: psycopg.Cursor) -> dict[int, tuple[str, str, str]]:
    cur.execute(
        "select s.id, s.name, c.name, et.type from subcategories s "
        "join categories c on c.id = s.category_id "
        "join expense_type et on et.id = s.expense_type_id order by s.id"
    )
    return {row[0]: (row[1], row[2], row[3]) for row in cur.fetchall()}


def expense_snapshot(cur: psycopg.Cursor) -> tuple[tuple, tuple]:
    cur.execute("select count(*), coalesce(sum(cost), 0) from expenses")
    total = cur.fetchone()
    cur.execute(
        "select subcategory_id, count(*), coalesce(sum(cost), 0) "
        "from expenses group by 1 order by 1"
    )
    return total, tuple(cur.fetchall())


def migrate(dry_run: bool) -> int:
    conn = psycopg.connect(
        f"{Config(debug=False).postgres_connection_string}/{DATABASE}"
    )
    with conn, conn.cursor() as cur:
        before = subcategory_state(cur)

        if before.get(NEW_ID) == (NEW_NAME, NEW_CATEGORY, "variable") and sorted(
            before
        ) == list(range(1, EXPECTED_AFTER + 1)):
            print(f"already applied: {len(before)} subcategories")
            print("nothing written")
            return 0

        if sorted(before) != list(range(1, EXPECTED_BEFORE + 1)):
            sys.exit(
                f"expected subcategory ids 1..{EXPECTED_BEFORE}, "
                f"found {sorted(before)}; re-take the review and backup, aborting"
            )
        if NEW_ID in before:
            sys.exit(f"id {NEW_ID} already exists as {before[NEW_ID]}; aborting")
        if any(entry[:2] == (NEW_NAME, NEW_CATEGORY) for entry in before.values()):
            sys.exit(f"{NEW_CATEGORY} / {NEW_NAME} already exists; aborting")

        cur.execute("select id from categories where name = %s", (NEW_CATEGORY,))
        if cur.fetchone() is None:
            sys.exit(f"category {NEW_CATEGORY!r} is missing; aborting")

        before_expenses = expense_snapshot(cur)
        print(f"subcategories: {len(before)} rows, ids 1..{EXPECTED_BEFORE}")
        print(f"expenses: {before_expenses[0][0]} rows, cost {before_expenses[0][1]}")

        cur.execute(
            "insert into subcategories (id, name, category_id, expense_type_id) "
            "select %s, %s, c.id, %s from categories c where c.name = %s",
            (NEW_ID, NEW_NAME, VARIABLE_ID, NEW_CATEGORY),
        )
        if cur.rowcount != 1:
            sys.exit(f"insert affected {cur.rowcount} rows; aborting")
        cur.execute(
            "select setval(pg_get_serial_sequence('subcategories', 'id'), "
            "(select max(id) from subcategories))"
        )

        after = subcategory_state(cur)
        after_expenses = expense_snapshot(cur)
        if after.get(NEW_ID) != (NEW_NAME, NEW_CATEGORY, "variable"):
            sys.exit(f"new subcategory is {after.get(NEW_ID)}; rolled back")
        if sorted(after) != list(range(1, EXPECTED_AFTER + 1)):
            sys.exit(f"ids after migration are {sorted(after)}; rolled back")
        if after_expenses != before_expenses:
            sys.exit("an expense row changed; rolled back")

        print(f"subcategories {len(before)} -> {len(after)}")
        print(f"  + {NEW_ID:>2}  {NEW_CATEGORY} / {NEW_NAME}  (variable)")
        print(
            f"expenses unchanged: {after_expenses[0][0]} rows, cost {after_expenses[0][1]}"
        )

        if dry_run:
            conn.rollback()
            print("dry run, nothing written")
            return 0
        print("applied")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run every check inside the transaction, then roll back.",
    )
    args = parser.parse_args(argv)
    return migrate(args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
