#!/usr/bin/env python3
"""One command skeleton for the BrowserOS bank downloaders.

Each bank module describes itself with a `DownloadSpec`; `run` does the rest in
one order for every bank: check the range, the database and the output folder,
read credentials, run the browser, write the statement owner-only, discard the
raw exports, validate with the bank's parser, and print the loader command.
"""

import argparse
import asyncio
import csv
import io
import logging
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import polars as pl

from scripts.browser_common import discard, loader_command, validate_download
from secrets_bao import load_bao_secrets
from sources.registry import get_card_class

DATABASES = ("finance", "parents_finance")
REPOSITORY = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class DownloadSpec:
    """What one bank's downloader adds to the skeleton.

    `credentials`, `scrape` and `combine` are called at run time, so a bank
    passes `lambda: credentials()` when tests patch that module-level name.
    Banks whose `card_type` maps `--account` choices to card types receive
    `account=` in `scrape`, `combine` and `target_name`.
    """

    bank: str
    card_type: str | dict[str, str]
    logger: logging.Logger
    credentials: Callable[[], tuple[str, ...]]
    scrape: Callable[..., Awaitable[list[Path]]]
    combine: Callable[..., int]
    target_name: Callable[..., str]
    bank_error: type[Exception] | tuple[type[Exception], ...]
    failure_hint: str
    extra_checks: Callable[[date, date], None] | None = None
    warnings: tuple[str, ...] = ()


def read_env(*names: str) -> tuple[str, ...]:
    load_bao_secrets(names)
    values = tuple(os.environ.get(name, "") for name in names)
    if not all(values):
        listed = " and ".join(filter(None, [", ".join(names[:-1]), names[-1]]))
        raise RuntimeError(f"{listed} must be configured locally")
    return values


def write_private(target: Path, data: bytes) -> None:
    """Create `target` owner-only, then write; never overwrite or leave a part."""
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise FileExistsError(f"Refusing to overwrite existing file: {target}")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
    except BaseException:
        target.unlink(missing_ok=True)
        raise


def write_rows(target: Path, rows: list[list[str]]) -> None:
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerows(rows)
    write_private(target, buffer.getvalue().encode())


def check_cost(target: Path, card_type: str) -> None:
    cost = get_card_class(card_type)(str(target)).get_df()["cost"]
    if cost.dtype == pl.String:  # simplii_debit keeps amounts as padded text
        cost = cost.str.strip_chars().replace("", None).cast(pl.Float64)
    if not cost.dtype.is_numeric() or (
        cost.dtype.is_float() and not cost.is_finite().all()
    ):
        raise ValueError("parsed cost must be numeric and finite")


def run(
    spec: DownloadSpec,
    output_dir: Path,
    database: str,
    since: date,
    until: date | None = None,
    account: str | None = None,
    show_browser_error: bool = False,
) -> Path:
    until = until or date.today()
    if until < since:
        raise ValueError("--until must not be earlier than --since")
    if spec.extra_checks:
        spec.extra_checks(since, until)
    if database not in DATABASES:
        raise ValueError("Unsupported database")
    output_dir = output_dir.expanduser().resolve()
    if output_dir.is_relative_to(REPOSITORY):
        raise ValueError("Keep --output-dir outside the repository")
    by_account = {"account": account} if isinstance(spec.card_type, dict) else {}
    card_type = spec.card_type[account] if by_account else spec.card_type
    target = output_dir / spec.target_name(since, until, **by_account)
    if target.exists():
        raise FileExistsError(f"Refusing to overwrite existing file: {target}")
    secrets = spec.credentials()
    for warning in spec.warnings:
        spec.logger.warning(warning)
    spec.logger.info(
        "Downloading %s activity from %s to %s...", spec.bank, since, until
    )
    try:
        exports = asyncio.run(spec.scrape(since, until, *secrets, **by_account))
    except spec.bank_error:
        raise
    except Exception as exc:
        # The raw text can carry page content, so it prints only on request.
        detail = f" ({type(exc).__name__}: {exc})" if show_browser_error else ""
        raise RuntimeError(
            f"{spec.bank} browser download failed; {spec.failure_hint} and rerun"
            + detail
        ) from None
    try:
        rows = spec.combine(exports, since, until, target, **by_account)
    finally:
        discard(exports)
    try:
        validate_download(target, card_type)
        check_cost(target, card_type)
    except BaseException:
        target.unlink(missing_ok=True)
        raise RuntimeError(
            f"Downloaded {spec.bank} CSV failed parser validation"
        ) from None
    spec.logger.info("Downloaded %s activity: %s (%s rows)", spec.bank, target, rows)
    spec.logger.info("Load manually: %s", loader_command(target, database, card_type))
    return target


def parser(spec: DownloadSpec) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=f"Download {spec.bank} account activity without loading it"
    )
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--database", choices=DATABASES, required=True)
    if isinstance(spec.card_type, dict):
        parser.add_argument("--account", choices=tuple(spec.card_type), required=True)
    parser.add_argument(
        "--since",
        type=date.fromisoformat,
        required=True,
        metavar="YYYY-MM-DD",
        help="Oldest transaction date to keep",
    )
    parser.add_argument(
        "--until",
        type=date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="Newest transaction date to keep (default: today)",
    )
    parser.add_argument(
        "--show-browser-error",
        action="store_true",
        help="Print the raw browser error on failure (may include page text)",
    )
    return parser


def main(spec: DownloadSpec, argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s-%(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    args = parser(spec).parse_args(argv)
    try:
        run(
            spec,
            args.output_dir,
            args.database,
            args.since,
            args.until,
            getattr(args, "account", None),
            args.show_browser_error,
        )
    except KeyboardInterrupt:
        spec.logger.warning("Interrupted.")
        return 130
    except Exception as exc:
        spec.logger.error("ERROR: %s", exc)
        return 1
    return 0
