#!/usr/bin/env python3
"""Download Wealthsimple TFSA and RRSP contributions through BrowserOS neo."""

import argparse
import asyncio
import logging
import shlex
from datetime import date
from pathlib import Path

from scripts.browser_common import discard, move_download
from scripts.download_wealthsimple_transactions import credentials
from scripts.wealthsimple_browseros_bridge import run_contributions_export
from services.registered_contributions import FIRST_TAX_YEAR, parse_export, reconcile

logger = logging.getLogger("download_wealthsimple_contributions")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Download Wealthsimple contributions without loading them"
    )
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument(
        "--start-year",
        type=int,
        default=FIRST_TAX_YEAR,
        help=(
            f"Oldest tax year to include (default {FIRST_TAX_YEAR}); "
            "the export runs from January 1 of that year through today"
        ),
    )
    return parser.parse_args(argv)


def run(output_dir: Path, start_year: int = FIRST_TAX_YEAR) -> Path:
    today = date.today()
    if start_year < FIRST_TAX_YEAR:
        raise ValueError(
            f"Tax years before {FIRST_TAX_YEAR} are not supported in one export"
        )
    if start_year > today.year:
        raise ValueError("The start year cannot be in the future")
    name = f"ws-contributions-{date.today().isoformat()}.csv"
    target = output_dir.expanduser().resolve() / name
    if target.exists():
        raise FileExistsError(f"Refusing to overwrite existing file: {target}")
    export, totals = asyncio.run(
        run_contributions_export(
            *credentials(),
            start_date=date(start_year, 1, 1),
            end_date=today,
        )
    )
    try:
        unverified = reconcile(parse_export(export), totals)
        saved = move_download(export, output_dir, name)
    finally:
        discard([export])
    logger.info("Matches Wealthsimple's totals: %s", ", ".join(totals))
    if unverified:
        logger.warning(
            "%d contributions fall outside Wealthsimple's window and are unverified",
            len(unverified),
        )
    command = shlex.join(
        [
            *"uv run --frozen python -m scripts.load_registered_contributions".split(),
            "--filepath",
            str(saved),
        ]
    )
    logger.info("Load manually: %s", command)
    return saved


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s-%(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    args = parse_args(argv)
    try:
        run(args.output_dir, args.start_year)
    except KeyboardInterrupt:
        logger.warning("Interrupted.")
        return 130
    except Exception as exc:
        logger.error("ERROR: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
