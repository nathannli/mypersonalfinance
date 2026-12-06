"""Add the `finance` categorization subcategories and correct expense types.

Four new subcategories, chosen from the transaction review:

- 37 `Shopping / Computers`  — PC parts (54% of the old Electronics bucket)
- 38 `Shopping / Amazon`     — every Amazon/AMZN descriptor, instead of six homes
- 39 `Misc / Cash`           — ATM withdrawals, whose purpose is unknowable
- 40 `Food / Coffee & Snacks` — high-frequency, low-value drink/snack purchases

Four `expense_type` corrections. `Personal Care` was marked fixed in all four
of its subcategories and `Transit` was fixed too, which overstated fixed
spending by the whole Personal Care category:

- 5 `Transit`, 22 `Health`, 23 `Hygiene`, 24 `Learning` -> `variable`

No row is renamed, deleted, or moved, and `parents_finance` is not touched.
The migration adds taxonomy rows and flips four `expense_type_id` values; every
expense row is preserved exactly, which is asserted before and after.

Take the backup first (outside the repository; statement data is private):

    pg_dump --no-owner "$POSTGRES_CONNECTION_STRING/finance" \\
      > /tmp/finance-before-categorization.sql

Usage:
    uv run --frozen python scripts/one-time/migrate_finance_categorization.py --dry-run
    uv run --frozen python scripts/one-time/migrate_finance_categorization.py
"""

from __future__ import annotations

import argparse
import sys

import psycopg

from config import Config

DATABASE = "finance"
VARIABLE_ID = 1
FIXED_ID = 2

# (id, subcategory, category, expense type)
NEW_SUBCATEGORIES = (
    (37, "Computers", "Shopping", "variable"),
    (38, "Amazon", "Shopping", "variable"),
    (39, "Cash", "Misc", "variable"),
    (40, "Coffee & Snacks", "Food", "variable"),
)

# (id, name, expected type before the fix)
EXPENSE_TYPE_FIXES = (
    (5, "Transit", "fixed"),
    (22, "Health", "fixed"),
    (23, "Hygiene", "fixed"),
    (24, "Learning", "fixed"),
)

EXPECTED_BEFORE_ROWS = 36
EXPECTED_AFTER_ROWS = 40


def subcategory_state(cur: psycopg.Cursor) -> dict[int, tuple[str, str, str]]:
    """id -> (subcategory, category, expense type) for every live row."""

    cur.execute(
        "select s.id, s.name, c.name, et.type from subcategories s "
        "join categories c on c.id = s.category_id "
        "join expense_type et on et.id = s.expense_type_id order by s.id"
    )
    return {row[0]: (row[1], row[2], row[3]) for row in cur.fetchall()}


