"""Verify every live-schema claim about the two databases, labelled with its
database.

The spec asserted four things that live disagrees with, and a fifth shape it
never described at all. Every one of them was a claim no check covered. This
script exists so that cannot recur: every claim names the database it is
checked against, and a claim about `finance` is never answered from a
`parents_finance` connection.

The original claims were written to check the pipeline spec against live; that
spec was deleted in `267ee00`, so this script is now their record. F5b and
P13a-P13d cover the expense-source-account schema contract in both databases.

The `finance` row counts are dated floors, not exact numbers: rules and
expenses only grow, so an exact count failed on the first load after its
baseline (8a2d8a9). A count below its baseline still fails, which is the
wipe case worth catching.

The `detail` of every check carries the *observed* value. An earlier version
hardcoded the detail, so 77 passes printed the word "absent" beside them and
the run was green and uninformative. A check reporting a constant is a check
with no output.

Run from the repo root:  uv run --frozen python -m scripts.verify_spec_claims

The module form is required: run by path and `scripts/` rather than the repo
root lands on sys.path, so the `config` import fails.
"""

import pathlib
import subprocess

import psycopg

from config import Config
from scripts.rebuild_ddl_scratch import FINANCE_ONLY
from services.deterministic_categorization import find_reference_choice

CONF = Config(debug=False)
REPO = pathlib.Path(__file__).resolve().parent.parent

results: list[tuple[bool, str, str]] = []


def check(ok: bool, ident: str, detail: str) -> None:
    results.append((bool(ok), ident, detail))


def conn(db: str):
    return psycopg.connect(f"{CONF.postgres_connection_string}/{db}")


def q(db: str, sql: str, args: tuple = ()) -> list[tuple]:
    with conn(db) as c, c.cursor() as cur:
        cur.execute(sql, args)
        return cur.fetchall()


def scalar(db: str, sql: str, args: tuple = ()):
    rows = q(db, sql, args)
    return rows[0][0] if rows else None


def uniques(db: str, table: str) -> list[str]:
    return [
        d.replace("UNIQUE ", "")
        for (d,) in q(
            db,
            "select pg_get_constraintdef(oid) from pg_constraint "
            "where conrelid=%s::regclass and contype='u'",
            (table,),
        )
    ]


def predicate_text(expr: str | None) -> str:
    """Normalize an index predicate for comparison.

    PostgreSQL renders `WHERE source_account IS NOT NULL` as
    `(source_account IS NOT NULL)`, so compare the expression rather than its
    surrounding parentheses and whitespace.
    """
    return " ".join((expr or "").replace("(", " ").replace(")", " ").split())


def indexes(db: str, table: str) -> list[dict]:
    """Every index on `table` from pg_index/pg_class, with uniqueness,
    validity, ordered key columns and the partial-index predicate.

    This is deliberately not `uniques()`: a partial unique index is not a
    constraint and is invisible to pg_constraint.
    """
    rows = q(
        db,
        "select c.relname, i.indisunique, i.indisvalid, i.indisready, "
        "pg_get_expr(i.indpred, i.indrelid), "
        "array(select pg_get_indexdef(i.indexrelid, k::int, true) "
        "from generate_series(1, i.indnkeyatts::int) as k order by k), "
        "pg_get_indexdef(i.indexrelid) "
        "from pg_index i join pg_class c on c.oid = i.indexrelid "
        "where i.indrelid = %s::regclass order by c.relname",
        (table,),
    )
    return [
        {
            "name": name,
            "unique": unique,
            "valid": valid,
            "ready": ready,
            "predicate": predicate_text(predicate),
            "raw_predicate": predicate,
            "columns": list(columns),
            "definition": definition,
        }
        for name, unique, valid, ready, predicate, columns, definition in rows
    ]


def check_constraints(db: str, table: str) -> list[tuple[str, bool, str]]:
    return q(
        db,
        "select conname, convalidated, pg_get_constraintdef(oid) "
        "from pg_constraint where conrelid=%s::regclass and contype='c' "
        "order by conname",
        (table,),
    )


def cols(db: str, table: str) -> dict[str, tuple[str, str, str]]:
    return {
        n: (d, nl, dflt or "")
        for n, d, nl, dflt in q(
            db,
            "select column_name, data_type, is_nullable, column_default "
            "from information_schema.columns where table_name=%s",
            (table,),
        )
    }


