"""Rename `Misc / Misc` to `Misc / Other` and drop the dead `Utilities / Hydro`.

`Hydro` has no expenses and no rules; it is the only subcategory the
categorization-health report flags as dead. `Misc / Misc` repeats its category
name, which makes name-only reporting ambiguous. The rename moves both exact
rules that target the pair and changes no expense row.

`parents_finance` is not touched. An expense snapshot is asserted identical
before and after, inside the same transaction.

Take the backup first (outside the repository; statement data is private):

    pg_dump --no-owner "$POSTGRES_CONNECTION_STRING/finance" \\
      > /tmp/finance-before-misc-rename.sql

Usage:
    uv run --frozen python scripts/one-time/rename_finance_misc_and_drop_hydro.py --dry-run
    uv run --frozen python scripts/one-time/rename_finance_misc_and_drop_hydro.py
"""

from __future__ import annotations

import argparse
import sys

import psycopg

from config import Config

DATABASE = "finance"
MISC_SUBCATEGORY_ID = 19
HYDRO_SUBCATEGORY_ID = 31
MISC_CATEGORY = "Misc"
OLD_SUBCATEGORY = "Misc"
NEW_SUBCATEGORY = "Other"
HYDRO_CATEGORY = "Utilities"
HYDRO_SUBCATEGORY = "Hydro"
EXPECTED_BEFORE_ROWS = 41
EXPECTED_AFTER_ROWS = 40
EXPECTED_MISC_RULES = (2, 0)  # exact, substring


def subcategory_state(cur: psycopg.Cursor) -> dict[int, tuple[str, str, str]]:
    """id -> (subcategory, category, expense type) for every live row."""

    cur.execute(
        "select s.id, s.name, c.name, et.type from subcategories s "
        "join categories c on c.id = s.category_id "
        "join expense_type et on et.id = s.expense_type_id order by s.id"
    )
    return {row[0]: (row[1], row[2], row[3]) for row in cur.fetchall()}


def expense_snapshot(cur: psycopg.Cursor) -> tuple[tuple, tuple]:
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


def rule_counts(cur: psycopg.Cursor, category: str, subcategory: str) -> tuple:
    """(exact, substring) rule counts targeting one pair."""

    counts = []
    for table in ("merchant_name_auto_match", "substring_auto_match"):
        cur.execute(
            f"select count(*) from {table} "
            "where merchant_category = %s and merchant_subcategory = %s",
            (category, subcategory),
        )
        counts.append(cur.fetchone()[0])
    return tuple(counts)


