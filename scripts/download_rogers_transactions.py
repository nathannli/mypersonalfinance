#!/usr/bin/env python3
"""Download Rogers Bank credit card activity through BrowserOS neo."""

import csv
import logging
from datetime import date, datetime
from functools import partial
from pathlib import Path

from dotenv import load_dotenv

from scripts import download_cli
from scripts.browseros_common import InteractiveChallengeError
from scripts.rogers_browseros_bridge import RogersError

load_dotenv()

CARD_TYPE = "rogers"
DATE_FORMAT = "%Y-%m-%d"

logger = logging.getLogger("download_rogers_transactions")


def credentials() -> tuple[str, ...]:
    return download_cli.read_env("ROGERS_USER", "ROGERS_PASSWORD")


def combine_exports(exports: list[Path], since: date, until: date, target: Path) -> int:
    """Write the exports' rows dated since..until into one new file.

    The Rogers export is one statement month per file, and a statement month
    can start before `since`, so rows are filtered here. All files share the
    header row; it is written once. Rows are kept exactly as Rogers wrote
    them, in file order, and an existing target is refused.
    """
    header: list[str] | None = None
    kept: list[list[str]] = []
    for export in exports:
        with export.open(newline="", encoding="utf-8-sig") as handle:
            reader = csv.reader(handle)
            file_header = next(reader, None)
            if file_header is None:
                continue
            if header is None:
                header = file_header
            elif file_header != header:
                raise RuntimeError("Rogers exports do not share one header")
            for row in reader:
                if not row:
                    continue
                try:
                    row_date = datetime.strptime(row[0], DATE_FORMAT).date()
                except ValueError as exc:
                    raise RuntimeError(
                        "Rogers export has a row with an unexpected date format"
                    ) from exc
                if since <= row_date <= until:
                    kept.append(row)
    if header is None or not kept:
        raise RuntimeError(f"Rogers export has no transactions from {since} to {until}")
    download_cli.write_rows(target, [header, *kept])
    return len(kept)


async def run_scrape(since: date, until: date, user: str, password: str) -> list[Path]:
    """Seam over the Rogers BrowserOS bridge, which owns the browser session.

    Returns one raw CSV per statement month. They sit in a private temporary
    folder.
    """
    from scripts.rogers_browseros_bridge import run_download

    return [Path(path) for path in await run_download(since, until, user, password)]


SPEC = download_cli.DownloadSpec(
    bank="Rogers Bank",
    card_type=CARD_TYPE,
    logger=logger,
    credentials=lambda: credentials(),
    scrape=lambda *args: run_scrape(*args),
    combine=combine_exports,
    target_name=lambda since, until: (
        f"rogers-{since.isoformat()}-{date.today().isoformat()}.csv"
    ),
    # The bridge raises RuntimeError with the actionable messages the README
    # troubleshooting lists; anything else is masked.
    bank_error=(RogersError, InteractiveChallengeError),
    failure_hint="check the Rogers Bank page in BrowserOS",
)
run = partial(download_cli.run, SPEC)
main = partial(download_cli.main, SPEC)


if __name__ == "__main__":
    raise SystemExit(main())