def ddl_text(path: str) -> str:
    """A DDL file with `--` comment lines removed, so a check on seeded rows
    reads INSERTs rather than prose describing them."""
    text = (REPO / path).read_text(encoding="utf-8")
    return "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("--")
    )


def source_account_checks(db: str, ids: tuple[str, str, str, str]) -> None:
    """The expenses.source_account contract in one database.

    Index metadata is read from pg_index/pg_class, not pg_constraint: the old
    F5b used `uniques()`, which cannot see a partial unique index at all.
    """
    id_index, id_old, id_column, id_check = ids
    known_name = "expenses_date_merchant_cost_source_account_key"
    null_name = "expenses_date_merchant_cost_null_source_key"
    old_name = "expenses_date_merchant_cost_key"
    known_keys = ["date", "merchant", "cost", "source_account"]
    null_keys = ["date", "merchant", "cost"]

    by_name = {i["name"]: i for i in indexes(db, "expenses")}
    known = by_name.get(known_name)
    null_source = by_name.get(null_name)
    known_ok = (
        known is not None
        and known["unique"] is True
        and known["valid"] is True
        and known["columns"] == known_keys
        and known["predicate"] == "source_account IS NOT NULL"
    )
    null_ok = (
        null_source is not None
        and null_source["unique"] is True
        and null_source["valid"] is True
        and null_source["columns"] == null_keys
        and null_source["predicate"] == "source_account IS NULL"
    )
    check(
        known_ok and null_ok,
        f"{id_index} {db}.expenses known-source and NULL-source partial unique indexes",
        f"known={known}; null_source={null_source}",
    )

    global_unique = [
        i
        for i in by_name.values()
        if i["unique"] and i["columns"] == null_keys and not i["predicate"]
    ]
    old_constraint = q(
        db,
        "select conname, pg_get_constraintdef(oid) from pg_constraint "
        "where conrelid=%s::regclass and conname=%s",
        ("expenses", old_name),
    )
    check(
        not global_unique and old_name not in by_name and not old_constraint,
        f"{id_old} {db}.expenses old global UNIQUE (date, merchant, cost) is absent",
        f"global_unique={global_unique}, old_index={by_name.get(old_name)}, "
        f"old_constraint={old_constraint}",
    )

    column = cols(db, "expenses").get("source_account")
    check(
        column == ("text", "YES", ""),
        f"{id_column} {db}.expenses.source_account is nullable text with no default",
        f"got {column}",
    )

    all_checks = check_constraints(db, "expenses")
    nonblank = [
        c
        for c in all_checks
        if "source_account" in c[2]
        and "IS NULL" in c[2]
        and "source_account ~" in c[2]
        and "[^[:space:]]" in c[2]
    ]
    validated = [c for c in nonblank if c[1]]
    check(
        bool(validated),
        f"{id_check} {db}.expenses nonblank CHECK is present and validated",
        f"validated={validated}; all_checks={all_checks}",
    )


