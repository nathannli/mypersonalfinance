"""Rebind enriched gold cases to the current approved packet hashes.

Preserves merchant, amount, statement_category, expected action, and expected
choice. Replaces only research_packet_sha256, packet versions, and the
packet-bound fingerprint. Drops cases whose packet is not currently approved,
because load_enriched_gold_cases rejects the whole file otherwise.

``--database`` (default finance) selects whose cases are rebound. The other
database's cases in the same gold file are left exactly as they were.
"""

import argparse
import json
import os
from functools import partial
from pathlib import Path

from db.my_finance import MyFinanceDB
from db.parents_finance import ParentsFinanceDB
from services.enriched_categorization import resolve_approved_packet
from services.research_packets import (
    RESEARCH_QUERY_VERSION,
    RESEARCH_SCHEMA_VERSION,
)
from services.transaction_categorization import (
    CanonicalContext,
    canonicalize_choices,
)
from services.transaction_llm_approval import (
    ENRICHED_GOLD_CASE_FIELDS,
    parse_enriched_gold_cases,
)
from utils.repo_paths import private_gold_path

GOLD = private_gold_path()
BACKUP = Path(os.environ.get("MPF_GOLD_BACKUP", "/tmp/gold-before-rebind.json"))


DATABASES = {
    "finance": (MyFinanceDB, "subcategory_id"),
    "parents_finance": (ParentsFinanceDB, "subcategory_id"),
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--database", choices=sorted(DATABASES), default="finance")
    database = parser.parse_args(argv).database
    database_class, id_field = DATABASES[database]
    # finance calls the resolver bare, so this also runs on a checkout whose
    # resolver takes no database.
    resolve = (
        resolve_approved_packet
        if database == "finance"
        else partial(resolve_approved_packet, database=database)
    )

    document = json.loads(GOLD.read_text(encoding="utf-8"))
    all_cases = document["cases"]
    raw_cases = [raw for raw in all_cases if raw.get("database") == database]

    # Parse first so a malformed file is rejected before anything is written.
    before = parse_enriched_gold_cases(document, database)
    print(f"parsed {len(before)} {database} case(s) from {GOLD.name}")

    choices = database_class(debug=False).get_categorization_choices()
    canonical_choices = canonicalize_choices(database, choices)
    choice_ids = {row[id_field] for row in canonical_choices}
    print(f"live taxonomy: {len(canonical_choices)} choice(s)")

    rebind_plan: list[tuple[dict, str, str, str]] = []
    dropped: list[tuple[str, str]] = []
    seen_fingerprints: dict[str, str] = {}

    for raw, case in zip(raw_cases, before, strict=True):
        merchant = raw["merchant"]
        resolution = resolve(merchant)
        if resolution.packet is None:
            dropped.append((merchant, str(resolution.reason)))
            continue

        packet = resolution.packet
        if (
            packet.schema_version != RESEARCH_SCHEMA_VERSION
            or packet.query_version != RESEARCH_QUERY_VERSION
        ):
            dropped.append((merchant, "packet version drift"))
            continue

        choice_id = case.expected_choice_id
        if choice_id is not None and choice_id not in choice_ids:
            dropped.append(
                (merchant, f"expected_choice_id {choice_id} is not in the taxonomy")
            )
            continue

        context = CanonicalContext(
            database=case.database,
            merchant=case.merchant,
            amount_minor_units=case.amount_minor_units,
            statement_category=case.statement_category,
            allowed_choices=canonical_choices,
            research_packet_sha256=packet.packet_sha256,
            research_packet_schema_version=packet.schema_version,
            research_packet_query_version=packet.query_version,
        )
        fingerprint = context.fingerprint
        if fingerprint in seen_fingerprints:
            dropped.append(
                (
                    merchant,
                    f"fingerprint collides with {seen_fingerprints[fingerprint]}",
                )
            )
            continue
        seen_fingerprints[fingerprint] = merchant

        rebind_plan.append((raw, packet.packet_sha256, fingerprint, merchant))

    print(f"\nrebind {len(rebind_plan)}, drop {len(dropped)}")
    for merchant, reason in dropped:
        print(f"  DROP  {merchant}: {reason}")

    changed = 0
    for raw, sha256, fingerprint, merchant in rebind_plan:
        if (
            raw["research_packet_sha256"] == sha256
            and raw["fingerprint"] == fingerprint
        ):
            continue
        changed += 1
        raw["research_packet_sha256"] = sha256
        raw["packet_schema_version"] = RESEARCH_SCHEMA_VERSION
        raw["packet_query_version"] = RESEARCH_QUERY_VERSION
        raw["fingerprint"] = fingerprint
    print(
        f"\n{changed} case(s) rewritten, {len(rebind_plan) - changed} already current"
    )

    kept = [raw for raw, *_ in rebind_plan]
    for raw in kept:
        assert set(raw) == ENRICHED_GOLD_CASE_FIELDS, raw["merchant"]
    kept_ids = {id(raw) for raw in kept}
    document["cases"] = [
        raw
        for raw in all_cases
        if raw.get("database") != database or id(raw) in kept_ids
    ]

    BACKUP.write_text(
        json.dumps(
            json.loads(GOLD.read_text(encoding="utf-8")), indent=2, sort_keys=True
        )
        + "\n",
        encoding="utf-8",
    )
    print(f"backup of the original written to {BACKUP}")

    temporary = GOLD.with_name(f".{GOLD.name}.rebind.tmp")
    temporary.write_text(
        json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    temporary.replace(GOLD)
    print(f"rewrote {GOLD} with {len(kept)} case(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
