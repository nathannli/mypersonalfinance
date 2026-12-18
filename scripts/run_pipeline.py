"""Run the mypersonalfinance statement pipeline, one stage at a time.

Stages, in order:

    download   fetch `latest` and the previous calendar month from Amex
    research   TinyFish research for merchants deterministic matching cannot resolve
    review     you approve or reject each frozen packet
    gate       validate the gold set, but only when it is stale
    load       insert into Postgres, after you type WRITE

A bare run does all five. It stops twice for you: at `review`, which is a human
judgement, and at the WRITE prompt, which is the only thing that mutates
Postgres. The gold gate is skipped when the gold set still matches the packets
on disk, since that is the normal case; pass `--always-gate` to force it.

Nothing here invents an answer to a question only you can answer: the review
keys, the gold expectations, and whether to write.
"""

import argparse
import os
import subprocess
import sys
from datetime import date
from pathlib import Path

STAGES = ("download", "research", "review", "gate", "load")


def _repo_root() -> str:
    """Locate the mypersonalfinance checkout, or fail with a usable message."""

    candidates = [
        os.environ.get("MPF_REPO", ""),
        os.getcwd(),
        os.path.join(
            os.environ.get("PERSONAL_CODE_PATH", os.path.expanduser("~/data/personal")),
            "mypersonalfinance",
        ),
    ]
    for candidate in candidates:
        if candidate and os.path.isdir(os.path.join(candidate, "services")):
            return candidate
    raise SystemExit(
        "Cannot find the mypersonalfinance checkout. Set MPF_REPO, or run from "
        "the repo root."
    )


sys.path.insert(0, _repo_root())

REPO = Path(_repo_root())
STATEMENT_DIR = Path(
    os.environ.get("MPF_STATEMENT_FOLDER", str(Path.home() / "Downloads/amex"))
)
DATABASE = os.environ.get("MPF_DATABASE", "finance")
SEPARATOR = "-" * 78


def run(command: list[str], *, env: dict | None = None) -> int:
    """Run one stage in the repo, inheriting the terminal."""

    print(f"\n$ {' '.join(command)}")
    return subprocess.call(command, cwd=REPO, env=env)


def uv(*args: str) -> list[str]:
    return ["uv", "run", "python", *args]


# --------------------------------------------------------------------------
# status
# --------------------------------------------------------------------------


def gold_state() -> tuple[bool, int, int, int, str]:
    """Is the gold set still bound to the packets on disk, and how big is it?

    Returns `(fresh, cases, selects, abstains, message)`. `fresh` is False when
    the set cannot be loaded, which is what a refresh or a new taxonomy does to
    it. `message` carries the reason when it is not fresh.
    """

    from db.my_finance import MyFinanceDB
    from services.enriched_categorization import resolve_approved_packet
    from services.transaction_llm_approval import (
        ApprovalError,
        load_enriched_gold_cases,
    )

    choices = MyFinanceDB(debug=False).get_categorization_choices()
    try:
        cases = load_enriched_gold_cases(
            DATABASE, choices, packet_resolver=resolve_approved_packet
        )
    except ApprovalError as error:
        return False, 0, 0, 0, str(error)
    selects = sum(1 for case in cases if case.expected_action == "select")
    abstains = sum(1 for case in cases if case.expected_action == "abstain")
    return True, len(cases), selects, abstains, ""


