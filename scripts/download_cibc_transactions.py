#!/usr/bin/env python3
"""Download CIBC Mastercard activity without loading transactions."""

import csv
import logging
import re
from datetime import date, datetime
from functools import partial
from pathlib import Path

from dotenv import load_dotenv

from scripts import download_cli
from scripts.cibc_browseros_bridge import CibcError

load_dotenv()
logger = logging.getLogger("download_cibc_transactions")
HISTORY_START = date(2011, 12, 11)
FRESHNESS_WARNING = "CIBC excludes the current day and 2 previous business days from CSV downloads; this export does not establish complete coverage through --until."


def credentials() -> tuple[str, ...]:
    return download_cli.read_env("CIBC_USER", "CIBC_PASSWORD")


def combine_exports(exports: list[Path], since: date, until: date, target: Path) -> int:
    kept = []
    for export in exports:
        with export.open(newline="", encoding="utf-8-sig") as handle:
            for row in csv.reader(handle):
                try:
                    if len(row) != 5:
                        raise ValueError
                    row_date = datetime.strptime(row[0], "%Y-%m-%d").date()
                    if not any(row[2:4]):
                        raise ValueError
                    for amount in row[2:4]:
                        if amount and not re.fullmatch(
                            r"-?[0-9]+(?:\.[0-9]+)?", amount
                        ):
                            raise ValueError
                except ValueError:
                    raise RuntimeError(
                        "CIBC export has an invalid five-column row, date, or amount"
                    ) from None
                if since <= row_date <= until:
                    kept.append(row)
    if not kept:
        raise RuntimeError("CIBC export has no transactions in the requested range")
    download_cli.write_rows(target, kept)
    return len(kept)


async def run_scrape(since: date, until: date, user: str, password: str) -> list[Path]:
    from scripts.cibc_browseros_bridge import run_download

    return await run_download(since, until, user, password)


def check_history(since: date, until: date) -> None:
    if since < HISTORY_START:
        raise ValueError(
            "CIBC history starts December 11, 2011; choose a later --since"
        )


SPEC = download_cli.DownloadSpec(
    bank="CIBC",
    card_type="cibc_mc",
    logger=logger,
    credentials=lambda: credentials(),
    scrape=lambda *args: run_scrape(*args),
    combine=combine_exports,
    target_name=lambda since, until: (
        f"cibc-mc-{since.isoformat()}-{until.isoformat()}.csv"
    ),
    bank_error=CibcError,
    failure_hint="check CIBC security/export page",
    extra_checks=check_history,
    warnings=(FRESHNESS_WARNING,),
)
run = partial(download_cli.run, SPEC)
main = partial(download_cli.main, SPEC)


if __name__ == "__main__":
    raise SystemExit(main())