# ---------------------------------------------------------------- FINANCE
def finance() -> None:
    db = "finance"

    rows = q(db, "select id, name from categories order by id")
    check(len(rows) == 13, "F1a finance.categories row count = 13", f"got {len(rows)}")
    check(
        [r[0] for r in rows] == list(range(1, 14)),
        "F1b finance.categories ids 1..13, no gaps",
        f"got {[r[0] for r in rows]}",
    )
    coding = [r for r in rows if r[1] == "Coding"]
    check(
        coding == [(13, "Coding")],
        "F1c finance.categories id 13 is 'Coding'",
        f"got {coding}",
    )

    sub = q(
        db,
        "select id, name, category_id, expense_type_id from subcategories order by id",
    )
    check(
        len(sub) == 40,
        "F2a finance.subcategories row count = 40",
        f"got {len(sub)}",
    )
    expected_ids = [row_id for row_id in range(1, 42) if row_id != 31]
    check(
        [r[0] for r in sub] == expected_ids,
        "F2b finance.subcategories ids 1..41 with 31 retired",
        f"got {[r[0] for r in sub]}",
    )
    check(
        (19, "Other") in [(r[0], r[1]) for r in sub],
        "F2e finance.subcategories id 19 is 'Other'",
        f"got {[r[:2] for r in sub if r[0] == 19]}",
    )
    for sid, sname in ((34, "China2026"), (35, "Paris2026"), (36, "AI")):
        check(
            (sid, sname) in [(r[0], r[1]) for r in sub],
            f"F2c finance.subcategories id {sid} is {sname!r}",
            f"got {[r[:2] for r in sub if r[0] in (34, 35, 36)]}",
        )

    for sid, sname in (
        (37, "Computers"),
        (38, "Amazon"),
        (39, "Cash"),
        (40, "Coffee & Snacks"),
        (41, "Gift Cards"),
    ):
        check(
            (sid, sname) in [(r[0], r[1]) for r in sub],
            f"F2d finance.subcategories id {sid} is {sname!r}",
            f"got {[r[:2] for r in sub if r[0] in (37, 38, 39, 40, 41)]}",
        )

    et_col = cols(db, "subcategories").get("expense_type_id")
    check(
        et_col is not None and et_col[0] == "integer" and et_col[1] == "NO",
        "F3 finance.subcategories.expense_type_id is integer NOT NULL",
        f"got {et_col}",
    )

    et = q(db, "select id, type from expense_type order by id")
    check(
        et == [(1, "variable"), (2, "fixed")],
        "F4 finance.expense_type is (1,'variable'),(2,'fixed')",
        f"got {et}",
    )
    et_col = cols(db, "expense_type")
    check(
        et_col.get("type") == ("character varying", "NO", ""),
        "F4b finance.expense_type.type is character varying NOT NULL",
        f"got {et_col.get('type')}",
    )
    check(
        uniques(db, "expense_type") == ["(type)"],
        "F4c finance.expense_type has UNIQUE (type)",
        f"got {uniques(db, 'expense_type')}",
    )
    et_fk = q(
        db,
        "select conname, pg_get_constraintdef(oid) from pg_constraint "
        "where conrelid='subcategories'::regclass and contype='f' "
        "and pg_get_constraintdef(oid) like '%%expense_type%%'",
    )
    check(
        et_fk
        == [
            (
                "subcategories_expense_type_id_fk",
                "FOREIGN KEY (expense_type_id) REFERENCES expense_type(id)",
            )
        ],
        "F4d finance.subcategories FK expense_type_id -> expense_type(id)",
        f"got {et_fk}",
    )

    n_exp = scalar(db, "select count(*) from expenses")
    check(
        n_exp >= 3063,
        "F5 finance.expenses row count >= 3063 (2026-09-27 baseline)",
        f"got {n_exp}",
    )
    source_account_checks("finance", ("F5b", "F5c", "F5d", "F5e"))

    n_m = scalar(db, "select count(*) from merchant_name_auto_match")
    # Rules only grow: a floor keeps the wipe tripwire without failing on every
    # later categorization session, the treatment F5's expenses count already
    # got in 8a2d8a9. The baseline is the same 2026-09-27 DDL rebuild snapshot.
    check(
        n_m >= 164,
        "F6 finance.merchant_name_auto_match >= 164 (2026-09-27 baseline)",
        f"got {n_m}",
    )
    check(
        uniques(db, "merchant_name_auto_match") == ["(merchant_name)"],
        "F6b finance.merchant_name_auto_match UNIQUE is 1-column (T9)",
        f"got {uniques(db, 'merchant_name_auto_match')}",
    )

    n_s = scalar(db, "select count(*) from substring_auto_match")
    # Floor, not exact: rules grow, and 8a2d8a9 made the same change for F5.
    check(
        n_s >= 100,
        "F7 finance.substring_auto_match >= 100 (2026-09-27 baseline)",
        f"got {n_s}",
    )
    su = uniques(db, "substring_auto_match")
    check(
        su == ['("substring", merchant_category, merchant_subcategory)'],
        "F7b finance.substring_auto_match UNIQUE already covers all 3 columns",
        f"got {su}  <-- SPEC CLAIM WAS WRONG IF NOT THIS",
    )

    r78 = q(
        db,
        "select substring, merchant_category, merchant_subcategory "
        "from substring_auto_match where id=78",
    )
    check(
        r78 == [("paula's choice", "Personal Care", "Hygiene")],
        "F8 finance.substring_auto_match id 78 is the repaired pair (T10)",
        f"got {r78}",
    )

    hyg = q(
        db,
        "select s.id, s.name, c.name from subcategories s join categories c "
        "on c.id=s.category_id where s.name='Hygiene'",
    )
    check(
        hyg == [(23, "Hygiene", "Personal Care")],
        "F9 finance 'Hygiene' sits under 'Personal Care', not Shopping",
        f"got {hyg}",
    )

    e1001 = q(
        db,
        "select e.id, e.merchant, c.name, s.name from expenses e "
        "join categories c on c.id=e.category_id "
        "join subcategories s on s.id=e.subcategory_id where e.id=1001",
    )
    check(
        len(e1001) == 1 and e1001[0][2] == "Personal Care" and e1001[0][3] == "Hygiene",
        "F10 expense 1001 resolved to Personal Care / Hygiene",
        f"got {e1001}",
    )

    mism = scalar(
        db,
        "select count(*) from expenses e join subcategories s "
        "on s.id=e.subcategory_id where e.category_id <> s.category_id",
    )
    check(mism == 0, "F11 zero expenses with category_id disagreeing", f"got {mism}")

    dupe = q(
        db,
        "select merchant_name, count(*) from merchant_name_auto_match "
        "group by merchant_name having count(*)>1",
    )
    check(not dupe, "F12 zero merchants mapped to two categories", f"got {dupe}")

    orphan_m = q(
        db,
        "select count(*) from merchant_name_auto_match m where not exists ("
        "select 1 from subcategories s where s.name=m.merchant_subcategory and "
        "s.category_id=(select id from categories where name=m.merchant_category))",
    )
    check(orphan_m[0][0] == 0, "F13 zero orphan auto_match pairs", f"got {orphan_m}")

    orphan_s = q(
        db,
        "select substring, merchant_category, merchant_subcategory "
        "from substring_auto_match m where not exists ("
        "select 1 from subcategories s where s.name=m.merchant_subcategory and "
        "s.category_id=(select id from categories where name=m.merchant_category))",
    )
    check(
        not orphan_s,
        "F14 zero orphan substring rules (T10 repaired the last one)",
        f"got {orphan_s}",
    )

    pats = q(
        db,
        "select substring, merchant_category, merchant_subcategory from substring_auto_match",
    )
    merchants = [r[0] for r in q(db, "select distinct merchant from expenses")]
    multi = conflicts = 0
    for m in merchants:
        low = m.lower()
        hits = [(p, c, s) for p, c, s in pats if p in low]
        if len(hits) > 1:
            multi += 1
            if len({(c, s) for _, c, s in hits}) > 1:
                conflicts += 1
    check(multi == 72, "F15 72 merchants match >1 substring rule", f"got {multi}")
    check(conflicts == 0, "F15b 0 of them disagree on the answer", f"got {conflicts}")

    # committed DDL now carries the rows §I recorded as missing
    ddl_cat = ddl_text("ddl/finance/categories.sql")
    ddl_sub = ddl_text("ddl/finance/subcategories.sql")
    for name in (
        "Coding",
        "China2026",
        "Paris2026",
        "AI",
        "Computers",
        "Amazon",
        "Cash",
        "Coffee & Snacks",
        "Gift Cards",
    ):
        where = ddl_cat if name == "Coding" else ddl_sub
        check(
            f"'{name}'" in where,
            f"F16 committed DDL carries {name!r}",
            f"{name!r} is absent from the committed DDL",
        )
    check(
        "expense_type_id" in ddl_sub,
        "F16e committed subcategories.sql has expense_type_id",
        "expense_type_id is absent from the committed DDL",
    )
    check(
        "INSERT" in ddl_text("ddl/finance/expense_type.sql")
        if (REPO / "ddl/finance/expense_type.sql").exists()
        else True,
        "F16f ddl/finance/expense_type.sql (new in this branch)",
        "not yet created",
    )


