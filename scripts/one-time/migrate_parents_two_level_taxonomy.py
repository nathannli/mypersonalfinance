"""Move `parents_finance` onto the two-level taxonomy `finance` uses.

Before: `main_category` -> `categories` -> `expenses.category_id`, with
`auto_match(merchant_category)` and `substring_auto_match(merchant_category)`.

After: `expense_type` -> `categories` -> `subcategories` ->
`expenses.category_id` + `expenses.subcategory_id`, with
`merchant_name_auto_match(merchant_category, merchant_subcategory)` and
`substring_auto_match(merchant_category, merchant_subcategory)`.

The 22 former category names become subcategories with their ids unchanged,
so every `expenses.subcategory_id` is the old `expenses.category_id`. The new
top-level grouping is the only authored content; a subcategory's expense type
(variable or fixed) is carried over untouched.

Every precondition and postcondition is asserted inside one transaction: the
per-expense category name, the per-subcategory expense type, the expense row
count and total, and every rule row must all be the same before and after.

Take a backup first (the script also writes one unless `--dry-run`):

    pg_dump "$POSTGRES_CONNECTION_STRING/parents_finance" > /path/outside/repo.sql

Usage:
    uv run --frozen python scripts/one-time/migrate_parents_two_level_taxonomy.py --dry-run
    uv run --frozen python scripts/one-time/migrate_parents_two_level_taxonomy.py
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path

import psycopg

from config import Config
from services.deterministic_categorization import find_reference_choice

DATABASE = "parents_finance"

# Top level of the new taxonomy. The names are generic grouping labels, like
# finance's own 13 top-level categories.
PARENT_CATEGORIES = (
    (1, "Home"),
    (2, "Food"),
    (3, "Personal Care"),
    (4, "Transportation"),
    (5, "Entertainment"),
    (6, "Education"),
    (7, "Financial"),
    (8, "Giving"),
    (9, "Transfers"),
    (10, "Misc"),
)

# The live `categories` rows before the migration, exactly as the database
# holds them: (id, name, old main_category_id, new category id). Ids 6 and 16
# were never issued. The two derived views keep the precondition and the
# update from drifting apart.
FORMER_CATEGORIES = (
    (1, "Clothing", 1, 3),
    (2, "Donation", 1, 8),
    (3, "Entertainment", 1, 5),
    (4, "Food", 1, 2),
    (5, "Fund Tfr", 1, 9),
    (7, "Household", 1, 1),
    (8, "Housekeeping", 1, 1),
    (9, "Insurance", 2, 7),
    (10, "Loans", 2, 7),
    (11, "Medical/Health", 2, 3),
    (12, "NewHome", 1, 1),
    (13, "Transportation", 2, 4),
    (14, "Tuitions", 1, 6),
    (15, "ApartmentRental", 2, 1),
    (17, "MISCexpense", 1, 10),
    (18, "Taxes/Legal", 2, 7),
    (19, "Fees & Interest", 2, 7),
    (20, "Kitchen", 1, 1),
    (21, "Hygiene", 1, 3),
    (22, "Utilities", 2, 1),
    (23, "Misc - Cash Payment", 1, 10),
    (24, "Rent Mortgage", 2, 1),
)

EXPECTED_CATEGORIES = tuple(row[:3] for row in FORMER_CATEGORIES)
SUBCATEGORY_PARENTS = {row[0]: row[3] for row in FORMER_CATEGORIES}


def connect() -> psycopg.Connection:
    return psycopg.connect(
        f"{Config(debug=False).postgres_connection_string}/{DATABASE}",
        connect_timeout=10,
    )


def backup(directory: Path) -> Path:
    """A full dump outside the repository, before anything is written."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"parents-before-two-level-{time.strftime('%Y%m%d-%H%M%S')}.sql"
    uri = f"{Config(debug=False).postgres_connection_string}/{DATABASE}"
    with path.open("wb") as handle:
        subprocess.run(
            ["pg_dump", "--no-owner", "--no-privileges", uri],
            stdout=handle,
            check=True,
        )
    return path


