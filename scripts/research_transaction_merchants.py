"""Research unresolved merchants with TinyFish and freeze evidence packets.

Phase one of the two-phase workflow. This is the only entry point that may call
TinyFish (V3): it discovers `finance` transactions that deterministic matching
cannot resolve, researches each distinct merchant once, and freezes a packet for
human review. Transaction loading only ever reads frozen packets and never
calls the web.

This CLI writes no expense, category, subcategory, deletion, or auto-match
rows and makes no LLM request (V4).

Usage:
    python -m scripts.research_transaction_merchants --type amex \
        --filepath ~/Downloads/amex/amex-latest.csv --database finance

    python -m scripts.research_transaction_merchants --type amex \
        --folder ~/Downloads/amex/ --database finance --refresh
"""

from __future__ import annotations

import argparse
import os
from collections.abc import Mapping, Sequence

import polars as pl
from dotenv import load_dotenv

from cli.transaction_loader_cli import TransactionLoaderCLI
from db.my_finance import MyFinanceDB
from db.parents_finance import ParentsFinanceDB
from services.research_packets import (
    PacketReviewStatus,
    PacketStatus,
    ResearchPacketError,
    ResearchRunStatus,
    load_packet,
    review_record_for,
)
from services.research_runner import (
    ResearchRunSummary,
    run_targets,
    split_targets,
    summarize,
)
from secrets_bao import load_bao_secrets
from services.tinyfish_research import (
    DEFAULT_RESEARCH_LANGUAGE,
    DEFAULT_RESEARCH_LOCATION,
    TINYFISH_API_KEY_ENV,
    TinyFishClient,
    TinyFishResearchConfig,
)
from services.transaction_loader import TransactionLoader
from utils.repo_paths import repo_root

RECORD_SEPARATOR = "-" * 72


def build_parser() -> argparse.ArgumentParser:
    parser = TransactionLoaderCLI().parser
    parser.description = (
        "Research unresolved merchants with TinyFish and freeze "
        "evidence packets for review"
    )
    parser.epilog = f"""
Two-phase workflow: this command calls TinyFish and freezes evidence;
`scripts/load_transactions.py` only reads frozen packets.

Requires {TINYFISH_API_KEY_ENV} in the repository .env. Each database keeps its
own packets and review decisions.

Usage Examples:

  Research every unresolved merchant in a folder:
    python -m scripts.research_transaction_merchants --type amex \\
        --folder ~/Downloads/amex/ --database finance

  Re-research and replace existing packets:
    python -m scripts.research_transaction_merchants --type amex \\
        --folder ~/Downloads/amex/ --database finance --refresh
"""
    parser.add_argument(
        "--refresh",
        action="store_true",
        help=(
            "Re-research merchants that already have a packet. A successful "
            "refresh replaces the packet and returns it to pending review; a "
            "failed refresh keeps the existing packet and its approval."
        ),
    )
    return parser


def resolve_api_key() -> str:
    """Read the TinyFish key from .env or Bao, lazily (V39, V48).

    Only this entry point reads or validates this key. It is deliberately never
    resolved during Config construction, so the load, cron, and gold-validation
    paths keep working with no TinyFish credentials at all.
    """

    root = repo_root()
    load_dotenv(root / ".env")
    load_bao_secrets((TINYFISH_API_KEY_ENV,))
    key = os.environ.get(TINYFISH_API_KEY_ENV, "")
    if not key.strip():
        raise ValueError(
            f"{TINYFISH_API_KEY_ENV} is required to research merchants. "
            f"Add it to {root / '.env'}."
        )
    return key.strip()


def load_rows(card_type: str, files: Sequence[str | None]) -> list[Mapping]:
    """Read every requested input through the same path the loader uses."""

    loader = TransactionLoader()
    rows: list[Mapping] = []
    for file_path in files:
        frame: pl.DataFrame = loader.load(card_type, file_path)
        rows.extend(frame.iter_rows(named=True))
    return rows


def coverage_line(packet_ids: Sequence[str], database: str = "finance") -> str:
    """Count this run's packets by review state.

    A packet is pending only when it is reviewable *and* no record binds its
    exact hash. A failure packet is never reviewable (V55), and a record that
    no longer binds the current hash does not decide it (V52) — a superseded
    approval must read as pending, not as approved.
    """
    approved = rejected = pending = failed = 0
    for packet_id in packet_ids:
        try:
            packet = load_packet(packet_id, database=database)
        except ResearchPacketError:
            # A packet that cannot be read cannot be reviewed either.
            failed += 1
            continue
        if packet.status is PacketStatus.FAILED:
            failed += 1
            continue
        record = review_record_for(packet_id, database=database)
        if record is None or record.packet_sha256 != packet.packet_sha256:
            pending += 1
        elif record.status is PacketReviewStatus.APPROVED:
            approved += 1
        else:
            rejected += 1
    return (
        f"packets this run: {len(packet_ids)} "
        f"(pending review {pending}, approved {approved}, rejected {rejected}, "
        f"failed {failed})"
    )


