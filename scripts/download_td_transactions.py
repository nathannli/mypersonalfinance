#!/usr/bin/env python3
"""Download TD chequing or Visa account activity through BrowserOS neo."""

import csv
import logging
from datetime import date, datetime
from functools import partial
from pathlib import Path

from dotenv import load_dotenv

from scripts import download_cli
from scripts.browseros_common import InteractiveChallengeError
from scripts.td_browseros_bridge import TdError

load_dotenv()

ACCOUNTS = {"visa": "td_visa", "debit": "td_debit"}
# Neither TD export has a header row; the first column is the date, in a
# different format for each account (observed 2026-11-06).
DATE_FORMATS = {"visa": "%m/%d/%Y", "debit": "%Y-%m-%d"}

logger = logging.getLogger("download_td_transactions")


def credentials() -> tuple[str, ...]:
    return download_cli.read_env("TD_USER", "TD_PASSWORD")


def combine_exports(
    exports: list[Path], since: date, until: date, target: Path, *, account: str
) -> int:
    """Write the exports' rows dated since..until into one new file.

    The Visa export is one statement period per file, and a period can start
    before `since`, so rows are filtered here for both accounts. Rows are kept
    exactly as TD wrote them, in file order, and an existing target is refused.
    """
    date_format = DATE_FORMATS[account]
    kept: list[list[str]] = []
    for export in exports:
        with export.open(newline="", encoding="utf-8-sig") as handle:
            for row in csv.reader(handle):
                if not row:
                    continue
                try:
                    row_date = datetime.strptime(row[0], date_format).date()
                except ValueError as exc:
                    raise RuntimeError(
                        "TD export has a row with an unexpected date format"
                    ) from exc
                if since <= row_date <= until:
                    kept.append(row)
    if not kept:
        raise RuntimeError(f"TD export has no transactions from {since} to {until}")
    download_cli.write_rows(target, kept)
    return len(kept)


async def run_scrape(
    account: str, since: date, until: date, user: str, password: str
) -> list[Path]:
    """Seam over the TD BrowserOS bridge, which owns the browser session.

    Returns one raw CSV per download: one for debit, one per statement period
    for Visa. They sit in a private temporary folder.
    """
    from scripts.td_browseros_bridge import run_download

    return [
        Path(path) for path in await run_download(account, since, until, user, password)
    ]


SPEC = download_cli.DownloadSpec(
    bank="TD",
    card_type=ACCOUNTS,
    logger=logger,
    credentials=lambda: credentials(),
    scrape=lambda since, until, user, password, account: run_scrape(
        account, since, until, user, password
    ),
    combine=combine_exports,
    target_name=lambda since, until, account: (
        f"td-{account}-{since.isoformat()}-{date.today().isoformat()}.csv"
    ),
    # The bridge raises RuntimeError with the actionable messages the README
    # troubleshooting lists; anything else is masked.
    bank_error=(TdError, InteractiveChallengeError),
    failure_hint="check the TD page in BrowserOS",
)


def run(
    output_dir: Path,
    database: str,
    account: str,
    since: date,
    until: date | None = None,
) -> Path:
    return download_cli.run(SPEC, output_dir, database, since, until, account)


main = partial(download_cli.main, SPEC)


if __name__ == "__main__":
    raise SystemExit(main())
