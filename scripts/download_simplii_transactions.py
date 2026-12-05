#!/usr/bin/env python3
"""Download Simplii Visa or debit account activity through BrowserOS neo."""

import logging
import os
import tempfile
from datetime import date
from functools import partial
from pathlib import Path

from dotenv import load_dotenv

from scripts import download_cli
from scripts.browseros_common import InteractiveChallengeError
from scripts.simplii_browseros_bridge import SimpliiError
from scripts.browser_common import move_download

load_dotenv()

ACCOUNTS = {"visa": "simplii_visa", "debit": "simplii_debit"}

logger = logging.getLogger("download_simplii_transactions")


def credentials() -> tuple[str, ...]:
    return download_cli.read_env("SIMPLII_USER", "SIMPLII_PASSWORD")


def last_four_override() -> str | None:
    return os.environ.get("SIMPLII_ACCOUNT") or None


async def run_scrape(
    account: str,
    since: date,
    until: date,
    user: str,
    password: str,
    last_four: str | None,
) -> Path:
    """Seam over the Simplii BrowserOS bridge, which owns the browser session."""
    from scripts.simplii_browseros_bridge import run_download

    return Path(await run_download(account, since, until, user, password, last_four))


async def scrape(
    since: date, until: date, user: str, password: str, account: str
) -> list[Path]:
    downloaded = await run_scrape(
        account, since, until, user, password, last_four_override()
    )
    # The browser saves into its shared download folder; move the export into a
    # private one, like the other bridges, so discarding it never touches that.
    return [move_download(downloaded, Path(tempfile.mkdtemp(prefix="simplii-")))]


def combine_exports(
    exports: list[Path], since: date, until: date, target: Path, *, account: str
) -> int:
    """Simplii exports exactly the requested range: keep its one file as is."""
    (export,) = exports
    data = export.read_bytes()
    download_cli.write_private(target, data)
    return sum(1 for line in data.splitlines() if line.strip()) - 1  # minus header


SPEC = download_cli.DownloadSpec(
    bank="Simplii",
    card_type=ACCOUNTS,
    logger=logger,
    credentials=lambda: credentials(),
    scrape=scrape,
    combine=combine_exports,
    target_name=lambda since, until, account: (
        f"simplii-{account}-{since.isoformat()}-{date.today().isoformat()}.csv"
    ),
    # The bridge raises RuntimeError with the actionable messages the README
    # troubleshooting lists; anything else is masked.
    bank_error=(SimpliiError, InteractiveChallengeError),
    failure_hint="check the Simplii page in BrowserOS",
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