def print_summary(summary: ResearchRunSummary) -> None:
    """Report the run without leaking credentials or raw page content (V34)."""

    print(f"\n{RECORD_SEPARATOR}")
    print(f"Research run: {summary.status.value.upper()}")
    print(RECORD_SEPARATOR)
    print(f"  targets       : {summary.total}")
    print(f"  reused        : {summary.reused} (valid packet already present)")
    print(f"  researched    : {summary.researched}")
    print(f"  refreshed     : {summary.refreshed}")
    print(f"  failed        : {summary.failed}")

    if summary.failures:
        print("\nFailures:")
        for result in summary.failures:
            reason = result.failure_reason.value if result.failure_reason else "unknown"
            print(
                f"  {result.normalized_merchant}: "
                f"{result.operation.value} failed ({reason})"
            )

    if summary.refresh_failures:
        print("\nRefresh failures (existing evidence left intact, V60):")
        for result in summary.refresh_failures:
            reason = result.failure_reason.value if result.failure_reason else "unknown"
            print(
                f"  {result.normalized_merchant}: {reason}"
                + (
                    " (previous packet preserved)"
                    if result.preserved_previous_packet
                    else ""
                )
            )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    # Reuse the loader's own acceptance rules so the two commands cannot drift.
    loader_cli = TransactionLoaderCLI()
    try:
        loader_cli._validate_arguments(args.type, args.filepath, args.folder)
        files = loader_cli._build_file_list(args.type, args.filepath, args.folder)
    except ValueError as error:
        print(f"ERROR: {error}")
        return 1

    try:
        api_key = resolve_api_key()
    except ValueError as error:
        print(f"ERROR: {error}")
        return 1

    print(f"Reading {args.type} input...")
    try:
        rows = load_rows(args.type, files)
    except Exception as error:  # noqa: BLE001 - an input failure fails the run
        print(f"ERROR: could not read input: {error}")
        return 1
    print(f"Read {len(rows)} rows from {len(files)} input(s)")

    parents = args.database == "parents_finance"
    # The flag follows every command hint, so a parents run is never reviewed
    # or categorized against the finance store.
    database_flag = " --database parents_finance" if parents else ""
    print(f"Loading {args.database} taxonomy...")
    database = (ParentsFinanceDB if parents else MyFinanceDB)(debug=False)
    choices = database.get_categorization_choices()

    # Read-only discovery: rows the deterministic resolver cannot place (V4).
    targets, manual = split_targets(
        rows,
        card_type=args.type,
        choices=choices,
        auto_match=database.get_auto_match_category,
        database=args.database,
        reference_choice_factory=database.reference_choice,
        statement_choice_factory=database.statement_choice,
    )
    print(f"Discovered {len(targets)} distinct unresolved merchant(s)")
    if manual:
        print(f"Held for manual categorization ({len(manual)}), never researched:")
        for merchant in manual:
            print(f"  - {merchant}")
        print(
            "Categorize each transfer with: python -m scripts.categorize_etransfers"
            f"{database_flag} (same --type and statement inputs)"
        )

    if not targets:
        summary = summarize(())
        print_summary(summary)
        print("\nNothing to research.")
        return summary.exit_code

    config = TinyFishResearchConfig(
        api_key=api_key,
        location=DEFAULT_RESEARCH_LOCATION,
        language=DEFAULT_RESEARCH_LANGUAGE,
    )
    client = TinyFishClient(config)

    print(f"Researching {len(targets)} merchant(s)...\n")
    results = run_targets(
        targets,
        client=client,
        refresh=bool(args.refresh),
        database=args.database,
    )
    summary = summarize(results)
    print_summary(summary)

    packet_ids = [result.packet_id for result in results]
    print(f"\n{coverage_line(packet_ids, args.database)}")
    if summary.status is not ResearchRunStatus.FAILED:
        print(
            f"\nReview with: python -m scripts.review_transaction_research{database_flag} "
            "(approve or reject each exact packet hash before it can be used)"
        )
    print(f"{RECORD_SEPARATOR}")

    if client.circuit_open:
        reason = client.circuit_reason
        print(
            f"\nTinyFish circuit opened"
            f"{f' ({reason.value})' if reason else ''}; "
            "remaining merchants were not requested."
        )

    return summary.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