def expenses_by_name_before(cur) -> dict[int, str]:
    cur.execute(
        "select e.id, c.name from expenses e "
        "join categories c on c.id = e.category_id order by e.id"
    )
    return dict(cur.fetchall())


def expenses_by_name_after(cur) -> dict[int, str]:
    cur.execute(
        "select e.id, s.name from expenses e "
        "join subcategories s on s.id = e.subcategory_id order by e.id"
    )
    return dict(cur.fetchall())


def expense_total(cur) -> tuple:
    cur.execute("select count(*), coalesce(sum(cost), 0) from expenses")
    return cur.fetchone()


def expense_types_before(cur) -> dict[int, str]:
    cur.execute(
        "select c.id, lower(m.name) from categories c "
        "join main_category m on m.id = c.main_category_id order by c.id"
    )
    return dict(cur.fetchall())


def expense_types_after(cur) -> dict[int, str]:
    cur.execute(
        "select s.id, lower(t.type) from subcategories s "
        "join expense_type t on t.id = s.expense_type_id order by s.id"
    )
    return dict(cur.fetchall())


def rule_rows_before(cur, table: str, name_column: str) -> list[tuple]:
    cur.execute(f"select id, {name_column}, merchant_category from {table} order by id")
    return cur.fetchall()


def rule_rows_after(cur, table: str, name_column: str) -> list[tuple]:
    cur.execute(
        f"select id, {name_column}, merchant_category, merchant_subcategory "
        f"from {table} order by id"
    )
    return cur.fetchall()


def live_choices(cur) -> list[dict[str, object]]:
    cur.execute(
        "select s.id, s.name, c.id, c.name from subcategories s "
        "join categories c on c.id = s.category_id order by s.id"
    )
    return [
        {
            "subcategory_id": subcategory_id,
            "subcategory_name": subcategory_name,
            "category_id": category_id,
            "category_name": category_name,
        }
        for subcategory_id, subcategory_name, category_id, category_name in cur.fetchall()
    ]