def migrate(dry_run: bool) -> int:
    conn = psycopg.connect(
        f"{Config(debug=False).postgres_connection_string}/{DATABASE}"
    )
    # Explicit transaction, never autocommit: every precondition and
    # postcondition is checked inside it, and `with conn` is the only commit.
    with conn, conn.cursor() as cur:
        before = subcategory_state(cur)

        if (
            before.get(MISC_SUBCATEGORY_ID)
            == (NEW_SUBCATEGORY, MISC_CATEGORY, "variable")
            and HYDRO_SUBCATEGORY_ID not in before
        ):
            print("already applied: Misc / Other is live and Hydro is gone")
            print("nothing written")
            return 0

        # Preconditions: both rows are in the state the review saw.
        if before.get(MISC_SUBCATEGORY_ID) != (
            OLD_SUBCATEGORY,
            MISC_CATEGORY,
            "variable",
        ):
            sys.exit(
                f"subcategory id {MISC_SUBCATEGORY_ID} is "
                f"{before.get(MISC_SUBCATEGORY_ID)!r}, expected Misc / Misc "
                "(variable); aborting"
            )
        if before.get(HYDRO_SUBCATEGORY_ID) != (
            HYDRO_SUBCATEGORY,
            HYDRO_CATEGORY,
            "fixed",
        ):
            sys.exit(
                f"subcategory id {HYDRO_SUBCATEGORY_ID} is "
                f"{before.get(HYDRO_SUBCATEGORY_ID)!r}, expected Utilities / "
                "Hydro (fixed); aborting"
            )
        if len(before) != EXPECTED_BEFORE_ROWS:
            sys.exit(
                f"expected {EXPECTED_BEFORE_ROWS} subcategories, found "
                f"{len(before)}; re-take the review and backup, aborting"
            )

        # Precondition: Hydro has nothing pointing at it.
        cur.execute(
            "select count(*) from expenses where subcategory_id = %s",
            (HYDRO_SUBCATEGORY_ID,),
        )
        if cur.fetchone()[0]:
            sys.exit("Hydro still has expense rows; refusing to delete it")
        if rule_counts(cur, HYDRO_CATEGORY, HYDRO_SUBCATEGORY) != (0, 0):
            sys.exit("Hydro still has rules; refusing to delete it")

        # Precondition: the Misc / Misc rules are exactly the two reviewed, and
        # the rename target does not already exist.
        if rule_counts(cur, MISC_CATEGORY, OLD_SUBCATEGORY) != EXPECTED_MISC_RULES:
            sys.exit(
                "Misc / Misc rules are "
                f"{rule_counts(cur, MISC_CATEGORY, OLD_SUBCATEGORY)}, expected "
                f"{EXPECTED_MISC_RULES}; aborting"
            )
        if rule_counts(cur, MISC_CATEGORY, NEW_SUBCATEGORY) != (0, 0):
            sys.exit("Misc / Other rules already exist; aborting")
        if any(
            entry[:2] == (NEW_SUBCATEGORY, MISC_CATEGORY) for entry in before.values()
        ):
            sys.exit(f"Misc / {NEW_SUBCATEGORY} already exists; aborting")

        before_expenses = expense_snapshot(cur)
        print(f"subcategories: {len(before)} rows")
        print(f"expenses: {before_expenses[0][0]} rows, cost {before_expenses[0][1]}")
        print(f"Misc / Misc rules: {rule_counts(cur, MISC_CATEGORY, OLD_SUBCATEGORY)}")

        cur.execute(
            "update subcategories set name = %s where id = %s",
            (NEW_SUBCATEGORY, MISC_SUBCATEGORY_ID),
        )
        if cur.rowcount != 1:
            sys.exit(
                f"rename of id {MISC_SUBCATEGORY_ID} affected "
                f"{cur.rowcount} rows; aborting"
            )

        moved = []
        for table in ("merchant_name_auto_match", "substring_auto_match"):
            cur.execute(
                f"update {table} set merchant_subcategory = %s "
                "where merchant_category = %s and merchant_subcategory = %s",
                (NEW_SUBCATEGORY, MISC_CATEGORY, OLD_SUBCATEGORY),
            )
            moved.append(cur.rowcount)
        if tuple(moved) != EXPECTED_MISC_RULES:
            sys.exit(
                f"rule rename moved {tuple(moved)} rows, expected "
                f"{EXPECTED_MISC_RULES}; rolled back"
            )

        cur.execute("delete from subcategories where id = %s", (HYDRO_SUBCATEGORY_ID,))
        if cur.rowcount != 1:
            sys.exit(f"delete of Hydro affected {cur.rowcount} rows; rolled back")

        # Postconditions, verified inside the same transaction.
        after = subcategory_state(cur)
        after_expenses = expense_snapshot(cur)

        if after.get(MISC_SUBCATEGORY_ID) != (
            NEW_SUBCATEGORY,
            MISC_CATEGORY,
            "variable",
        ):
            sys.exit(
                f"id {MISC_SUBCATEGORY_ID} is {after.get(MISC_SUBCATEGORY_ID)!r} "
                "after the rename; rolled back"
            )
        if HYDRO_SUBCATEGORY_ID in after:
            sys.exit("Hydro is still present; rolled back")
        if len(after) != EXPECTED_AFTER_ROWS:
            sys.exit(f"subcategory count is {len(after)}; rolled back")
        if rule_counts(cur, MISC_CATEGORY, OLD_SUBCATEGORY) != (0, 0):
            sys.exit("a Misc / Misc rule survived; rolled back")
        if rule_counts(cur, MISC_CATEGORY, NEW_SUBCATEGORY) != EXPECTED_MISC_RULES:
            sys.exit(
                "the Misc / Other rules do not match the expected count; rolled back"
            )
        if after_expenses != before_expenses:
            sys.exit("an expense row changed; rolled back")

        print(f"subcategories {len(before)} -> {len(after)}")
        print(f"  ~ {MISC_SUBCATEGORY_ID:>2}  Misc / Misc -> Misc / Other")
        print(f"  - {HYDRO_SUBCATEGORY_ID:>2}  Utilities / Hydro")
        print(f"  rules moved: exact {moved[0]}, substring {moved[1]}")
        print(
            f"expenses unchanged: {after_expenses[0][0]} rows, "
            f"cost {after_expenses[0][1]}"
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