# ----------------------------------------------------------- PARENTS_FINANCE
def parents() -> None:
    db = "parents_finance"

    n = scalar(db, "select count(*) from expenses")
    check(n >= 4607, "P1 parents.expenses >= 4607 (dated floor)", f"got {n}")

    pcols = cols(db, "expenses")
    check(
        pcols.get("comments") == ("text", "YES", ""),
        "P1b parents.expenses.comments is text nullable",
        f"got {pcols.get('comments')}",
    )
    pddl = ddl_text("ddl/parents_finance/expenses.sql")
    check(
        "comments" in pddl,
        "P1c committed parents expenses.sql carries comments",
        "comments is absent from the committed DDL",
    )

    source_account_checks("parents_finance", ("P13a", "P13b", "P13c", "P13d"))

    et = q(db, "select id, type from expense_type order by id")
    check(
        et == [(1, "variable"), (2, "fixed")],
        "P2 parents.expense_type is (1,'variable'),(2,'fixed') -- same as finance",
        f"got {et}",
    )
    check(
        "(type)" in uniques(db, "expense_type"),
        "P2b parents.expense_type UNIQUE (type)",
        f"got {uniques(db, 'expense_type')}",
    )

    cat = q(db, "select id, name from categories order by id")
    check(len(cat) == 10, "P3a parents.categories = 10 rows", f"got {len(cat)}")
    check(
        [r[0] for r in cat] == list(range(1, 11)),
        "P3b parents.categories ids 1..10, no gaps",
        f"got {[r[0] for r in cat]}",
    )

    sub = q(
        db,
        "select id, name, category_id, expense_type_id from subcategories order by id",
    )
    ids = [r[0] for r in sub]
    check(len(sub) == 31, "P3c parents.subcategories = 31 rows", f"got {len(sub)}")
    check(
        ids == [i for i in range(1, 36) if i not in (6, 15, 16, 20)],
        "P3d subcategory ids run 1..35 with exactly 6, 15, 16 and 20 missing",
        f"got {ids}",
    )
    dangling = scalar(
        db,
        "select count(*) from subcategories "
        "where category_id not in (select id from categories)",
    )
    check(
        dangling == 0,
        "P4 every subcategory names a live category",
        f"got {dangling}",
    )
    check(
        cols(db, "subcategories").get("category_id", ("", "YES"))[1] == "NO",
        "P4b parents.subcategories.category_id NOT NULL",
        f"got {cols(db, 'subcategories').get('category_id')}",
    )
    check(
        cols(db, "subcategories").get("expense_type_id", ("", "YES"))[1] == "NO",
        "P4c parents.subcategories.expense_type_id NOT NULL",
        f"got {cols(db, 'subcategories').get('expense_type_id')}",
    )
    foreign_keys = scalar(
        db,
        "select count(*) from pg_constraint where conrelid='subcategories'::regclass "
        "and contype='f'",
    )
    check(
        foreign_keys == 2,
        "P4d parents.subcategories has both foreign keys",
        f"got {foreign_keys}",
    )

    dangling = scalar(
        db,
        "select count(*) from expenses where category_id not in (select id from categories)",
    )
    check(dangling == 0, "P5 zero dangling expense category_id", f"got {dangling}")
    dangling = scalar(
        db,
        "select count(*) from expenses where subcategory_id not in "
        "(select id from subcategories)",
    )
    check(dangling == 0, "P5b zero dangling expense subcategory_id", f"got {dangling}")
    used = scalar(db, "select count(distinct subcategory_id) from expenses")
    check(used >= 30, "P6 >= 30 distinct subcategory_id in use", f"got {used}")

    names = {r[1] for r in sub}
    check(
        "Gifts/Donations" not in names,
        "P7 'Gifts/Donations' absent from live",
        f"got {sorted(names)}",
    )
    ddl = ddl_text("ddl/parents_finance/subcategories.sql")
    check(
        "Gifts/Donations" not in ddl,
        "P7b committed DDL no longer seeds 'Gifts/Donations'",
        "'Gifts/Donations' is still in the committed DDL",
    )
    expected = {
        1: "Clothing & Shoes",
        2: "Donations",
        3: "Events & Hobbies",
        4: "Groceries",
        5: "Money Transfers",
        7: "Repairs & Renovations",
        8: "Home Supplies & Tools",
        9: "Insurance",
        10: "Loan Payments",
        11: "Doctors & Clinics",
        12: "Home Purchase",
        13: "Fuel & Tolls",
        14: "Tuition & Fees",
        17: "Uncategorized",
        18: "Taxes & Legal",
        19: "Bank Fees & Interest",
        21: "Personal Items",
        22: "Utilities",
        23: "Cash & ATM",
        24: "Rent & Mortgage",
        25: "Restaurants & Cafes",
        26: "Property Tax & Condo Fees",
        27: "Natural & Integrative Care",
        28: "Pharmacy & Health Products",
        29: "Therapy & Fitness",
        30: "Dental & Vision",
        31: "Car Repairs & Fines",
        32: "Transit & Parking",
        33: "Auto Insurance",
        34: "House Insurance",
        35: "Life Insurance",
    }
    live = {r[0]: r[1] for r in sub}
    check(live == expected, "P8 the 31 names carry the agreed ids", f"got {live}")
    for name in expected.values():
        check(
            f"'{name}'" in ddl,
            f"P8b committed subcategories.sql carries {name!r}",
            f"{name!r} is absent from the committed DDL",
        )

    am = scalar(db, "select count(*) from merchant_name_auto_match")
    check(
        am >= 208,
        "P9a parents.merchant_name_auto_match >= 208 (dated floor)",
        f"got {am}",
    )
    choices = [
        {
            "subcategory_id": sid,
            "category_id": cid,
            "subcategory_name": name,
            "category_name": parent,
        }
        for sid, name, cid, parent in q(
            db,
            "select s.id, s.name, c.id, c.name from subcategories s "
            "join categories c on c.id = s.category_id order by s.id",
        )
    ]
    unresolved = [
        row
        for row in q(
            db,
            "select id, merchant_name, merchant_category, merchant_subcategory "
            "from merchant_name_auto_match order by id",
        )
        if find_reference_choice(choices, (row[2], row[3])) is None
    ]
    check(
        not unresolved,
        "P9d parents exact rules name only live pairs",
        f"got {unresolved}",
    )
    dupes = q(
        db,
        "select merchant_name, count(*) from merchant_name_auto_match "
        "group by 1 having count(*) > 1",
    )
    check(
        not dupes,
        "P9e parents.merchant_name_auto_match holds no merchant twice",
        f"got {dupes}",
    )
    check(
        "(merchant_name)" in uniques(db, "merchant_name_auto_match"),
        "P9b parents exact UNIQUE is (merchant_name), same as finance",
        f"got {uniques(db, 'merchant_name_auto_match')}",
    )
    check(
        "merchant_subcategory" in cols(db, "merchant_name_auto_match"),
        "P9c parents exact rules carry merchant_subcategory",
        f"got {sorted(cols(db, 'merchant_name_auto_match'))}",
    )

    ps = scalar(db, "select count(*) from substring_auto_match")
    check(
        ps >= 100,
        "P10a parents.substring_auto_match >= 100 (dated floor)",
        f"got {ps}",
    )
    check(
        uniques(db, "substring_auto_match")
        == ['("substring", merchant_category, merchant_subcategory)'],
        "P10b parents substring UNIQUE is 3-column, same as finance",
        f"got {uniques(db, 'substring_auto_match')}",
    )
    check(
        "merchant_subcategory" in cols(db, "substring_auto_match"),
        "P10c parents substring rules carry merchant_subcategory",
        f"got {sorted(cols(db, 'substring_auto_match'))}",
    )
    unresolved = [
        row
        for row in q(
            db,
            "select id, substring, merchant_category, merchant_subcategory "
            "from substring_auto_match order by id",
        )
        if find_reference_choice(choices, (row[2], row[3])) is None
    ]
    check(
        not unresolved,
        "P10d parents substring rules name only live pairs",
        f"got {unresolved}",
    )

    # The convergence claim: both databases are the same seven-table shape,
    # apart from the contribution relations only `finance` has.
    finance_tables = sorted(
        r[0]
        for r in q(
            "finance",
            "select table_name from information_schema.tables "
            "where table_schema='public' order by 1",
        )
        if r[0] not in FINANCE_ONLY
    )
    parents_tables = sorted(
        r[0]
        for r in q(
            db,
            "select table_name from information_schema.tables "
            "where table_schema='public' order by 1",
        )
    )
    check(
        finance_tables == parents_tables,
        "P12a parents and finance hold the same tables",
        f"finance={finance_tables}, parents={parents_tables}",
    )
    shape_mismatch = {
        table: (cols("finance", table), cols(db, table))
        for table in finance_tables
        if cols("finance", table) != cols(db, table)
    }
    check(
        not shape_mismatch,
        "P12b parents and finance share column shapes",
        f"got {shape_mismatch}",
    )
    for db_name in ("finance", "parents_finance"):
        ecols = cols(db_name, "expenses")
        check(
            ecols.get("is_capital") == ("boolean", "NO", "false"),
            f"P12c {db_name}.expenses.is_capital is boolean NOT NULL DEFAULT false",
            f"got {ecols.get('is_capital')}",
        )

    for db_name, pairs in (
        (
            "finance",
            (
                ("expenses", 3063),
                ("categories", 13),
                ("substring_auto_match", 100),
                ("merchant_name_auto_match", 164),
                ("subcategories", 40),
                ("expense_type", 2),
            ),
        ),
        (
            "parents_finance",
            (
                ("expenses", 4607),
                ("categories", 10),
                ("subcategories", 31),
                ("expense_type", 2),
                ("merchant_name_auto_match", 208),
                ("substring_auto_match", 101),
            ),
        ),
    ):
        for table, nrows in pairs:
            last = scalar(
                db_name,
                "select last_value from pg_sequences where sequencename=%s",
                (f"{table}_id_seq",),
            )
            check(
                last is not None and last >= nrows,
                f"P11 {db_name}.{table}_id_seq is at or past its {nrows} rows",
                f"got last_value={last}, rows={nrows}",
            )


