#!/usr/bin/env python3
"""Download Triangle (Canadian Tire) Mastercard activity without loading transactions."""

import csv
import logging
import re
from datetime import date
from functools import partial
from pathlib import Path

from dotenv import load_dotenv

from sources.csv.canadian_tire import CanadianTireStatement  # noqa: F401 (tests read it here)

from scripts import download_cli
from scripts.triangle_browseros_bridge import TriangleError

load_dotenv()
logger = logging.getLogger("download_triangle_transactions")
HEADER = [
    "REF",
    "TRANSACTION DATE",
    "POSTED DATE",
    "TYPE",
    "DESCRIPTION",
    "Category",
    "AMOUNT",
]
PENDING_WARNING = "Triangle exports statement periods; pending transactions may be missing until they post."


def credentials() -> tuple[str, ...]:
    return download_cli.read_env("TRIANGLE_USER", "TRIANGLE_PASSWORD")


def combine_exports(exports: list[Path], since: date, until: date, target: Path) -> int:
    """One file in the statement layout: title, header, then rows in range."""
    kept, refs = [], set()
    for export in exports:
        with export.open(newline="", encoding="utf-8-sig") as handle:
            rows = list(csv.reader(handle))
        if HEADER not in rows:
            raise RuntimeError("Triangle export has no transaction header row")
        for row in rows[rows.index(HEADER) + 1 :]:
            try:
                if len(row) != len(HEADER) or not row[0]:
                    raise ValueError
                row_date = date.fromisoformat(row[1])
                date.fromisoformat(row[2])
                if not re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", row[6]):
                    raise ValueError
            except ValueError:
                raise RuntimeError(
                    "Triangle export has an invalid seven-column row, date, or amount"
                ) from None
            if since <= row_date <= until and row[0] not in refs:
                refs.add(row[0])
                kept.append(row)
    if not kept:
        raise RuntimeError("Triangle export has no transactions in the requested range")
    download_cli.write_rows(target, [["MY ACCOUNT TRANSACTIONS"], HEADER, *kept])
    return len(kept)


async def run_scrape(since: date, until: date, user: str, password: str) -> list[Path]:
    from scripts.triangle_browseros_bridge import run_download

    return await run_download(since, until, user, password)


SPEC = download_cli.DownloadSpec(
    bank="Triangle",
    card_type="canadian_tire",
    logger=logger,
    credentials=lambda: credentials(),
    scrape=lambda *args: run_scrape(*args),
    combine=combine_exports,
    target_name=lambda since, until: (
        f"triangle-{since.isoformat()}-{until.isoformat()}.csv"
    ),
    bank_error=TriangleError,
    failure_hint="check the Triangle sign-in/details page",
    warnings=(PENDING_WARNING,),
)
run = partial(download_cli.run, SPEC)
main = partial(download_cli.main, SPEC)


if __name__ == "__main__":
    raise SystemExit(main())
