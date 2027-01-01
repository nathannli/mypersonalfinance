"""Replay the shadow load and report which rows write mode would actually commit.

Mirrors TransactionProcessor._insert_transactions ordering: duplicate check first,
then deterministic resolution, then the enriched path. Reports the model's
decision and whether the current approval authorizes it, without writing.
"""

import json
import os
from dataclasses import replace
from pathlib import Path

from config import Config
from db.my_finance import MyFinanceDB
from services.categorizer_factory import build_categorizer, write_authorizers_for
from services.deterministic_categorization import (
    DeterministicOutcome,
    resolve_deterministic_choice,
)
from services.enriched_categorization import resolve_approved_packet
from services.llm_categorizer import (
    EnrichedAbstain,
    EnrichedSuggestion,
)
from services.transaction_categorization import (
    UnresolvedReason,
    build_canonical_context,
)
from services.transaction_loader import TransactionLoader

FOLDER = Path(
    os.environ.get("MPF_STATEMENT_FOLDER", str(Path.home() / "Downloads/amex"))
)
REPORT = Path(os.environ.get("MPF_SHADOW_REPORT", "/tmp/shadow-report.json"))
CARD_TYPE = "amex"


def main() -> int:
    config = Config()
    database = MyFinanceDB(debug=False)
    choices = database.get_categorization_choices()

    loader = TransactionLoader()
    rows = []
    for path in sorted(FOLDER.glob("*.csv")):
        rows.extend(loader.load(CARD_TYPE, str(path)).iter_rows(named=True))
    print(f"{len(rows)} csv rows from {FOLDER}")

    duplicate = 0
    deterministic = 0
    unresolved: list[tuple] = []
    shadow: list[dict] = []

    categorizer = None
    for row in rows:
        if database.check_if_expense_exists(
            row["date"], row["merchant"], row["cost"], CARD_TYPE
        ):
            duplicate += 1
            continue

        merchant = row["merchant"]
        cost = row["cost"]
        cc_category = row["cc_category"]

        if categorizer is None:
            # Built once, after the first non-duplicate row, so a fully
            # duplicate run still makes no provider call.
            authorizers = write_authorizers_for(
                config,
                "finance",
                database.get_categorization_choices,
                packet_resolver=resolve_approved_packet,
            )
            categorizer = build_categorizer(
                config,
                authorizers.legacy,
                authorizers.enriched,
                model=config.enriched_transaction_llm_model,
            )
            print(
                f"categorizer: mode={config.transaction_llm_mode} "
                f"enriched_authorizer={'present' if authorizers.enriched else None}"
            )

        resolution = resolve_deterministic_choice(
            card_type=CARD_TYPE,
            cc_category=cc_category,
            choices=choices,
            auto_match=lambda m=merchant: database.get_auto_match_category(m),
        )
        if resolution.outcome is not DeterministicOutcome.NO_MATCH:
            deterministic += 1
            continue

        try:
            context = build_canonical_context(
                database="finance",
                merchant=merchant,
                amount=cost,
                statement_category=cc_category,
                allowed_choices=choices,
            )
        except ValueError:
            unresolved.append((row["date"], merchant, "invalid_context"))
            continue

        packet_resolution = resolve_approved_packet(context.merchant)
        if packet_resolution.packet is None:
            unresolved.append((row["date"], merchant, str(packet_resolution.reason)))
            continue
        packet = packet_resolution.packet
        # Same binding db/my_finance.py:220 performs.
        context = replace(
            context,
            research_packet_sha256=packet.packet_sha256,
            research_packet_schema_version=packet.schema_version,
            research_packet_query_version=packet.query_version,
        )

        execution = categorizer.categorize_enriched(context, packet)
        if execution.decision is None:
            unresolved.append(
                (
                    row["date"],
                    merchant,
                    str(execution.reason or UnresolvedReason.MALFORMED),
                )
            )
            continue

        decision = execution.decision
        if isinstance(decision, EnrichedAbstain):
            unresolved.append((row["date"], merchant, "abstained"))
            continue
        if isinstance(decision, EnrichedSuggestion):
            unresolved.append((row["date"], merchant, "suggested"))
            continue

        authorized = categorizer.can_write_enriched(context, packet, decision.choice_id)
        shadow.append(
            {
                "date": row["date"],
                "merchant": context.merchant,
                "amount_minor_units": int(cost * 100),
                "cost": str(cost),
                "choice_id": decision.choice_id,
                "fingerprint": context.fingerprint,
                "authorized": authorized,
            }
        )
        print(
            f"  {row['date']} {context.merchant[:40]:40} {str(cost):>8} "
            f"-> {decision.choice_id} {'AUTH' if authorized else 'shadow'}"
        )

    print()
    print(
        f"duplicate={duplicate} deterministic={deterministic} "
        f"unresolved={len(unresolved)} shadow={len(shadow)}"
    )
    provider_calls = categorizer.provider_call_count if categorizer is not None else 0
    cache_hits = categorizer.cache_hit_count if categorizer is not None else 0
    print(f"provider calls: {provider_calls}, cache hits: {cache_hits}")

    with REPORT.open("w", encoding="utf-8") as handle:
        json.dump(
            {"shadow": shadow, "unresolved": [list(u) for u in unresolved]},
            handle,
            indent=2,
            default=str,
        )
    print(f"wrote {REPORT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