# --------------------------------------------------------------------- REPO
def repo() -> None:
    out = subprocess.run(
        ["gh", "repo", "view", "nathannli/mypersonalfinance", "--json", "isPrivate"],
        capture_output=True,
        text=True,
        cwd=REPO,
    ).stdout
    check(
        '"isPrivate":false' in out.replace(" ", ""),
        "R1 repository is PUBLIC",
        out.strip(),
    )

    # R2-R4 describe the state T17 fixed. They are now historical, so assert the
    # *post*-T17 truth and keep the pre-T17 fact in the spec's §B.
    ci = (REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    pc = (REPO / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    check(
        "unittest discover" in ci,
        "R2 CI now runs the unit suite (T17 fixed the old gap)",
        "unittest discover IS absent from ci.yml",
    )
    check(
        "3.13" in ci and "3.12" not in ci,
        "R3 CI now pinned to 3.13 (T17)",
        f"3.13 present={'3.13' in ci}, 3.12 present={'3.12' in ci}",
    )
    check(
        "setup-uv" in ci,
        "R4 CI now installs uv (T17)",
        "setup-uv IS absent from ci.yml",
    )
    check(
        "unittest" not in pc,
        "R2b pre-commit config still only runs ruff, by design",
        "pre-commit config DOES mention unittest",
    )

    gi = (REPO / ".gitignore").read_text(encoding="utf-8")
    check(
        "bin/donotcommit/" in gi,
        "R5a .gitignore has bin/donotcommit/",
        "bin/donotcommit/ IS absent",
    )
    check(
        "tests/test_private_*.py" in gi,
        "R5b .gitignore has tests/test_private_*.py (the precedent)",
        "tests/test_private_*.py IS absent",
    )
    check(
        "ddl/seed/" in gi,
        "R5c .gitignore has ddl/seed/ (added in T1)",
        "ddl/seed/ IS absent",
    )

    pp = (REPO / "pyproject.toml").read_text(encoding="utf-8")
    check(
        'requires-python = ">=3.12"' in pp,
        "R7 requires-python >=3.12",
        'requires-python = ">=3.12" IS absent',
    )
    check(
        '"../Wealthsimpleton"' not in pp,
        "R8 pyproject has no ../Wealthsimpleton path source",
        '"../Wealthsimpleton" IS present',
    )


def main() -> int:
    finance()
    parents()
    repo()

    failed = [r for r in results if not r[0]]
    for ok, ident, detail in results:
        if not ok:
            print(f"FAIL  {ident:66} {detail}")
    print(f"\n{len(results) - len(failed)}/{len(results)} claims verified")
    if failed:
        print(f"{len(failed)} FAILED -- the spec asserts something untrue")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
