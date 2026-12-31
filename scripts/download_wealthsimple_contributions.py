#!/usr/bin/env python3
"""Download Wealthsimple TFSA, RRSP and FHSA contributions through BrowserOS neo."""

import argparse
import asyncio
import logging
import shlex
from datetime import date
from pathlib import Path

from scripts.browser_common import discard, move_download
from scripts.download_wealthsimple_transactions import credentials
from scripts.wealthsimple_browseros_bridge import run_contributions_export
from services.registered_contributions import parse_export, reconcile

logger = logging.getLogger("download_wealthsimple_contributions")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Download Wealthsimple contributions without loading them"
    )
    parser.add_argument("--output-dir", type=Path, required=True)
    return parser.parse_args(argv)


def run(output_dir: Path) -> Path:
    name = f"ws-contributions-{date.today().isoformat()}.csv"
    target = output_dir.expanduser().resolve() / name
    if target.exists():
        raise FileExistsError(f"Refusing to overwrite existing file: {target}")
    export, totals = asyncio.run(run_contributions_export(*credentials()))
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
        run(args.output_dir)
    except KeyboardInterrupt:
        logger.warning("Interrupted.")
        return 130
    except Exception as exc:
        logger.error("ERROR: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
