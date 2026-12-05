#!/usr/bin/env python3
"""Download Triangle (Canadian Tire) Mastercard activity without loading transactions."""

import argparse
import asyncio
import csv
import logging
import os
import re
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

from sources.csv.canadian_tire import CanadianTireStatement

from scripts.browser_common import loader_command, validate_download
from scripts.download_rogers_transactions import discard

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


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument(
        "--database", choices=("finance", "parents_finance"), required=True
    )
    parser.add_argument(
        "--since", type=date.fromisoformat, required=True, metavar="YYYY-MM-DD"
    )
    parser.add_argument("--until", type=date.fromisoformat, metavar="YYYY-MM-DD")
    return parser.parse_args(argv)


def credentials() -> tuple[str, str]:
    values = tuple(
        os.environ.get(name, "") for name in ("TRIANGLE_USER", "TRIANGLE_PASSWORD")
    )
    if not all(values):
        raise RuntimeError(
            "TRIANGLE_USER and TRIANGLE_PASSWORD must be configured locally"
        )
    return values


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
    target.parent.mkdir(parents=True, exist_ok=True)
    created = False
    try:
        with target.open("x", newline="", encoding="utf-8") as handle:
            created = True
            os.chmod(target, 0o600)
            writer = csv.writer(handle, lineterminator="\r\n")
            writer.writerows([["MY ACCOUNT TRANSACTIONS"], HEADER, *kept])
    except BaseException:
        if created:
            target.unlink(missing_ok=True)
        raise
    return len(kept)


async def run_scrape(since: date, until: date, user: str, password: str) -> list[Path]:
    from scripts.triangle_browseros_bridge import run_download

    return await run_download(since, until, user, password)


def run(
    output_dir: Path, database: str, since: date, until: date | None = None
) -> Path:
    until = until or date.today()
    if until < since:
        raise ValueError("--until must not be earlier than --since")
    if database not in ("finance", "parents_finance"):
        raise ValueError("Unsupported database")
    output_dir = output_dir.expanduser().resolve()
    if output_dir.is_relative_to(Path(__file__).resolve().parents[1]):
        raise ValueError("Keep --output-dir outside the repository")
    target = output_dir / f"triangle-{since.isoformat()}-{until.isoformat()}.csv"
    if target.exists():
        raise FileExistsError(f"Refusing to overwrite existing file: {target}")
    user, password = credentials()
    logger.warning(PENDING_WARNING)
    try:
        exports = asyncio.run(run_scrape(since, until, user, password))
    except KeyboardInterrupt:
        raise
    except Exception as exc:
        from scripts.triangle_browseros_bridge import TriangleError

        if isinstance(exc, TriangleError):
            raise
        raise RuntimeError(
            "Triangle browser download failed; check the Triangle sign-in/details page and rerun"
        ) from None
    try:
        rows = combine_exports(exports, since, until, target)
    finally:
        discard(exports)
    try:
        validate_download(target, "canadian_tire")
        # Decimal costs are finite by construction; combine_exports checked the text.
        if not CanadianTireStatement(str(target)).get_df()["cost"].dtype.is_numeric():
            raise ValueError("Triangle parsed cost must be numeric")
    except BaseException:
        target.unlink(missing_ok=True)
        raise RuntimeError("Downloaded Triangle CSV failed parser validation") from None
    logger.info("Downloaded Triangle activity: %s (%s rows)", target, rows)
    logger.info("Load manually: %s", loader_command(target, database, "canadian_tire"))
    return target


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(name)s: %(message)s")
    args = parse_args(argv)
    try:
        run(args.output_dir, args.database, args.since, args.until)
    except KeyboardInterrupt:
        logger.warning("Interrupted.")
        return 130
    except Exception as exc:
        logger.error("ERROR: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