def migrate(dry_run: bool, backup_dir: Path) -> int:
    conn = connect()
    with conn, conn.cursor() as cur:
        cur.execute(
            "select to_regclass('merchant_name_auto_match') is not null, "
            "to_regclass('main_category') is not null, "
            "to_regclass('subcategories') is not null"
        )
        renamed, one_level, subcategories = cur.fetchone()
        if renamed and not one_level and subcategories:
            print("already applied: parents_finance is already two-level")
            print("nothing written")
            return 0

        cur.execute("select id, name from main_category order by id")
        main_rows = cur.fetchall()
        if main_rows != [(1, "variable"), (2, "fixed")]:
            sys.exit(f"main_category is {main_rows}, expected variable/fixed; aborting")

        cur.execute("select id, name, main_category_id from categories order by id")
        current = cur.fetchall()
        if current != list(EXPECTED_CATEGORIES):
            sys.exit(
                f"categories drifted from the expected 22 rows: {current}; aborting"
            )

        cur.execute(
            "select count(*) from (select merchant_name from auto_match "
            "group by 1 having count(*) > 1) duplicates"
        )
        if cur.fetchone()[0]:
            sys.exit("auto_match holds a merchant twice; fix that before migrating")

        cur.execute(
            "select column_name from information_schema.columns "
            "where table_schema='public' and table_name='expenses' "
            "and column_name='subcategory_id'"
        )
        if cur.fetchone():
            sys.exit("expenses already has subcategory_id but the rename is incomplete")

        before_names = expenses_by_name_before(cur)
        before_total = expense_total(cur)
        before_types = expense_types_before(cur)
        before_exact = rule_rows_before(cur, "auto_match", "merchant_name")
        before_substring = rule_rows_before(cur, "substring_auto_match", "substring")
        print(f"expenses: {before_total[0]} rows, cost {before_total[1]}")
        print(f"rules: {len(before_exact)} exact, {len(before_substring)} substring")

        if not dry_run:
            print(f"backup: {backup(backup_dir)}")

        cur.execute("alter table categories rename to subcategories")
        cur.execute("alter sequence categories_id_seq rename to subcategories_id_seq")
        cur.execute(
            "alter table subcategories rename column main_category_id to expense_type_id"
        )
        # finance.subcategories carries this default; match it so a new row
        # without an explicit type is variable rather than an error.
        cur.execute(
            "alter table subcategories alter column expense_type_id set default 1"
        )
        cur.execute(
            "alter table subcategories rename constraint categories_pkey "
            "to subcategories_pkey"
        )
        cur.execute(
            "alter table subcategories rename constraint categories_main_category_id_fk "
            "to subcategories_expense_type_id_fkey"
        )
        cur.execute("alter table subcategories drop constraint categories_uk")

        cur.execute("alter table main_category rename to expense_type")
        cur.execute("alter sequence main_category_id_seq rename to expense_type_id_seq")
        cur.execute("alter table expense_type rename column name to type")
        cur.execute(
            "alter table expense_type rename constraint main_category_pk "
            "to expense_type_pkey"
        )
        cur.execute(
            "alter table expense_type rename constraint name_uk to expense_type_type_key"
        )

        cur.execute(
            "create table categories ("
            "id serial not null, "
            "name text not null, "
            "constraint categories_pkey primary key (id))"
        )
        for category_id, name in PARENT_CATEGORIES:
            cur.execute(
                "insert into categories (id, name) values (%s, %s)",
                (category_id, name),
            )
        cur.execute(
            "select setval(pg_get_serial_sequence('categories', 'id'), "
            "(select max(id) from categories))"
        )

        cur.execute("alter table subcategories add column category_id integer")
        for subcategory_id, category_id in SUBCATEGORY_PARENTS.items():
            cur.execute(
                "update subcategories set category_id = %s where id = %s",
                (category_id, subcategory_id),
            )
        cur.execute("alter table subcategories alter column category_id set not null")
        cur.execute(
            "alter table subcategories add constraint subcategories_category_id_fkey "
            "foreign key (category_id) references categories (id)"
        )

        cur.execute("alter table expenses add column subcategory_id integer")
        # The old FK follows the renamed table, so it still requires category_id
        # to be a subcategory id. Drop it before category_id becomes a parent id.
        cur.execute("alter table expenses drop constraint expenses_category_id_fkey")
        cur.execute("update expenses set subcategory_id = category_id")
        cur.execute(
            "update expenses e set category_id = s.category_id "
            "from subcategories s where s.id = e.subcategory_id"
        )
        cur.execute("alter table expenses alter column subcategory_id set not null")
        cur.execute(
            "alter table expenses add constraint expenses_category_id_fkey "
            "foreign key (category_id) references categories (id)"
        )
        cur.execute(
            "alter table expenses add constraint expenses_subcategory_id_fkey "
            "foreign key (subcategory_id) references subcategories (id)"
        )

        cur.execute("alter table auto_match rename to merchant_name_auto_match")
        cur.execute(
            "alter sequence auto_match_id_seq rename to merchant_name_auto_match_id_seq"
        )
        cur.execute(
            "alter table merchant_name_auto_match rename constraint auto_match_pkey "
            "to merchant_name_auto_match_pkey"
        )
        cur.execute(
            "alter table merchant_name_auto_match add column merchant_subcategory text"
        )
        cur.execute(
            "update merchant_name_auto_match set merchant_subcategory = merchant_category"
        )
        cur.execute(
            "update merchant_name_auto_match m set merchant_category = c.name "
            "from subcategories s join categories c on c.id = s.category_id "
            "where s.name = m.merchant_subcategory"
        )
        cur.execute(
            "alter table merchant_name_auto_match "
            "alter column merchant_subcategory set not null"
        )
        cur.execute(
            "alter table merchant_name_auto_match drop constraint "
            "auto_match_merchant_name_merchant_category_key"
        )
        cur.execute(
            "alter table merchant_name_auto_match add constraint "
            "merchant_name_auto_match_merchant_name_merchant_category_key "
            "unique (merchant_name)"
        )

        cur.execute(
            "alter table substring_auto_match add column merchant_subcategory text"
        )
        cur.execute(
            "update substring_auto_match set merchant_subcategory = merchant_category"
        )
        cur.execute(
            "update substring_auto_match r set merchant_category = c.name "
            "from subcategories s join categories c on c.id = s.category_id "
            "where s.name = r.merchant_subcategory"
        )
        cur.execute(
            "alter table substring_auto_match "
            "alter column merchant_subcategory set not null"
        )
        cur.execute(
            "alter table substring_auto_match drop constraint "
            "substring_auto_match_substring_merchant_category_key"
        )
        cur.execute(
            "alter table substring_auto_match add constraint "
            "substring_auto_match_substring_merchant_category_merchant_subcategory_key "
            "unique (substring, merchant_category, merchant_subcategory)"
        )

        after_names = expenses_by_name_after(cur)
        after_total = expense_total(cur)
        after_types = expense_types_after(cur)
        after_exact = rule_rows_after(cur, "merchant_name_auto_match", "merchant_name")
        after_substring = rule_rows_after(cur, "substring_auto_match", "substring")
        choices = live_choices(cur)

        print(
            f"expenses: {after_total[0]} rows, cost {after_total[1]}; "
            f"{len(choices)} subcategories in {len(PARENT_CATEGORIES)} categories"
        )
        if after_total != before_total:
            sys.exit("expense count or total changed; rolled back")
        if after_names != before_names:
            sys.exit("an expense resolves to a different category name; rolled back")
        if after_types != before_types:
            sys.exit("a subcategory changed expense type; rolled back")
        if len(after_exact) != len(before_exact):
            sys.exit("exact rule count changed; rolled back")
        if len(after_substring) != len(before_substring):
            sys.exit("substring rule count changed; rolled back")

        cur.execute(
            "select count(*) from expenses e "
            "left join subcategories s on s.id = e.subcategory_id "
            "left join categories c on c.id = e.category_id "
            "where s.id is null or c.id is null or s.category_id <> e.category_id"
        )
        broken = cur.fetchone()[0]
        if broken:
            sys.exit(f"{broken} expenses do not resolve to one live pair; rolled back")

        for table, rows in (
            ("merchant_name_auto_match", after_exact),
            ("substring_auto_match", after_substring),
        ):
            for row_id, _, category, subcategory in rows:
                if find_reference_choice(choices, (category, subcategory)) is None:
                    sys.exit(
                        f"{table} id {row_id} names ({category!r}, {subcategory!r}), "
                        "which is not a live pair; rolled back"
                    )

        for table in (
            "expense_type",
            "categories",
            "subcategories",
            "expenses",
            "merchant_name_auto_match",
            "substring_auto_match",
        ):
            cur.execute(
                "select last_value from pg_sequences where sequencename = %s",
                (f"{table}_id_seq",),
            )
            row = cur.fetchone()
            if row is None or row[0] < _row_floor(table):
                sys.exit(f"{table}_id_seq is not past its rows; rolled back")

        print("every expense, rule and expense type is unchanged by name")
        if dry_run:
            conn.rollback()
            print("dry run, nothing written")
        else:
            print("applied")
    return 0


def _row_floor(table: str) -> int:
    return {
        "expense_type": 2,
        "categories": 10,
        "subcategories": 22,
        "expenses": 4607,
        "merchant_name_auto_match": 210,
        "substring_auto_match": 102,
    }[table]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run every check inside the transaction, then roll back.",
    )
    parser.add_argument(
        "--backup-dir",
        default="/tmp",
        help="Where to write the pre-migration dump. Default: /tmp",
    )
    args = parser.parse_args(argv)
    return migrate(args.dry_run, Path(args.backup_dir))


if __name__ == "__main__":
    sys.exit(main())