def expense_snapshot(cur: psycopg.Cursor) -> tuple[tuple, tuple[int, int, object]]:
    """Total and per-subcategory expense counts and costs.

    The migration changes no expense row, so both must be identical before and
    after. The per-subcategory shape is what would catch an accidental cascade.
    """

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
    # Explicit transaction, never autocommit: every precondition and
    # postcondition is checked inside it, and `with conn` is the only commit.
    with conn, conn.cursor() as cur:
        before = subcategory_state(cur)

        new_rows_applied = all(
            before.get(row_id) == (name, category, "variable")
            for row_id, name, category, _ in NEW_SUBCATEGORIES
        )
        fixes_applied = all(
            before.get(row_id, (None, None, None))[2] == "variable"
            for row_id, _name, _expected in EXPENSE_TYPE_FIXES
        )
        # A half-applied migration must not be mistaken for a complete one.
        expected_ids = list(range(1, EXPECTED_AFTER_ROWS + 1))
        if new_rows_applied and fixes_applied and sorted(before) == expected_ids:
            print(f"already applied: {len(before)} subcategories, all four fixes")
            print("nothing written")
            return 0

        # Precondition: the taxonomy is the size the review was written against.
        if sorted(before) != list(range(1, EXPECTED_BEFORE_ROWS + 1)):
            sys.exit(
                f"expected subcategory ids 1..{EXPECTED_BEFORE_ROWS}, "
                f"found {sorted(before)}; re-take the review and backup, aborting"
            )

        # Precondition: every new id and name is free.
        for row_id, name, category, _ in NEW_SUBCATEGORIES:
            if row_id in before:
                sys.exit(f"id {row_id} already exists as {before[row_id]}; aborting")
            taken = [
                entry for entry in before.values() if entry[:2] == (name, category)
            ]
            if taken:
                sys.exit(
                    f"{category} / {name} already exists as id "
                    f"{[k for k, v in before.items() if v in taken]}; aborting"
                )

        # Precondition: the four fixes are still in the state the review saw.
        for row_id, name, expected_type in EXPENSE_TYPE_FIXES:
            found = before.get(row_id)
            if found is None:
                sys.exit(f"subcategory id {row_id} ({name}) is missing; aborting")
            if found[0] != name:
                sys.exit(f"id {row_id} is {found[0]!r}, expected {name!r}; aborting")
            if found[2] != expected_type:
                sys.exit(
                    f"{name} is {found[2]!r}, expected {expected_type!r}; "
                    "already partially migrated, aborting"
                )

        # Precondition: the parent categories and the two expense types exist.
        cur.execute(
            "select name from categories where name in ('Food', 'Misc', 'Shopping')"
        )
        if len(cur.fetchall()) != 3:
            sys.exit("Food / Misc / Shopping category rows are missing; aborting")
        cur.execute("select id, type from expense_type order by id")
        if cur.fetchall() != [(VARIABLE_ID, "variable"), (FIXED_ID, "fixed")]:
            sys.exit("expense_type is not (1,variable),(2,fixed); aborting")

        before_expenses = expense_snapshot(cur)
        print(f"subcategories: {len(before)} rows, ids 1..{EXPECTED_BEFORE_ROWS}")
        print(f"expenses: {before_expenses[0][0]} rows, cost {before_expenses[0][1]}")

        for row_id, name, category, _ in NEW_SUBCATEGORIES:
            cur.execute(
                "insert into subcategories (id, name, category_id, expense_type_id) "
                "select %s, %s, c.id, %s from categories c where c.name = %s",
                (row_id, name, VARIABLE_ID, category),
            )
            if cur.rowcount != 1:
                sys.exit(
                    f"insert of {category} / {name} affected {cur.rowcount} rows; aborting"
                )

        for row_id, name, _ in EXPENSE_TYPE_FIXES:
            cur.execute(
                "update subcategories set expense_type_id = %s where id = %s",
                (VARIABLE_ID, row_id),
            )
            if cur.rowcount != 1:
                sys.exit(f"update of {name} affected {cur.rowcount} rows; aborting")

        cur.execute(
            "select setval(pg_get_serial_sequence('subcategories', 'id'), "
            "(select max(id) from subcategories))"
        )

        # Postconditions, verified inside the same transaction.
        after = subcategory_state(cur)
        after_expenses = expense_snapshot(cur)

        expected_new = {
            row_id: (name, category, "variable")
            for row_id, name, category, _ in NEW_SUBCATEGORIES
        }
        actual_new = {row_id: after.get(row_id) for row_id in expected_new}
        if actual_new != expected_new:
            sys.exit(
                f"new subcategories are {actual_new}, expected {expected_new}; rolled back"
            )
        if sorted(after) != list(range(1, EXPECTED_AFTER_ROWS + 1)):
            sys.exit(f"ids after migration are {sorted(after)}; rolled back")
        for row_id, name, _ in EXPENSE_TYPE_FIXES:
            if after[row_id][2] != "variable":
                sys.exit(f"{name} is still {after[row_id][2]!r}; rolled back")
        if after_expenses != before_expenses:
            sys.exit("an expense row changed; rolled back")

        print(f"subcategories {len(before)} -> {len(after)}")
        for row_id, name, category, _ in NEW_SUBCATEGORIES:
            print(f"  + {row_id:>2}  {category} / {name}  (variable)")
        for row_id, name, _ in EXPENSE_TYPE_FIXES:
            print(f"  ~ {row_id:>2}  {name}: fixed -> variable")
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
