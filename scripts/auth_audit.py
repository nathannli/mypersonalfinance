"""Split the recorded shadow rows into authorized and unauthorized.

Reads the shadow report (MPF_SHADOW_REPORT, default /tmp/shadow-report.json),
rebuilds each packet-bound context exactly as db/my_finance.py does, and asks the
current write authorizer. No provider call, no database write.
"""

import json
import os
from collections import defaultdict
from dataclasses import replace
from pathlib import Path

from config import Config
from db.my_finance import MyFinanceDB
from services.categorizer_factory import write_authorizers_for
from services.enriched_categorization import resolve_approved_packet
from services.transaction_categorization import build_canonical_context


def main() -> int:
    config = Config()
    database = MyFinanceDB(debug=False)
    choices = database.get_categorization_choices()
    authorizers = write_authorizers_for(
        config,
        "finance",
        database.get_categorization_choices,
        packet_resolver=resolve_approved_packet,
    )
    report = json.load(
        open(
            os.environ.get("MPF_SHADOW_REPORT", "/tmp/shadow-report.json"),
            encoding="utf-8",
        )
    )
    shadow = report["shadow"]

    authorized, unauthorized = [], []
    for row in shadow:
        packet = resolve_approved_packet(row["merchant"]).packet
        context = build_canonical_context(
            database="finance",
            merchant=row["merchant"],
            amount=row["amount_minor_units"] / 100,
            statement_category=None,
            allowed_choices=choices,
        )
        context = replace(
            context,
            research_packet_sha256=packet.packet_sha256,
            research_packet_schema_version=packet.schema_version,
            research_packet_query_version=packet.query_version,
        )
        if context.fingerprint != row["fingerprint"]:
            print(f"FINGERPRINT DRIFT {row['merchant']}")
            return 1
        target = (
            authorized
            if authorizers.enriched(context, packet, row["choice_id"])
            else unauthorized
        )
        target.append(row)

    print(f"shadow rows: {len(shadow)}")
    print(f"AUTHORIZED  : {len(authorized)}")
    print(f"UNAUTHORIZED: {len(unauthorized)}")

    names = {
        row["subcategory_id"]: (row["category_name"], row["subcategory_name"])
        for row in choices
    }

    print("\nUNAUTHORIZED, grouped by merchant and amount:")
    grouped = defaultdict(list)
    for row in unauthorized:
        grouped[(row["merchant"], row["choice_id"])].append(row["amount_minor_units"])
    print(f"{'merchant':44} {'ch':>3}  {'category':22} amounts")
    for (merchant, choice_id), amounts in sorted(grouped.items()):
        label = f"{names[choice_id][0]} / {names[choice_id][1]}"
        unique = sorted(set(amounts))
        shown = ", ".join(f"{a / 100:.2f}" for a in unique)
        print(f"{merchant[:44]:44} {choice_id:>3}  {label:22} {shown}  x{len(amounts)}")

    print("\nAUTHORIZED (already covered by the gold set):")
    for row in authorized:
        label = f"{names[row['choice_id']][0]} / {names[row['choice_id']][1]}"
        print(
            f"  {row['date']} {row['merchant'][:42]:42} "
            f"{row['cost']:>8} -> {row['choice_id']} {label}"
        )

    unauthorized_path = Path(
        os.environ.get("MPF_UNAUTHORIZED_REPORT", "/tmp/unauthorized.json")
    )
    unauthorized_path.write_text(json.dumps(unauthorized, indent=2), encoding="utf-8")
    print(f"\nwrote {unauthorized_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
