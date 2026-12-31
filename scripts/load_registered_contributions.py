#!/usr/bin/env python3
"""Load a reconciled Wealthsimple contributions export into `finance`."""

import argparse
from pathlib import Path

import psycopg

from db.base import PostgresDB
from services.registered_contributions import Contribution, parse_export


def load(conn: psycopg.Connection, rows: list[Contribution]) -> None:
    """Insert missing rows. The caller commits."""
    if not rows:
        raise RuntimeError("The export holds no contributions; nothing loaded")
    in_file = {(r.date, r.plan, r.account, r.amount, r.seq) for r in rows}
    stored = conn.execute(
        "SELECT id, date, plan, account, amount, seq FROM registered_contributions "
        "WHERE date >= %s ORDER BY id",
        (min(row.date for row in rows),),
    ).fetchall()
    # shortcut: a wrong row dated before the file's first contribution is
    # missed; compare from the export's start date if that ever happens.
    gone = [row for row in stored if tuple(row[1:]) not in in_file]
    if gone:
        listed = "\n".join(f"  id {row[0]}: {row[1]} {row[2]} {row[4]}" for row in gone)
        raise RuntimeError(
            "The database has contributions this export lacks. Either the export is "
            "older than the last load, or a deposit bounced or changed. Delete wrong "
            f"rows by id, then load again. Nothing loaded.\n{listed}"
        )
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO registered_contributions "
            "(date, plan, account, account_name, tax_year, amount, seq) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (date, plan, account, amount, seq) "
            "DO UPDATE SET tax_year = EXCLUDED.tax_year, "
            "account_name = COALESCE(EXCLUDED.account_name, "
            "registered_contributions.account_name)",
            [
                (
                    row.date,
                    row.plan,
                    row.account,
                    row.account_name,
                    row.tax_year,
                    row.amount,
                    row.seq,
                )
                for row in rows
            ],
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Load Wealthsimple contributions into finance"
    )
    parser.add_argument("--filepath", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        rows = parse_export(args.filepath.expanduser())
        with PostgresDB("finance").connect() as conn:
            print(f"Loading {len(rows)} contributions into finance on {conn.info.host}")
            load(conn, rows)
            status = conn.execute(
                "SELECT plan, tax_year, room, contributed, remaining "
                "FROM contribution_status ORDER BY tax_year, plan"
            ).fetchall()
    except (OSError, RuntimeError, psycopg.Error) as exc:
        print(f"ERROR: {exc}")
        return 1
    for plan, year, room, contributed, remaining in status:
        left = "enter the CRA room" if room is None else f"{remaining:,} left"
        shown = "no room entered" if room is None else f"room {room:,}"
        print(f"{plan} {year}: {shown}, contributed {contributed:,}, {left}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
