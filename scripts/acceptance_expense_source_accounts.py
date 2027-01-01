"""Scratch-only acceptance checks for the expense source-account rollout.

This script creates uniquely named, disposable databases on the local scratch
PostgreSQL server and drops them when it finishes. It refuses any base URL
whose host is not local or whose port is not 55432, and it forces the
application's Config to read that scratch URL rather than a live value. It
never connects to the production databases and never writes to the live
``finance`` or ``parents_finance`` databases.

Run from the repository root:

    POSTGRES_CONNECTION_STRING=postgresql://postgres@127.0.0.1:55432 \
        uv run --frozen python -m scripts.acceptance_expense_source_accounts

Use ``--keep`` to retain the scratch databases (all names start with
``mpf_accept_``) after the checks finish.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import threading
import traceback
import uuid
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote

import polars as pl
import psycopg
from psycopg.conninfo import conninfo_to_dict

REPO = Path(__file__).resolve().parent.parent
SCRATCH_BASE = "postgresql://postgres@127.0.0.1:55432"
SCRATCH_PORT = "55432"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
KNOWN_INDEX = "expenses_date_merchant_cost_source_account_key"
NULL_INDEX = "expenses_date_merchant_cost_null_source_key"
OLD_INDEX = "expenses_date_merchant_cost_key"
NONBLANK_CHECK = "expenses_source_account_nonblank"

TAXONOMY_PAIRS = {
    "finance": ("Food", "Grocery"),
    "parents_finance": ("Food", "Groceries"),
}
TAXONOMY_FILES = {
    "finance": (
        "ddl/finance/categories.sql",
        "ddl/finance/expense_type.sql",
        "ddl/finance/subcategories.sql",
    ),
    "parents_finance": (
        "ddl/parents_finance/expense_type.sql",
        "ddl/parents_finance/categories.sql",
        "ddl/parents_finance/subcategories.sql",
    ),
}
CORE_FILES = {
    "finance": (
        "ddl/finance/categories.sql",
        "ddl/finance/expense_type.sql",
        "ddl/finance/subcategories.sql",
        "ddl/finance/expenses.sql",
    ),
    "parents_finance": (
        "ddl/parents_finance/expense_type.sql",
        "ddl/parents_finance/categories.sql",
        "ddl/parents_finance/subcategories.sql",
        "ddl/parents_finance/expenses.sql",
    ),
}
LAYER_FILES = {
    "finance": (
        "ddl/finance/categories.sql",
        "ddl/finance/expense_type.sql",
        "ddl/finance/subcategories.sql",
        "ddl/finance/expenses.sql",
        "ddl/finance/expense_splits.sql",
        "ddl/finance/merchant_name_auto_match.sql",
        "ddl/finance/substring_auto_match.sql",
    ),
    "parents_finance": (
        "ddl/parents_finance/expense_type.sql",
        "ddl/parents_finance/categories.sql",
        "ddl/parents_finance/subcategories.sql",
        "ddl/parents_finance/expenses.sql",
        "ddl/parents_finance/expense_splits.sql",
        "ddl/parents_finance/merchant_name_auto_match.sql",
        "ddl/parents_finance/substring_auto_match.sql",
    ),
}

OLD_EXPENSES_SQL = """
CREATE TABLE expenses (
    id serial NOT NULL,
    date date NOT NULL,
    merchant text NOT NULL,
    category_id integer NOT NULL,
    subcategory_id integer NOT NULL,
    cost numeric(10,2) NOT NULL,
    comments text,
    adjusted_cost numeric(10,2),
    is_capital boolean NOT NULL DEFAULT false,
    CONSTRAINT expenses_pkey PRIMARY KEY (id),
    CONSTRAINT expenses_date_merchant_cost_key UNIQUE (date, merchant, cost),
    CONSTRAINT expenses_category_id_fkey FOREIGN KEY (category_id) REFERENCES categories (id),
    CONSTRAINT expenses_subcategory_id_fkey FOREIGN KEY (subcategory_id) REFERENCES subcategories (id)
);
"""


class Report:
    """Collect PASS/FAIL checks and print each observed fact immediately."""

    def __init__(self) -> None:
        self.results: list[tuple[bool, str, str]] = []

    def check(self, ok: bool, ident: str, detail: str = "") -> None:
        ok = bool(ok)
        self.results.append((ok, ident, detail))
        line = f"[{'PASS' if ok else 'FAIL'}] {ident}"
        if detail:
            line += f" -- {detail}"
        print(line, flush=True)

    def summary(self) -> int:
        passed = sum(1 for ok, _, _ in self.results if ok)
        failed = [(ident, detail) for ok, ident, detail in self.results if not ok]
        print("\n========== ACCEPTANCE SUMMARY ==========", flush=True)
        print(f"checks: {passed} passed, {len(failed)} failed", flush=True)
        if failed:
            print("FAILURES:", flush=True)
            for ident, detail in failed:
                print(f"  - {ident}: {detail}", flush=True)
        print(
            "RESULT: " + ("PASS" if not failed else "FAIL"),
            flush=True,
        )
        return 1 if failed else 0


def section(title: str) -> None:
    print(f"\n===== {title} =====", flush=True)


def validate_scratch_base(raw: str) -> str:
    """Return a normalized local-only base URL, or refuse before connecting."""
    try:
        params = conninfo_to_dict(raw)
    except psycopg.Error as exc:
        raise SystemExit(f"refusing invalid PostgreSQL base URL: {exc}") from exc
    host = params.get("host")
    hostaddr = params.get("hostaddr")
    if host not in LOCAL_HOSTS or (
        hostaddr is not None and hostaddr not in LOCAL_HOSTS
    ):
        raise SystemExit(
            "refusing non-local PostgreSQL host; this script only uses the "
            "disposable scratch server at 127.0.0.1:55432"
        )
    port = str(params.get("port") or "5432")
    if port != SCRATCH_PORT:
        raise SystemExit(
            f"refusing port {port}; this script only uses the scratch server "
            f"on 127.0.0.1:{SCRATCH_PORT}"
        )
    dbname = params.get("dbname")
    if dbname not in (None, "", "postgres"):
        raise SystemExit(
            "refusing base URL that names a database other than postgres; "
            "pass the server base URL only"
        )
    user = str(params.get("user") or "postgres")
    auth = quote(user, safe="")
    password = params.get("password")
    if password:
        auth += ":" + quote(str(password), safe="")
    host_part = f"[{host}]" if ":" in str(host) else str(host)
    return f"postgresql://{auth}@{host_part}:{port}"


def setup_environment(base: str) -> None:
    """Force Config and OpenBao loading to stay on the local scratch server."""
    os.environ["POSTGRES_CONNECTION_STRING"] = base
    from config import CONFIG_SECRET_NAMES

    # Mark every Config secret as already loaded so Config never calls Bao/SSH;
    # a value already present in os.environ wins in load_bao_secrets anyway.
    os.environ["MPF_BAO_LOADED"] = ",".join(CONFIG_SECRET_NAMES)


def assert_local_uri(uri: str, expected_database: str) -> None:
    params = conninfo_to_dict(uri)
    host = params.get("host")
    if (
        host not in LOCAL_HOSTS
        or str(params.get("port") or "") != SCRATCH_PORT
        or params.get("dbname") != expected_database
    ):
        raise AssertionError(
            f"refusing non-scratch application URI (host={host!r}, "
            f"port={params.get('port')!r}, dbname={params.get('dbname')!r})"
        )


def admin_connect(base: str) -> psycopg.Connection:
    return psycopg.connect(f"{base}/postgres", autocommit=True)


def create_db(admin: psycopg.Connection, name: str) -> None:
    with admin.cursor() as cur:
        cur.execute(f'CREATE DATABASE "{name}"')


def drop_db(admin: psycopg.Connection, name: str) -> None:
    with admin.cursor() as cur:
        cur.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def fetch(base: str, dbname: str, sql: str, params: Sequence[object] = ()) -> list:
    with psycopg.connect(f"{base}/{dbname}") as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()


def execute(
    base: str, dbname: str, sql: str, params: Sequence[object] = ()
) -> tuple | None:
    with psycopg.connect(f"{base}/{dbname}") as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            row = cur.fetchone() if cur.description else None
            conn.commit()
            return row


def apply_files(base: str, dbname: str, paths: Sequence[str]) -> None:
    """Apply DDL files in order on an autocommit connection.

    The files carry their own BEGIN/COMMIT; autocommit lets those transaction
    blocks do the work without psycopg wrapping them in another transaction.
    """
    with psycopg.connect(f"{base}/{dbname}", autocommit=True) as conn:
        with conn.cursor() as cur:
            for path in paths:
                cur.execute((REPO / path).read_text(encoding="utf-8"))


def expect_sql_error(
    base: str,
    dbname: str,
    sql: str,
    params: Sequence[object],
    expected_state: str,
    expected_constraint: str,
) -> tuple[bool, str]:
    try:
        execute(base, dbname, sql, params)
    except psycopg.Error as exc:
        constraint = exc.diag.constraint_name
        ok = exc.sqlstate == expected_state and constraint == expected_constraint
        return ok, f"sqlstate={exc.sqlstate}, constraint={constraint}"
    return False, "statement unexpectedly succeeded"


def normalize_predicate(expr: str | None) -> str:
    return " ".join((expr or "").replace("(", " ").replace(")", " ").split())


def index_facts(base: str, dbname: str) -> dict[str, dict[str, object]]:
    rows = fetch(
        base,
        dbname,
        """
        select c.relname, i.indisunique, i.indisvalid, i.indisready,
               pg_get_expr(i.indpred, i.indrelid),
               array(select pg_get_indexdef(i.indexrelid, k::int, true)
                     from generate_series(1, i.indnkeyatts::int) as k order by k),
               pg_get_indexdef(i.indexrelid)
        from pg_index i join pg_class c on c.oid = i.indexrelid
        where i.indrelid = 'expenses'::regclass
        order by c.relname
        """,
    )
    return {
        name: {
            "name": name,
            "unique": unique,
            "valid": valid,
            "ready": ready,
            "predicate": normalize_predicate(predicate),
            "raw_predicate": predicate,
            "columns": list(columns),
            "definition": definition,
        }
        for name, unique, valid, ready, predicate, columns, definition in rows
    }


def schema_facts(base: str, dbname: str) -> dict[str, object]:
    column_rows = fetch(
        base,
        dbname,
        """
        select column_name, data_type, is_nullable, column_default
        from information_schema.columns
        where table_schema = 'public' and table_name = 'expenses'
          and column_name = 'source_account'
        """,
    )
    checks = fetch(
        base,
        dbname,
        """
        select conname, convalidated, pg_get_constraintdef(oid)
        from pg_constraint
        where conrelid = 'expenses'::regclass and contype = 'c'
        order by conname
        """,
    )
    old_constraint = fetch(
        base,
        dbname,
        """
        select conname, pg_get_constraintdef(oid)
        from pg_constraint
        where conrelid = 'expenses'::regclass and conname = %s
        """,
        (OLD_INDEX,),
    )
    nonblank = [
        check
        for check in checks
        if check[0] == NONBLANK_CHECK
        and check[1]
        and "source_account" in check[2]
        and "IS NULL" in check[2]
        and "source_account ~" in check[2]
        and "[^[:space:]]" in check[2]
    ]
    return {
        "indexes": index_facts(base, dbname),
        "column": column_rows[0] if column_rows else None,
        "checks": checks,
        "old_constraint": old_constraint,
        "nonblank": nonblank,
    }


def describe_index(index: dict[str, object] | None) -> str:
    if index is None:
        return "missing"
    return (
        f"columns={index['columns']} predicate={index['predicate']!r} "
        f"unique={index['unique']} valid={index['valid']} "
        f"ready={index['ready']} definition={index['definition']}"
    )


def check_schema(report: Report, label: str, facts: dict[str, object]) -> None:
    indexes = facts["indexes"]
    assert isinstance(indexes, dict)
    known = indexes.get(KNOWN_INDEX)
    known_ok = (
        known is not None
        and known["unique"] is True
        and known["valid"] is True
        and known["ready"] is True
        and known["columns"] == ["date", "merchant", "cost", "source_account"]
        and known["predicate"] == "source_account IS NOT NULL"
    )
    report.check(
        known_ok,
        f"{label}: known-source partial unique index",
        describe_index(known),
    )

    null_source = indexes.get(NULL_INDEX)
    null_ok = (
        null_source is not None
        and null_source["unique"] is True
        and null_source["valid"] is True
        and null_source["ready"] is True
        and null_source["columns"] == ["date", "merchant", "cost"]
        and null_source["predicate"] == "source_account IS NULL"
    )
    report.check(
        null_ok,
        f"{label}: NULL-source partial unique index",
        describe_index(null_source),
    )

    global_unique = [
        index
        for index in indexes.values()
        if index["unique"]
        and index["columns"] == ["date", "merchant", "cost"]
        and not index["predicate"]
    ]
    old_index = indexes.get(OLD_INDEX)
    old_constraint = facts["old_constraint"]
    report.check(
        not global_unique and old_index is None and not old_constraint,
        f"{label}: old global UNIQUE (date, merchant, cost) absent",
        f"global_unique={[i['name'] for i in global_unique]}, "
        f"old_index={describe_index(old_index)}, old_constraint={old_constraint}",
    )

    report.check(
        facts["column"] == ("source_account", "text", "YES", None),
        f"{label}: source_account nullable text with no default",
        f"got {facts['column']}",
    )

    nonblank = facts["nonblank"]
    report.check(
        len(nonblank) == 1,
        f"{label}: nonblank CHECK present, exact name, validated",
        f"matching={nonblank}; all_checks={facts['checks']}",
    )


def taxonomy_pair(
    base: str, dbname: str, category: str, subcategory: str
) -> tuple[int, int]:
    rows = fetch(
        base,
        dbname,
        """
        select c.id, s.id
        from categories c join subcategories s on s.category_id = c.id
        where c.name = %s and s.name = %s
        """,
        (category, subcategory),
    )
    if len(rows) != 1:
        raise AssertionError(
            f"expected one taxonomy pair {category}/{subcategory}, got {rows}"
        )
    return int(rows[0][0]), int(rows[0][1])


def insert_expense_sql(
    base: str,
    dbname: str,
    day: date,
    merchant: str,
    cost: float,
    category_id: int,
    subcategory_id: int,
    source_account: str | None,
) -> int:
    row = execute(
        base,
        dbname,
        """
        insert into expenses
            (date, merchant, category_id, subcategory_id, cost, source_account)
        values (%s, %s, %s, %s, %s, %s)
        returning id
        """,
        (day, merchant, category_id, subcategory_id, cost, source_account),
    )
    if row is None:
        raise AssertionError("direct expense insert returned no id")
    return int(row[0])


def rows_for_key(
    base: str, dbname: str, day: date, merchant: str, cost: float
) -> list[tuple[int, str | None]]:
    return fetch(
        base,
        dbname,
        """
        select id, source_account from expenses
        where date = %s and merchant = %s and cost = %s
        order by id
        """,
        (day, merchant, cost),
    )


def snapshot_rows(base: str, dbname: str, *, with_source: bool) -> list[tuple]:
    columns = (
        "id, date::text, merchant, category_id, subcategory_id, cost::text, "
        "comments, adjusted_cost::text, is_capital"
    )
    if with_source:
        columns += ", source_account"
    return fetch(base, dbname, f"select {columns} from expenses order by id")


def table_stats(base: str, dbname: str) -> tuple[int, str | None]:
    count, total = fetch(
        base, dbname, "select count(*), sum(cost)::text from expenses"
    )[0]
    return int(count), total


def sequence_state(base: str, dbname: str) -> tuple[int, bool]:
    last_value, is_called = fetch(
        base, dbname, "select last_value, is_called from expenses_id_seq"
    )[0]
    return int(last_value), bool(is_called)


def run_fresh(report: Report, base: str, logical: str, dbname: str) -> None:
    section(f"A {logical}: fresh install into {dbname}")
    apply_files(base, dbname, CORE_FILES[logical])
    category, subcategory = TAXONOMY_PAIRS[logical]
    category_id, subcategory_id = taxonomy_pair(base, dbname, category, subcategory)
    check_schema(report, f"{logical} A fresh install", schema_facts(base, dbname))

    day = date(2030, 1, 1)
    merchant = "Synthetic Fresh Source Key"
    cost = 10.00
    for source in (None, "amex", "ws_debit", "ws_credit"):
        insert_expense_sql(
            base,
            dbname,
            day,
            merchant,
            cost,
            category_id,
            subcategory_id,
            source,
        )
    rows = rows_for_key(base, dbname, day, merchant, cost)
    sources = [row[1] for row in rows]
    report.check(
        len(rows) == 4 and sources == [None, "amex", "ws_debit", "ws_credit"],
        f"{logical} A direct inserts: NULL, known, and multiple known sources "
        "for one key are allowed",
        f"sources={sources}",
    )

    insert_sql = """
        insert into expenses
            (date, merchant, category_id, subcategory_id, cost, source_account)
        values (%s, %s, %s, %s, %s, %s)
    """
    ok, detail = expect_sql_error(
        base,
        dbname,
        insert_sql,
        (
            day,
            merchant,
            category_id,
            subcategory_id,
            cost,
            "amex",
        ),
        "23505",
        KNOWN_INDEX,
    )
    report.check(
        ok,
        f"{logical} A direct insert: duplicate known source rejected",
        f"expected 23505/{KNOWN_INDEX}; got {detail}",
    )

    ok, detail = expect_sql_error(
        base,
        dbname,
        insert_sql,
        (
            day,
            merchant,
            category_id,
            subcategory_id,
            cost,
            None,
        ),
        "23505",
        NULL_INDEX,
    )
    report.check(
        ok,
        f"{logical} A direct insert: duplicate NULL source rejected",
        f"expected 23505/{NULL_INDEX}; got {detail}",
    )

    whitespace_values = ["", "   ", "\t", "\n", " \t\n"]
    whitespace_ok = True
    whitespace_details: list[str] = []
    for position, value in enumerate(whitespace_values):
        ok, detail = expect_sql_error(
            base,
            dbname,
            insert_sql,
            (
                date(2030, 1, 2),
                f"Synthetic Fresh Whitespace {position}",
                category_id,
                subcategory_id,
                11.00,
                value,
            ),
            "23514",
            NONBLANK_CHECK,
        )
        whitespace_ok = whitespace_ok and ok
        whitespace_details.append(f"{value!r}: {detail}")
    report.check(
        whitespace_ok,
        f"{logical} A direct inserts: empty and whitespace-only source rejected "
        "by nonblank CHECK",
        f"expected 23514/{NONBLANK_CHECK}; " + "; ".join(whitespace_details),
    )


def run_upgrade(report: Report, base: str, logical: str, dbname: str) -> None:
    section(f"B {logical}: upgrade and second DDL pass in {dbname}")
    ids = (
        ("F5b", "F5c", "F5d", "F5e")
        if logical == "finance"
        else ("P13a", "P13b", "P13c", "P13d")
    )
    apply_files(base, dbname, TAXONOMY_FILES[logical])
    execute(base, dbname, OLD_EXPENSES_SQL)
    category, subcategory = TAXONOMY_PAIRS[logical]
    category_id, subcategory_id = taxonomy_pair(base, dbname, category, subcategory)

    seed_rows = (
        (
            date(2026, 1, 2),
            "Legacy Migration Alpha",
            12.34,
            "legacy note",
            Decimal("11.00"),
            True,
        ),
        (
            date(2026, 1, 3),
            "Legacy Migration Beta",
            23.45,
            None,
            None,
            False,
        ),
        (
            date(2026, 1, 4),
            "Legacy Migration Gamma",
            34.56,
            "keep me",
            None,
            False,
        ),
    )
    original_ids: list[int] = []
    for day, merchant, cost, comments, adjusted, is_capital in seed_rows:
        row = execute(
            base,
            dbname,
            """
            insert into expenses
                (date, merchant, category_id, subcategory_id, cost, comments,
                 adjusted_cost, is_capital)
            values (%s, %s, %s, %s, %s, %s, %s, %s)
            returning id
            """,
            (
                day,
                merchant,
                category_id,
                subcategory_id,
                cost,
                comments,
                adjusted,
                is_capital,
            ),
        )
        assert row is not None
        original_ids.append(int(row[0]))

    baseline_rows = snapshot_rows(base, dbname, with_source=False)
    baseline_stats = table_stats(base, dbname)
    baseline_sequence = sequence_state(base, dbname)
    report.check(
        len(baseline_rows) == 3 and baseline_stats == (3, "70.35"),
        f"{logical} B fixture: previous-schema rows seeded",
        f"ids={original_ids}, stats={baseline_stats}, seq={baseline_sequence}",
    )
    old_facts = schema_facts(base, dbname)
    old_indexes = old_facts["indexes"]
    assert isinstance(old_indexes, dict)
    old_index = old_indexes.get(OLD_INDEX)
    old_fixture_ok = (
        old_facts["column"] is None
        and bool(old_facts["old_constraint"])
        and old_index is not None
        and old_index["unique"] is True
        and old_index["columns"] == ["date", "merchant", "cost"]
        and not old_index["predicate"]
        and KNOWN_INDEX not in old_indexes
        and NULL_INDEX not in old_indexes
    )
    report.check(
        old_fixture_ok,
        f"{logical} B fixture: old schema has global UNIQUE and no source_account",
        f"old_index={describe_index(old_index)}, column={old_facts['column']}, "
        f"old_constraint={old_facts['old_constraint']}",
    )

    run_verifier_checks(
        report,
        base,
        f"{logical} C old-schema verifier detects missing source contract",
        logical,
        dbname,
        ids,
        expect_pass=False,
    )

    apply_files(base, dbname, [f"ddl/{logical}/expenses.sql"])
    check_schema(report, f"{logical} B first apply", schema_facts(base, dbname))
    after_first = snapshot_rows(base, dbname, with_source=True)
    first_sources = [row[9] for row in after_first]
    report.check(
        [row[:9] for row in after_first] == baseline_rows
        and all(source is None for source in first_sources)
        and len(after_first) == len(baseline_rows),
        f"{logical} B first apply: IDs and values preserved; every existing "
        "source NULL",
        f"rows={len(after_first)}, sources={first_sources}",
    )
    first_stats = table_stats(base, dbname)
    first_sequence = sequence_state(base, dbname)
    report.check(
        first_stats == baseline_stats and first_sequence == baseline_sequence,
        f"{logical} B first apply: count, total original cost, and sequence unchanged",
        f"before={baseline_stats} seq={baseline_sequence}; "
        f"after={first_stats} seq={first_sequence}",
    )

    execute(
        base,
        dbname,
        "update expenses set source_account = %s where id = %s",
        ("amex", original_ids[0]),
    )
    execute(
        base,
        dbname,
        "update expenses set source_account = %s where id = %s",
        ("ws_debit", original_ids[2]),
    )
    for day, merchant, cost, source in (
        (date(2026, 2, 1), "Legacy Migration Known Delta", 45.67, "ws_credit"),
        (
            date(2026, 2, 2),
            "Legacy Migration Known Epsilon",
            56.78,
            "simplii_debit",
        ),
        (date(2026, 2, 3), "Legacy Migration Null Zeta", 67.89, None),
    ):
        insert_expense_sql(
            base,
            dbname,
            day,
            merchant,
            cost,
            category_id,
            subcategory_id,
            source,
        )

    seeded_rows = snapshot_rows(base, dbname, with_source=True)
    seeded_stats = table_stats(base, dbname)
    seeded_sequence = sequence_state(base, dbname)
    seeded_sources = [row[9] for row in seeded_rows]
    seeded_nulls = sum(source is None for source in seeded_sources)
    seeded_known = len(seeded_sources) - seeded_nulls
    report.check(
        [row[:9] for row in seeded_rows[:3]] == baseline_rows
        and seeded_nulls > 0
        and seeded_known > 0,
        f"{logical} B seed before second apply: both NULL and known sources present",
        f"rows={len(seeded_rows)}, null_sources={seeded_nulls}, "
        f"known_sources={seeded_known}, sources={seeded_sources}",
    )

    apply_files(base, dbname, [f"ddl/{logical}/expenses.sql"])
    second_facts = schema_facts(base, dbname)
    check_schema(report, f"{logical} B second apply", second_facts)
    after_second = snapshot_rows(base, dbname, with_source=True)
    second_sources = [row[9] for row in after_second]
    second_nulls = sum(source is None for source in second_sources)
    second_known = len(second_sources) - second_nulls
    report.check(
        after_second == seeded_rows,
        f"{logical} B second apply: IDs, values, counts, total original cost, "
        "and every source (including NULLs) unchanged",
        f"rows={len(after_second)}, null_sources={second_nulls}, "
        f"known_sources={second_known}, sources={second_sources}",
    )
    second_stats = table_stats(base, dbname)
    second_sequence = sequence_state(base, dbname)
    report.check(
        second_stats == seeded_stats and second_sequence == seeded_sequence,
        f"{logical} B second apply: count, total cost, and sequence unchanged",
        f"before={seeded_stats} seq={seeded_sequence}; "
        f"after={second_stats} seq={second_sequence}",
    )
    second_indexes = second_facts["indexes"]
    assert isinstance(second_indexes, dict)
    report.check(
        not second_facts["old_constraint"] and OLD_INDEX not in second_indexes,
        f"{logical} B second apply: old global UNIQUE not restored",
        f"old_constraint={second_facts['old_constraint']}, "
        f"old_index={describe_index(second_indexes.get(OLD_INDEX))}",
    )

    run_verifier_checks(
        report,
        base,
        f"{logical} C migrated-schema verifier passes",
        logical,
        dbname,
        ids,
        expect_pass=True,
    )


def run_verifier_checks(
    report: Report,
    base: str,
    label: str,
    logical: str,
    target_database: str,
    ids: tuple[str, str, str, str],
    *,
    expect_pass: bool,
) -> None:
    """Run only verify_spec_claims.source_account_checks against scratch."""
    import scripts.verify_spec_claims as verifier

    if os.environ.get("POSTGRES_CONNECTION_STRING") != base:
        raise AssertionError("scratch POSTGRES_CONNECTION_STRING was not forced")
    original_conn = verifier.conn
    original_conf = verifier.CONF.postgres_connection_string
    verifier.CONF.postgres_connection_string = base

    def local_conn(name: str) -> psycopg.Connection:
        if name != logical:
            raise AssertionError(
                f"verifier asked for {name!r}; this run mapped {logical!r}"
            )
        uri = f"{base}/{target_database}"
        assert_local_uri(uri, target_database)
        return psycopg.connect(uri)

    verifier.conn = local_conn
    verifier.results.clear()
    try:
        verifier.source_account_checks(logical, ids)
        results = list(verifier.results)
    finally:
        verifier.results.clear()
        verifier.conn = original_conn
        verifier.CONF.postgres_connection_string = original_conf

    passed_ids = [ident.split()[0] for ok, ident, _ in results if ok]
    failed_ids = [ident.split()[0] for ok, ident, _ in results if not ok]
    four_results = len(results) == 4 and passed_ids + failed_ids == list(ids)
    if expect_pass:
        ok = four_results and not failed_ids
        detail = f"passed={passed_ids}, failed={failed_ids}"
    else:
        ok = four_results and not passed_ids
        detail = f"failed={failed_ids}, passed={passed_ids}"
    report.check(ok, label, detail)


class CountingLoader:
    """A loader that records whether it was called; it must not be for invalid types."""

    def __init__(self) -> None:
        self.calls = 0

    def load(self, card_type: str, file_path: str | None) -> pl.DataFrame:
        self.calls += 1
        return pl.DataFrame()


class DataFrameLoader:
    def __init__(self, frames: dict[str, pl.DataFrame]) -> None:
        self.frames = frames
        self.calls: list[tuple[str, str | None]] = []

    def load(self, card_type: str, file_path: str | None) -> pl.DataFrame:
        self.calls.append((card_type, file_path))
        return self.frames[card_type]


@contextlib.contextmanager
def forced_false_precheck(db) -> Iterator[None]:
    """Force both racing writers through the final guarded insert."""
    had_own = "check_if_expense_exists" in db.__dict__
    previous = db.__dict__.get("check_if_expense_exists")
    db.check_if_expense_exists = lambda *args, **kwargs: False
    try:
        yield
    finally:
        if had_own:
            db.__dict__["check_if_expense_exists"] = previous
        else:
            del db.__dict__["check_if_expense_exists"]


def make_application_db(base: str, logical: str, dbname: str):
    from db.my_finance import MyFinanceDB
    from db.parents_finance import ParentsFinanceDB

    cls = MyFinanceDB if logical == "finance" else ParentsFinanceDB
    db = cls()
    db.uri = f"{base}/{dbname}"
    assert_local_uri(db.uri, dbname)
    return db


def run_db_layer(report: Report, base: str, logical: str, dbname: str) -> None:
    section(f"D {logical}: DB-layer behavior against {dbname}")
    apply_files(base, dbname, LAYER_FILES[logical])
    category, subcategory = TAXONOMY_PAIRS[logical]
    category_id, subcategory_id = taxonomy_pair(base, dbname, category, subcategory)
    execute(
        base,
        dbname,
        """
        insert into substring_auto_match
            (substring, merchant_category, merchant_subcategory)
        values (%s, %s, %s)
        """,
        ("source test shop", category, subcategory),
    )
    db = make_application_db(base, logical, dbname)
    from services.transaction_categorization import TransactionStatus
    from services.transaction_processor import TransactionProcessor

    auto_match = db.get_auto_match_category("source test shop fixture")
    report.check(
        auto_match == (category, subcategory),
        f"D {logical} fixture: synthetic substring rule resolves deterministically",
        f"got {auto_match}, expected {(category, subcategory)}",
    )

    day = date(2027, 1, 2)

    # Amex regular first, annual second.
    merchant = "Source Test Shop Amex Forward"
    cost = 31.00
    first = db.insert_expense(day, merchant, cost, "amex")
    second = db.insert_expense(day, merchant, cost, "amex_annual")
    stored = rows_for_key(base, dbname, day, merchant, cost)
    replay_one = db.insert_expense(day, merchant, cost, "amex")
    replay_two = db.insert_expense(day, merchant, cost, "amex_annual")
    stored_after = rows_for_key(base, dbname, day, merchant, cost)
    report.check(
        [first.status.value, second.status.value] == ["inserted", "duplicate"]
        and [row[1] for row in stored] == ["amex"]
        and len(stored) == 1
        and [replay_one.status.value, replay_two.status.value]
        == ["duplicate", "duplicate"]
        and stored_after == stored,
        f"D {logical} amex then amex_annual: one stored row, normalized to amex; "
        "replay adds zero",
        f"outcomes={[first.status.value, second.status.value]}, "
        f"stored={[row[1] for row in stored]}, "
        f"replay={[replay_one.status.value, replay_two.status.value]}, "
        f"rows_after={len(stored_after)}",
    )

    # Amex annual first, regular second, on another key.
    merchant = "Source Test Shop Amex Reverse"
    cost = 32.00
    first = db.insert_expense(day, merchant, cost, "amex_annual")
    second = db.insert_expense(day, merchant, cost, "amex")
    stored = rows_for_key(base, dbname, day, merchant, cost)
    replay_one = db.insert_expense(day, merchant, cost, "amex_annual")
    replay_two = db.insert_expense(day, merchant, cost, "amex")
    stored_after = rows_for_key(base, dbname, day, merchant, cost)
    report.check(
        [first.status.value, second.status.value] == ["inserted", "duplicate"]
        and [row[1] for row in stored] == ["amex"]
        and len(stored) == 1
        and [replay_one.status.value, replay_two.status.value]
        == ["duplicate", "duplicate"]
        and stored_after == stored,
        f"D {logical} amex_annual then amex: first stored as amex, second "
        "duplicate; replay adds zero",
        f"outcomes={[first.status.value, second.status.value]}, "
        f"stored={[row[1] for row in stored]}, "
        f"replay={[replay_one.status.value, replay_two.status.value]}, "
        f"rows_after={len(stored_after)}",
    )

    # Existing historical NULL row suppresses a known-source insert, even when
    # the precheck is bypassed so the final NOT EXISTS guard is exercised.
    hist_day = day
    hist_merchant = "Source Test Shop Historical Null"
    hist_cost = 33.00
    hist_id = insert_expense_sql(
        base,
        dbname,
        hist_day,
        hist_merchant,
        hist_cost,
        category_id,
        subcategory_id,
        None,
    )
    precheck_matches_null = db.check_if_expense_exists(
        hist_day, hist_merchant, hist_cost, "amex"
    )
    normal = db.insert_expense(hist_day, hist_merchant, hist_cost, "amex")
    with forced_false_precheck(db):
        bypassed = db.insert_expense(hist_day, hist_merchant, hist_cost, "amex")
    direct = db._insert_expense_row(
        hist_day,
        hist_merchant,
        hist_cost,
        category_id,
        subcategory_id,
        "amex",
    )
    hist_rows = rows_for_key(base, dbname, hist_day, hist_merchant, hist_cost)
    report.check(
        precheck_matches_null
        and normal.status.value == "duplicate"
        and bypassed.status.value == "duplicate"
        and direct is None
        and len(hist_rows) == 1
        and hist_rows[0][0] == hist_id
        and hist_rows[0][1] is None,
        f"D {logical} historical NULL row suppresses known source: duplicate, "
        "NULL unchanged, no new row",
        f"precheck={precheck_matches_null}, "
        f"outcomes={[normal.status.value, bypassed.status.value, direct]}, "
        f"rows={hist_rows}",
    )

    # ws_debit and ws_credit are separate accounts on the same key.
    ws_day = day
    ws_merchant = "Source Test Shop Ws Multi"
    ws_cost = 34.00
    debit = db.insert_expense(ws_day, ws_merchant, ws_cost, "ws_debit")
    debit_rows = rows_for_key(base, dbname, ws_day, ws_merchant, ws_cost)
    assert len(debit_rows) == 1
    debit_id = debit_rows[0][0]
    credit = db.insert_expense(ws_day, ws_merchant, ws_cost, "ws_credit")
    credit_rows = rows_for_key(base, dbname, ws_day, ws_merchant, ws_cost)
    credit_id = next(row[0] for row in credit_rows if row[1] == "ws_credit")
    credit_again = db.insert_expense(ws_day, ws_merchant, ws_cost, "ws_credit")
    ws_rows = rows_for_key(base, dbname, ws_day, ws_merchant, ws_cost)
    report.check(
        [debit.status.value, credit.status.value, credit_again.status.value]
        == ["inserted", "inserted", "duplicate"]
        and len(ws_rows) == 2
        and {row[1] for row in ws_rows} == {"ws_debit", "ws_credit"}
        and len({row[0] for row in ws_rows}) == 2,
        f"D {logical} ws_debit then ws_credit: two separate rows; ws_credit "
        "again duplicate",
        f"outcomes={[debit.status.value, credit.status.value, credit_again.status.value]}, "
        f"rows={ws_rows}",
    )

    lookup_debit = db.get_expense_id(ws_day, ws_merchant, ws_cost, "ws_debit")
    lookup_credit = db.get_expense_id(ws_day, ws_merchant, ws_cost, "ws_credit")
    lookup_source_kw = db.get_expense_id(
        ws_day, ws_merchant, ws_cost, source="ws_credit"
    )
    ambiguous_raised = False
    try:
        db.get_expense_id(ws_day, ws_merchant, ws_cost)
    except ValueError:
        ambiguous_raised = True
    explicit_credit = db.get_expense_id(
        ws_day, ws_merchant, ws_cost, expense_id=credit_id
    )
    explicit_debit = db.get_expense_id(
        ws_day, ws_merchant, ws_cost, expense_id=debit_id
    )
    wrong_explicit_raised = False
    try:
        db.get_expense_id(ws_day, ws_merchant, ws_cost, expense_id=credit_id + 1000000)
    except ValueError:
        wrong_explicit_raised = True
    null_lookup = db.get_expense_id(hist_day, hist_merchant, hist_cost, "amex")
    report.check(
        lookup_debit == debit_id
        and lookup_credit == credit_id
        and lookup_source_kw == credit_id
        and ambiguous_raised
        and explicit_credit == credit_id
        and explicit_debit == debit_id
        and wrong_explicit_raised
        and null_lookup == hist_id,
        f"D {logical} lookups: correct ID per source; no-source ambiguous key "
        "raises; explicit ID and NULL-row match work",
        f"ws_debit={lookup_debit}(id={debit_id}), "
        f"ws_credit={lookup_credit}(id={credit_id}), "
        f"source_kw={lookup_source_kw}, ambiguous_raised={ambiguous_raised}, "
        f"explicit_credit={explicit_credit}, explicit_debit={explicit_debit}, "
        f"wrong_explicit_raised={wrong_explicit_raised}, "
        f"null_lookup={null_lookup}(id={hist_id})",
    )

    # Invalid, missing, blank, padded, wrong-case, and unregistered types are
    # rejected before any row is written by insert_expense or the processor.
    invalid_day = day
    invalid_merchant = "Source Test Shop Invalid Import"
    invalid_cost = 35.00
    before_count = table_stats(base, dbname)[0]
    bad_values: list[object] = [
        None,
        "",
        "   ",
        "\t",
        "\n",
        " \t\n",
        "amex ",
        " amex",
        "amex_annual ",
        "AMEX",
        "Amex",
        "amex_annuals",
        "not_registered",
        "amex\n",
    ]
    insert_rejections: list[str] = []
    insert_ok = True
    for bad in bad_values:
        try:
            db.insert_expense(invalid_day, invalid_merchant, invalid_cost, bad)
        except ValueError:
            insert_rejections.append(f"{bad!r}:ValueError")
        except Exception as exc:  # noqa: BLE001 - report unexpected exception
            insert_ok = False
            insert_rejections.append(f"{bad!r}:{type(exc).__name__}")
        else:
            insert_ok = False
            insert_rejections.append(f"{bad!r}:NO ERROR")
    missing_ok = False
    try:
        db.insert_expense(invalid_day, invalid_merchant, invalid_cost)
    except ValueError:
        missing_ok = True

    loader = CountingLoader()
    processor = TransactionProcessor(db, loader, None)
    process_rejections: list[str] = []
    process_ok = True
    for bad in (None, "", "   ", "bogus", "amex_annual ", "AMEX"):
        try:
            processor.process_files(bad, ["synthetic-invalid.csv"])
        except ValueError:
            process_rejections.append(f"{bad!r}:ValueError")
        except Exception as exc:  # noqa: BLE001 - report unexpected exception
            process_ok = False
            process_rejections.append(f"{bad!r}:{type(exc).__name__}")
        else:
            process_ok = False
            process_rejections.append(f"{bad!r}:NO ERROR")

    frame = pl.DataFrame(
        {
            "date": [invalid_day],
            "merchant": [invalid_merchant],
            "cost": [invalid_cost],
            "cc_category": [None],
        },
        schema={
            "date": pl.Date,
            "merchant": pl.Utf8,
            "cost": pl.Float64,
            "cc_category": pl.Utf8,
        },
    )
    direct_rejections: list[str] = []
    direct_ok = True
    for bad in (None, "", "bogus", "amex_annual "):
        try:
            processor._insert_transactions(frame, bad)
        except ValueError:
            direct_rejections.append(f"{bad!r}:ValueError")
        except Exception as exc:  # noqa: BLE001 - report unexpected exception
            direct_ok = False
            direct_rejections.append(f"{bad!r}:{type(exc).__name__}")
        else:
            direct_ok = False
            direct_rejections.append(f"{bad!r}:NO ERROR")

    after_count = table_stats(base, dbname)[0]
    invalid_rows = rows_for_key(
        base, dbname, invalid_day, invalid_merchant, invalid_cost
    )
    report.check(
        insert_ok
        and missing_ok
        and process_ok
        and direct_ok
        and loader.calls == 0
        and before_count == after_count
        and not invalid_rows,
        f"D {logical} invalid/missing/blank/padded/unregistered card types "
        "rejected before any write",
        f"insert_rejections={len(insert_rejections)}, missing_rejected={missing_ok}, "
        f"processor_rejections={len(process_rejections)}, "
        f"insert_transactions_rejections={len(direct_rejections)}, "
        f"loader_calls={loader.calls}, rows_before={before_count}, "
        f"rows_after={after_count}, invalid_rows={invalid_rows}",
    )

    # Manual save path carries the selected account too. Missing or invalid
    # sources are rejected before the write.
    manual_day = day
    manual_merchant = "Interac e-transfer: Source Test Shop Manual Save"
    manual_cost = 39.00
    manual_missing_ok = False
    try:
        db.insert_manual_transfer(
            manual_day, manual_merchant, manual_cost, subcategory_id
        )
    except ValueError:
        manual_missing_ok = True
    manual_invalid_ok = False
    try:
        db.insert_manual_transfer(
            manual_day,
            manual_merchant,
            manual_cost,
            subcategory_id,
            "amex ",
        )
    except ValueError:
        manual_invalid_ok = True
    manual_rows_before = rows_for_key(
        base, dbname, manual_day, manual_merchant, manual_cost
    )
    manual_saved = db.insert_manual_transfer(
        manual_day, manual_merchant, manual_cost, subcategory_id, "td_debit"
    )
    manual_replay = db.insert_manual_transfer(
        manual_day, manual_merchant, manual_cost, subcategory_id, "td_debit"
    )
    manual_rows = rows_for_key(base, dbname, manual_day, manual_merchant, manual_cost)
    report.check(
        manual_missing_ok
        and manual_invalid_ok
        and not manual_rows_before
        and manual_saved.status.value == "inserted"
        and manual_replay.status.value == "duplicate"
        and len(manual_rows) == 1
        and manual_rows[0][1] == "td_debit",
        f"D {logical} manual save stores selected source and rejects missing/"
        "invalid source before writing",
        f"missing_rejected={manual_missing_ok}, "
        f"invalid_rejected={manual_invalid_ok}, "
        f"outcomes={[manual_saved.status.value, manual_replay.status.value]}, "
        f"rows={manual_rows}",
    )

    # Two racing writers both bypass the precheck; the partial-index conflict
    # clause must still leave exactly one row and return one INSERTED.
    concurrent_day = day
    concurrent_merchant = "Source Test Shop Concurrent Import"
    concurrent_cost = 36.00
    barrier = threading.Barrier(2)

    def racing_insert():
        barrier.wait()
        return db.insert_expense(
            concurrent_day,
            concurrent_merchant,
            concurrent_cost,
            "ws_credit",
        )

    with forced_false_precheck(db):
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _: racing_insert(), range(2)))
    concurrent_rows = rows_for_key(
        base, dbname, concurrent_day, concurrent_merchant, concurrent_cost
    )
    statuses = sorted(outcome.status.value for outcome in outcomes)
    report.check(
        statuses == ["duplicate", "inserted"]
        and len(concurrent_rows) == 1
        and concurrent_rows[0][1] == "ws_credit",
        f"D {logical} concurrent insert_expense with forced-false precheck: "
        "one INSERTED, one DUPLICATE, one row",
        f"statuses={statuses}, rows={concurrent_rows}",
    )

    direct_day = day
    direct_merchant = "Source Test Shop Direct Concurrent"
    direct_cost = 37.00
    direct_barrier = threading.Barrier(2)

    def racing_direct_insert():
        direct_barrier.wait()
        return db._insert_expense_row(
            direct_day,
            direct_merchant,
            direct_cost,
            category_id,
            subcategory_id,
            "amex",
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        direct_results = list(pool.map(lambda _: racing_direct_insert(), range(2)))
    direct_rows = rows_for_key(base, dbname, direct_day, direct_merchant, direct_cost)
    report.check(
        sum(result is not None for result in direct_results) == 1
        and sum(result is None for result in direct_results) == 1
        and len(direct_rows) == 1
        and direct_rows[0][1] == "amex",
        f"D {logical} concurrent _insert_expense_row: one id, one None, one row",
        f"results={direct_results}, rows={direct_rows}",
    )

    # Split expense: the parent owns the source; joining allocations does not
    # double-count the parent cost. Later metadata edits leave source intact.
    split_day = day
    split_merchant = "Source Test Shop Split Expense"
    split_cost = 38.00
    split_outcome = db.insert_expense(split_day, split_merchant, split_cost, "amex")
    split_rows = rows_for_key(base, dbname, split_day, split_merchant, split_cost)
    assert len(split_rows) == 1
    split_id = split_rows[0][0]
    other = fetch(
        base,
        dbname,
        """
        select s.id, s.category_id from subcategories s
        where s.id <> %s order by s.id limit 1
        """,
        (subcategory_id,),
    )
    assert len(other) == 1
    other_subcategory_id, new_category_id = int(other[0][0]), int(other[0][1])
    execute(
        base,
        dbname,
        """
        insert into expense_splits (expense_id, position, subcategory_id, amount)
        values (%s, 1, %s, %s), (%s, 2, %s, %s)
        """,
        (
            split_id,
            subcategory_id,
            Decimal("10.00"),
            split_id,
            other_subcategory_id,
            Decimal("28.00"),
        ),
    )
    join_rows = fetch(
        base,
        dbname,
        """
        select e.id, e.source_account, count(*) as split_rows,
               count(distinct e.id) as distinct_expense_ids,
               sum(distinct e.cost) as parent_cost_once,
               sum(s.amount) as split_total
        from expenses e join expense_splits s on s.expense_id = e.id
        where e.id = %s
        group by e.id, e.source_account
        """,
        (split_id,),
    )
    join_row = join_rows[0] if join_rows else None
    execute(
        base,
        dbname,
        """
        update expenses
        set category_id = %s, subcategory_id = %s, adjusted_cost = %s,
            comments = %s, is_capital = %s
        where id = %s
        """,
        (
            new_category_id,
            other_subcategory_id,
            Decimal("37.50"),
            "split edited",
            True,
            split_id,
        ),
    )
    edited = fetch(
        base,
        dbname,
        """
        select source_account, cost::text, adjusted_cost::text, comments,
               is_capital, category_id, subcategory_id
        from expenses where id = %s
        """,
        (split_id,),
    )[0]
    report.check(
        split_outcome.status.value == "inserted"
        and join_row
        == (
            split_id,
            "amex",
            2,
            1,
            Decimal("38.00"),
            Decimal("38.00"),
        )
        and edited[0] == "amex"
        and edited[1] == "38.00"
        and edited[2] == "37.50"
        and edited[3] == "split edited"
        and edited[4] is True
        and edited[5] == new_category_id
        and edited[6] == other_subcategory_id,
        f"D {logical} split expense: source once on parent, no double count, "
        "metadata edits preserve source",
        f"outcome={split_outcome.status.value}, join={join_row}, "
        f"after_edit(source,cost,adjusted_cost,comments,is_capital,cat,sub)={edited}",
    )

    # Processor fixture replay: overlapping regular and annual Amex exports in
    # both orders, then replay both; every shared purchase appears once as amex.
    schema = {
        "date": pl.Date,
        "merchant": pl.Utf8,
        "cost": pl.Float64,
        "cc_category": pl.Utf8,
    }
    fixture_results: dict[str, str] = {}
    fixture_rows: dict[str, list[tuple]] = {}
    for label, fixture_day, annual_first in (
        ("forward", date(2027, 1, 3), False),
        ("reverse", date(2027, 1, 4), True),
    ):
        shared = "Source Test Shop Overlap Shared"
        regular_only = "Source Test Shop Overlap Regular Only"
        annual_only = "Source Test Shop Overlap Annual Only"
        regular = pl.DataFrame(
            {
                "date": [fixture_day, fixture_day],
                "merchant": [shared, regular_only],
                "cost": [41.00, 42.00],
                "cc_category": [None, None],
            },
            schema=schema,
        )
        annual = pl.DataFrame(
            {
                "date": [fixture_day, fixture_day],
                "merchant": [shared, annual_only],
                "cost": [41.00, 43.00],
                "cc_category": [None, None],
            },
            schema=schema,
        )
        fixture_loader = DataFrameLoader({"amex": regular, "amex_annual": annual})
        fixture_processor = TransactionProcessor(db, fixture_loader, None)
        order = (
            (("amex_annual", "annual.csv"), ("amex", "regular.csv"))
            if annual_first
            else (("amex", "regular.csv"), ("amex_annual", "annual.csv"))
        )
        runs = []
        for card_type, file_name in order:
            runs.append(fixture_processor.process_files(card_type, [file_name]))
        for card_type, file_name in order:
            runs.append(fixture_processor.process_files(card_type, [file_name]))
        inserted = [run.get_total_inserted() for run in runs]
        duplicates = [run.get_status_total(TransactionStatus.DUPLICATE) for run in runs]
        failures = [run.get_failed_count() for run in runs]
        rows = fetch(
            base,
            dbname,
            """
            select merchant, source_account from expenses
            where date = %s order by merchant
            """,
            (fixture_day,),
        )
        fixture_results[label] = (
            f"inserted={inserted}, duplicates={duplicates}, failures={failures}"
        )
        fixture_rows[label] = rows
    report.check(
        fixture_results["forward"]
        == "inserted=[2, 1, 0, 0], duplicates=[0, 1, 2, 2], failures=[0, 0, 0, 0]"
        and fixture_results["reverse"]
        == "inserted=[2, 1, 0, 0], duplicates=[0, 1, 2, 2], failures=[0, 0, 0, 0]"
        and len(fixture_rows["forward"]) == 3
        and len(fixture_rows["reverse"]) == 3
        and all(row[1] == "amex" for rows in fixture_rows.values() for row in rows),
        f"D {logical} processor overlapping amex/amex_annual fixtures both "
        "orders and replay: zero extra rows, all stored as amex",
        f"forward[{fixture_results['forward']}] rows={len(fixture_rows['forward'])}; "
        f"reverse[{fixture_results['reverse']}] rows={len(fixture_rows['reverse'])}; "
        f"sources={sorted({row[1] for rows in fixture_rows.values() for row in rows})}",
    )


def run_step(report: Report, label: str, action: Callable[[], None]) -> None:
    try:
        action()
    except Exception as exc:  # noqa: BLE001 - turn a crash into a failed check
        report.check(
            False,
            f"{label} (crashed)",
            f"{type(exc).__name__}: {exc}",
        )
        traceback.print_exc()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--keep",
        action="store_true",
        help="keep the uniquely named mpf_accept_* scratch databases",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help=(
            "local scratch PostgreSQL base URL; defaults to "
            "POSTGRES_CONNECTION_STRING or the hardcoded 127.0.0.1:55432 server"
        ),
    )
    args = parser.parse_args(argv)
    raw_base = (
        args.base_url or os.environ.get("POSTGRES_CONNECTION_STRING") or SCRATCH_BASE
    )
    base = validate_scratch_base(raw_base)
    setup_environment(base)
    print(
        "Scratch target: local PostgreSQL at 127.0.0.1:55432 "
        "(all databases use unique mpf_accept_* names)",
        flush=True,
    )

    token = f"{os.getpid()}_{uuid.uuid4().hex[:6]}"
    names = {
        "fresh": {
            logical: f"mpf_accept_{logical}_fresh_{token}"
            for logical in ("finance", "parents_finance")
        },
        "upgrade": {
            logical: f"mpf_accept_{logical}_upgrade_{token}"
            for logical in ("finance", "parents_finance")
        },
        "layer": {
            logical: f"mpf_accept_{logical}_layer_{token}"
            for logical in ("finance", "parents_finance")
        },
    }
    created: list[str] = []
    report = Report()
    admin = admin_connect(base)
    try:
        for logical in ("finance", "parents_finance"):
            name = names["fresh"][logical]
            create_db(admin, name)
            created.append(name)
            run_step(
                report,
                f"A {logical} fresh install",
                lambda logical=logical, name=name: run_fresh(
                    report, base, logical, name
                ),
            )
            ids = (
                ("F5b", "F5c", "F5d", "F5e")
                if logical == "finance"
                else ("P13a", "P13b", "P13c", "P13d")
            )
            run_step(
                report,
                f"C {logical} fresh verifier",
                lambda logical=logical, name=name, ids=ids: run_verifier_checks(
                    report,
                    base,
                    f"{logical} C fresh-schema verifier passes",
                    logical,
                    name,
                    ids,
                    expect_pass=True,
                ),
            )
        for logical in ("finance", "parents_finance"):
            name = names["upgrade"][logical]
            create_db(admin, name)
            created.append(name)
            run_step(
                report,
                f"B {logical} upgrade",
                lambda logical=logical, name=name: run_upgrade(
                    report, base, logical, name
                ),
            )
        for logical in ("finance", "parents_finance"):
            name = names["layer"][logical]
            create_db(admin, name)
            created.append(name)
            run_step(
                report,
                f"D {logical} DB layer",
                lambda logical=logical, name=name: run_db_layer(
                    report, base, logical, name
                ),
            )
    finally:
        if args.keep:
            admin.close()
            print("\nKept scratch databases (--keep):", flush=True)
            for name in created:
                print(f"  {name}", flush=True)
        else:
            cleanup_errors: list[str] = []
            for name in reversed(created):
                try:
                    drop_db(admin, name)
                except Exception as exc:  # noqa: BLE001 - report failed cleanup
                    cleanup_errors.append(f"{name}: {type(exc).__name__}: {exc}")
            try:
                admin.close()
            except Exception as exc:  # noqa: BLE001 - report failed cleanup
                cleanup_errors.append(f"admin close: {type(exc).__name__}: {exc}")
            if cleanup_errors:
                report.check(
                    False,
                    "cleanup: all scratch databases dropped",
                    "; ".join(cleanup_errors),
                )
            else:
                report.check(
                    True,
                    "cleanup: all scratch databases dropped",
                    f"dropped={len(created)}",
                )
    return report.summary()


if __name__ == "__main__":
    raise SystemExit(main())