def status() -> int:
    """Report where the pipeline stands without changing anything."""

    from db.my_finance import MyFinanceDB
    from services.research_packets import (
        list_packet_ids,
        load_packet,
        review_record_for,
    )

    print(SEPARATOR)
    print("mypersonalfinance pipeline status")
    print(SEPARATOR)

    stored = pending = approved = rejected = failed = 0
    for packet_id in list_packet_ids():
        stored += 1
        packet = load_packet(packet_id)
        if packet.status.value == "failed":
            failed += 1
            continue
        record = review_record_for(packet_id)
        if record is None or record.packet_sha256 != packet.packet_sha256:
            pending += 1
        elif record.status.value == "approved":
            approved += 1
        else:
            rejected += 1
    print(
        f"  packets    : {stored} stored, {pending} pending review, "
        f"{approved} approved, {rejected} rejected, {failed} failed"
    )

    choices = MyFinanceDB(debug=False).get_categorization_choices()
    print(f"  taxonomy   : {len(choices)} choice(s)")

    fresh, cases, selects, abstains, message = gold_state()
    if fresh:
        print(
            f"  gold       : {cases} case(s) loadable, {selects} select, {abstains} abstain"
        )
    else:
        print(f"  gold       : STALE, {message}")
        print("               run stage 'gate'; it rebinds before validating")
        return 1

    if STATEMENT_DIR.is_dir():
        from services.transaction_loader import statement_files

        try:
            files = statement_files(str(STATEMENT_DIR))
            print(f"  statements : {len(files)} file(s) in {STATEMENT_DIR}")
        except ValueError as error:
            print(f"  statements : {error}")
    else:
        print(f"  statements : {STATEMENT_DIR} does not exist, run stage 'download'")

    print(
        f"  expenses   : {MyFinanceDB(debug=False).select('select count(*) from expenses')[0][0]}"
    )
    print(SEPARATOR)
    return 0


# --------------------------------------------------------------------------
# stages
# --------------------------------------------------------------------------


def previous_month(today: date) -> str:
    """The calendar month before `today`, as YYYY-MM."""

    return f"{today.year - (1 if today.month == 1 else 0)}-{(today.month - 2) % 12 + 1:02d}"


def stage_download(*, months: list[str] | None) -> int:
    print("== stage: download ==")
    # The browser daemon binds a unix socket, and macOS caps sun_path at 104
    # bytes. A long TMPDIR on this machine overflows it, so shorten it first.
    os.environ.setdefault("BROWSE_DAEMON_DIR", "/tmp/bd")
    Path("/tmp/bd").mkdir(parents=True, exist_ok=True)
    STATEMENT_DIR.mkdir(parents=True, exist_ok=True)

    requested = months or ["latest", previous_month(date.today())]
    print(f"months: {' '.join(requested)}")
    return run(
        uv(
            "-m",
            "scripts.download_amex_transactions",
            "--output-dir",
            str(STATEMENT_DIR),
            "--database",
            DATABASE,
            "--months",
            *requested,
        )
    )


def stage_research(*, refresh: bool) -> int:
    print("== stage: research ==")
    command = uv(
        "-m",
        "scripts.research_transaction_merchants",
        "--type",
        "amex",
        "--folder",
        str(STATEMENT_DIR),
        "--database",
        "finance",
    )
    if refresh:
        command.append("--refresh")
    else:
        print(
            "note: without --refresh, a merchant that already has a packet is "
            "reused and its approval survives. A refresh returns every packet to "
            "pending and invalidates the enriched gold set."
        )
    return run(command)


def stage_review() -> int:
    print("== stage: review ==")
    print(
        "This stage is interactive and records a decision per packet.\n"
        "Keys: a approve, r reject (reason required), s skip, q quit.\n"
    )
    code = run(
        uv(
            "-m",
            "scripts.review_transaction_research",
            "--interactive",
            "--type",
            "amex",
            "--folder",
            str(STATEMENT_DIR),
        )
    )
    if code == 0:
        print("\nreview finished. Check the summary above, then run stage 'gate'.")
    return code


def stage_gate(*, skip_rebind: bool, always: bool) -> int:
    print("== stage: gate ==")
    fresh, cases, selects, abstains, message = gold_state()
    if fresh and not always:
        print(
            f"gold set is current: {cases} case(s) bound to the packets on disk "
            f"({selects} select, {abstains} abstain). Skipping validation."
        )
        print("pass --always-gate to run the 3 passes anyway.")
        return 0

    if not fresh:
        print(f"gold set is stale: {message}")
        if skip_rebind:
            return 1
        # A stale gold set almost always means a refresh moved the packet hashes.
        print("\nrebinding the gold set to the current packets")
        if run([sys.executable, "-m", "scripts.rebind_gold"]) != 0:
            return 1
        if not gold_state()[0]:
            print("still stale after rebinding")
            return 1

    print(
        "\nvalidating: 3 passes over every case, one fresh model call each.\n"
        "Long. If you need to detach, run:\n"
        "  python scripts/launch_detached.py /tmp/gold-gate.log -- \\\n"
        "    uv run python -m scripts.validate_transaction_llm_gold "
        "--database finance --enriched"
    )
    return run(
        uv(
            "-m",
            "scripts.validate_transaction_llm_gold",
            "--database",
            "finance",
            "--enriched",
        )
    )


def stage_load(*, shadow: bool) -> int:
    print("== stage: load ==")
    command = uv(
        "-m",
        "scripts.load_transactions",
        "--type",
        "amex",
        "--folder",
        str(STATEMENT_DIR),
        "--database",
        DATABASE,
    )
    if shadow:
        print(
            "shadow mode: LLM decisions are recorded but never written.\n"
            "audit first if you want to know what write mode would commit:\n"
            "  python scripts/shadow_audit.py\n"
            "  TRANSACTION_LLM_MODE=write python scripts/auth_audit.py\n"
        )
        return run(command)

    print("WRITE MODE: this inserts categorized expenses into Postgres.")
    answer = input("  type WRITE to proceed: ").strip()
    if answer != "WRITE":
        print("aborted, nothing was written")
        return 1
    env = dict(os.environ, TRANSACTION_LLM_MODE="write")
    return run(command, env=env)


STAGE_FUNCS = {
    "download": stage_download,
    "research": stage_research,
    "review": stage_review,
    "gate": stage_gate,
    "load": stage_load,
}


# --------------------------------------------------------------------------
# cli
# --------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Stages run in this order and each can be named on its own:

  download   fetch `latest` and the previous calendar month from Amex
  research   TinyFish research for merchants deterministic matching cannot resolve
  review     you approve or reject each frozen packet
  gate       validate the gold set, but only when it is stale
  load       insert into Postgres, after you type WRITE

A bare run does all five and stops twice for you: at review, and at the WRITE
prompt.

Examples:

  the whole thing
    python run_pipeline.py

  front of the pipeline only, then stop
    python run_pipeline.py --stages download,research

  rehearse the load without writing
    python run_pipeline.py --stages load --shadow

  force the 3-pass gold validation even when the gold set is current
    python run_pipeline.py --stages gate --always-gate

  re-research everything and accept that approvals and the gold set reset
    python run_pipeline.py --stages research --refresh
""",
    )
    parser.add_argument(
        "--stages",
        default=",".join(STAGES),
        help=(
            "Comma-separated stages to run, in pipeline order regardless of the "
            f"order given. One of: {', '.join(STAGES)}. Default: all of them"
        ),
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Report the pipeline state and exit, changing nothing",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help=(
            "Re-research merchants that already have a packet. A successful "
            "refresh returns it to pending review and invalidates the gold set."
        ),
    )
    parser.add_argument(
        "--months",
        nargs="+",
        metavar="YYYY-MM|latest",
        help="Download these instead of `latest` plus the previous calendar month",
    )
    parser.add_argument(
        "--shadow",
        action="store_true",
        help=(
            "Run the load stage without writing LLM decisions. Deterministic "
            "matches and deletes still write; shadow mode is not a dry run."
        ),
    )
    parser.add_argument(
        "--always-gate",
        action="store_true",
        help="Run the 3-pass gold validation even when the gold set is current",
    )
    parser.add_argument(
        "--skip-rebind",
        action="store_true",
        help="Run the gold gate without rebinding a stale gold set first",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.status:
        return status()

    requested = [stage.strip() for stage in args.stages.split(",") if stage.strip()]
    unknown = [stage for stage in requested if stage not in STAGES]
    if unknown:
        print(f"ERROR: unknown stage(s): {', '.join(unknown)}")
        print(f"choose from: {', '.join(STAGES)}")
        return 1
    if not requested:
        print("ERROR: --stages named nothing")
        return 1

    ordered = [stage for stage in STAGES if stage in requested]
    print(f"stages: {' -> '.join(ordered)}")
    if args.shadow and "load" not in ordered:
        print("note: --shadow has no effect without the load stage")

    for stage in ordered:
        if stage == "download":
            code = stage_download(months=args.months)
        elif stage == "research":
            code = stage_research(refresh=args.refresh)
        elif stage == "review":
            code = stage_review()
        elif stage == "gate":
            code = stage_gate(skip_rebind=args.skip_rebind, always=args.always_gate)
        else:
            code = stage_load(shadow=args.shadow)
        if code != 0:
            print(f"\nstage '{stage}' failed with exit {code}; stopping.")
            return code
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
