"""Read-only categorization health report for the `finance` database.

The rule history in `finance` has drifted from the taxonomy it targets: a rule
can be added after a transaction was loaded, a subcategory can be added after a
bucket was filled, and neither event leaves a trace. This report replays the
live rules over the live expenses so that drift is visible as a number instead
of being discovered by accident.

Eight sections:

- **rule contradictions** — rows whose stored category/subcategory is not what
  the live rule engine would choose today, excluding the three deliberate
  override kinds described below.
- **intentional overrides** — rows where the stored value is a deliberate
  choice the rule cannot know. `Full Reimburse` records *who repaid* a
  purchase rather than its purpose, a trip subcategory records *where* a
  purchase happened, and a round $50 multiple at the Longo's / Metro
  descriptors the grocery rules use is an Amazon gift card. Counting any of
  them as a contradiction would make the queue noisy and hide the rows that
  are actually wrong.
- **unruled recurring merchants** — merchants with >= 3 rows that no exact or
  substring rule covers and the private allowlist does not accept; the
  worth-fixing subset of the long tail.
- **accepted unruled merchants** — recurring groups left unruled on purpose:
  person e-transfers, trip purchases and occasional restaurants whose purpose
  is not derivable from the descriptor. Each carries the reason it is accepted,
  and none of them appears in the review queue above.
- **stale allowlist entries** — allowlist entries that match no unruled row any
  more, usually because a rule or a recategorization removed the merchant.
- **dead subcategories** — taxonomy pairs with no rules and no expenses. A pair,
  not a subcategory name: `Misc / Other` and `Entertainment / Other` share the
  name `Other`, so a name-only check marks one live bucket dead as soon as the
  other has rows.
- **broken rules** — rules naming a (category, subcategory) pair the live
  taxonomy lacks. These can never fire; they are a defect, not a statistic.
- **Misc composition** — what the two catch-all buckets actually hold.

It reads and never writes. `--json` emits the same report as machine-readable
JSON.

The allowlist is `.categorization-accepted-unruled.json` at the repository root,
gitignored for the same reason as `ddl/seed/`: it names real bank descriptors.
Its shape is `{"version": 1, "accepted": [{merchant, category, subcategory,
reason}]}`. A missing file is an empty allowlist, so a fresh checkout still
reports every recurring merchant as new.

Known limitation: the loader applies two statement-level rules that cannot be
replayed from `expenses`, because the card statement category is not stored —
`rogers` maps its own `cc_category`, and `simplii_visa` maps every row to
`Food / Eating Out`. A contradiction involving a row loaded by either card may
therefore be intentional. Treat the report as a review queue, not a verdict.

Usage:
    uv run --frozen python -m scripts.report_categorization_health
    uv run --frozen python -m scripts.report_categorization_health --json
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Iterable, Mapping, Sequence

import psycopg

from config import Config
from services.deterministic_categorization import substring_rule_matches
from services.gift_cards import TARGET_PAIR, is_gift_card_purchase
from utils.repo_paths import repo_root

DATABASE = "finance"
UNRULED_MIN_ROWS = 3
ALLOWLIST_VERSION = 1
ALLOWLIST_PATH = repo_root() / ".categorization-accepted-unruled.json"
MISC_BUCKETS = (("Misc", "Other"), ("Shopping", "Misc"))
REIMBURSEMENT_CATEGORY = "Full Reimburse"
TRAVEL_CATEGORY = "Travel"


@dataclass(frozen=True)
class TaxonomyEntry:
    """One live subcategory and the category it belongs to."""

    id: int
    category: str
    subcategory: str


@dataclass(frozen=True)
class Rule:
    """One substring rule, in table order (first match wins)."""

    pattern: str
    category: str
    subcategory: str


@dataclass(frozen=True)
class Expense:
    """The part of an expense row this report needs."""

    merchant: str
    category: str
    subcategory: str
    cost: Decimal


@dataclass(frozen=True)
class AcceptedMerchant:
    """One unruled merchant group the allowlist deliberately accepts."""

    merchant: str
    category: str
    subcategory: str
    reason: str

    @property
    def key(self) -> tuple[str, str, str]:
        """The unruled group this entry accepts."""

        return (self.merchant, self.category, self.subcategory)


def replay(
    merchant: str,
    exact: Mapping[str, tuple[str, str]],
    substrings: Sequence[Rule],
) -> tuple[str, str] | None:
    """The live rule engine's answer for one merchant, or None.

    Exact match wins over any substring rule, then the first matching substring
    rule wins, which is `db/my_finance.py`'s documented order. Short rules must
    match a whole word, the same rule the loader applies.
    """

    target = exact.get(merchant)
    if target is not None:
        return target

    lowered = merchant.lower()
    for rule in substrings:
        if substring_rule_matches(rule.pattern, lowered):
            return (rule.category, rule.subcategory)
    return None


def _money(value: Decimal | float) -> float:
    return round(float(value), 2)


def _unruled_item(
    key: tuple[str, str, str], value: list, reason: str | None = None
) -> dict[str, object]:
    item: dict[str, object] = {
        "merchant": key[0],
        "category": key[1],
        "subcategory": key[2],
        "rows": value[0],
        "spend": _money(value[1]),
    }
    if reason is not None:
        item["reason"] = reason
    return item


def load_allowlist(path: Path) -> list[AcceptedMerchant]:
    """Read the private accepted-unruled allowlist, or nothing if it is absent.

    Every entry names a real merchant, which is why the file is gitignored. A
    missing file is an empty allowlist so a fresh checkout still works. A
    malformed one raises instead of being ignored: silently reading it as empty
    would turn one typo into a queue of merchants the user already accepted.
    """

    if not path.exists():
        return []

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path.name} is not valid JSON: {exc}") from exc

    if not isinstance(payload, dict) or payload.get("version") != ALLOWLIST_VERSION:
        raise ValueError(
            f"{path.name} must be an object with version {ALLOWLIST_VERSION}"
        )

    entries = payload.get("accepted")
    if not isinstance(entries, list):
        raise ValueError(f"{path.name} needs an 'accepted' list")

    accepted: list[AcceptedMerchant] = []
    seen: set[tuple[str, str, str]] = set()
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError(f"{path.name} accepted[{index}] is not an object")
        fields = {
            field: entry.get(field)
            for field in ("merchant", "category", "subcategory", "reason")
        }
        for field, value in fields.items():
            if not isinstance(value, str) or not value.strip():
                raise ValueError(
                    f"{path.name} accepted[{index}] needs a non-empty {field!r}"
                )
        accepted_entry = AcceptedMerchant(**fields)
        if accepted_entry.key in seen:
            raise ValueError(
                f"{path.name} accepted[{index}] repeats {accepted_entry.merchant!r}"
            )
        seen.add(accepted_entry.key)
        accepted.append(accepted_entry)
    return accepted


def override_reason(
    expense: Expense, stored: tuple[str, str], answer: tuple[str, str]
) -> str | None:
    """Why a disagreement is deliberate, or None when it is a real contradiction.

    `Full Reimburse` answers a different question than the taxonomy: it records
    who repaid the purchase. A trip subcategory records where the purchase
    happened, so a generic travel rule points at the wrong axis by design. A
    round $50 multiple at Longo's or Metro is an Amazon gift card, which the
    merchant rules cannot see because they have no amount.
    """

    if stored[0] == REIMBURSEMENT_CATEGORY:
        return "stored in Full Reimburse"
    if answer[0] == REIMBURSEMENT_CATEGORY:
        return "rule target is Full Reimburse"
    # Every subcategory under Travel is a trip, including a future trip name,
    # so keying on the category needs no list to keep current.
    if stored[0] == TRAVEL_CATEGORY:
        return "trip row"
    if stored == TARGET_PAIR and is_gift_card_purchase(expense.merchant, expense.cost):
        return "gift-card pattern"
    return None


def build_report(
    taxonomy: Sequence[TaxonomyEntry],
    exact: Mapping[str, tuple[str, str]],
    substrings: Sequence[Rule],
    expenses: Sequence[Expense],
    accepted: Sequence[AcceptedMerchant] = (),
) -> dict[str, object]:
    """The whole report, computed from plain values.

    Pure so the unit suite can exercise every section offline.
    """

    live_pairs = {(entry.category, entry.subcategory) for entry in taxonomy}

    broken_rules = [
        {
            "kind": "exact",
            "pattern": merchant,
            "category": category,
            "subcategory": subcategory,
        }
        for merchant, (category, subcategory) in exact.items()
        if (category, subcategory) not in live_pairs
    ]
    broken_rules.extend(
        {
            "kind": "substring",
            "pattern": rule.pattern,
            "category": rule.category,
            "subcategory": rule.subcategory,
        }
        for rule in substrings
        if (rule.category, rule.subcategory) not in live_pairs
    )

    contradictions: dict[tuple[str, str, str, str], list] = defaultdict(
        lambda: [0, Decimal("0")]
    )
    overrides: dict[tuple[str, str, str, str, str], list] = defaultdict(
        lambda: [0, Decimal("0")]
    )
    unruled: dict[tuple[str, str, str], list] = defaultdict(lambda: [0, Decimal("0")])
    misc: dict[tuple[str, str, str], list] = defaultdict(lambda: [0, Decimal("0")])
    matched = 0
    contradiction_rows = 0
    override_rows = 0
    unruled_rows = 0
    total_spend = Decimal("0")

    for expense in expenses:
        total_spend += expense.cost
        stored = (expense.category, expense.subcategory)
        answer = replay(expense.merchant, exact, substrings)

        if answer is None:
            unruled_rows += 1
            key = (expense.merchant, expense.category, expense.subcategory)
            unruled[key][0] += 1
            unruled[key][1] += expense.cost
        else:
            matched += 1
            if answer != stored:
                reason = override_reason(expense, stored, answer)
                if reason is None:
                    contradiction_rows += 1
                    key = (expense.category, expense.subcategory, answer[0], answer[1])
                    contradictions[key][0] += 1
                    contradictions[key][1] += expense.cost
                else:
                    override_rows += 1
                    key = (
                        expense.category,
                        expense.subcategory,
                        answer[0],
                        answer[1],
                        reason,
                    )
                    overrides[key][0] += 1
                    overrides[key][1] += expense.cost

        if stored in MISC_BUCKETS:
            key = (expense.category, expense.subcategory, expense.merchant)
            misc[key][0] += 1
            misc[key][1] += expense.cost

    rule_pairs = {(rule.category, rule.subcategory) for rule in substrings}
    rule_pairs.update(exact.values())
    # Pairs, never bare names: `Misc` exists under both `Misc` and `Shopping`.
    used_pairs = {(expense.category, expense.subcategory) for expense in expenses}
    dead = [
        {
            "id": entry.id,
            "category": entry.category,
            "subcategory": entry.subcategory,
        }
        for entry in taxonomy
        if (entry.category, entry.subcategory) not in used_pairs
        and (entry.category, entry.subcategory) not in rule_pairs
    ]

    accepted_by_key = {entry.key: entry for entry in accepted}
    recurring = sorted(
        (pair for pair in unruled.items() if pair[1][0] >= UNRULED_MIN_ROWS),
        key=lambda pair: (-pair[1][0], -pair[1][1]),
    )
    accepted_rows = sum(
        value[0] for key, value in unruled.items() if key in accepted_by_key
    )
    stale = sorted(
        (entry for entry in accepted if entry.key not in unruled),
        key=lambda entry: entry.merchant.lower(),
    )

    rows = len(expenses)
    agreement = (matched - contradiction_rows - override_rows) / rows if rows else 0.0
    return {
        "summary": {
            "rows": rows,
            "spend": _money(total_spend),
            "matched": matched,
            "contradictions": contradiction_rows,
            "overrides": override_rows,
            "unruled": unruled_rows,
            "unruled_accepted": accepted_rows,
            "agreement_rate": round(agreement, 4),
        },
        "broken_rules": sorted(
            broken_rules, key=lambda item: (item["kind"], item["pattern"].lower())
        ),
        "contradictions": [
            {
                "stored_category": key[0],
                "stored_subcategory": key[1],
                "rule_category": key[2],
                "rule_subcategory": key[3],
                "rows": value[0],
                "spend": _money(value[1]),
            }
            for key, value in sorted(
                contradictions.items(), key=lambda item: (-item[1][1], -item[1][0])
            )
        ],
        "overrides": [
            {
                "stored_category": key[0],
                "stored_subcategory": key[1],
                "rule_category": key[2],
                "rule_subcategory": key[3],
                "reason": key[4],
                "rows": value[0],
                "spend": _money(value[1]),
            }
            for key, value in sorted(
                overrides.items(), key=lambda item: (-item[1][1], -item[1][0])
            )
        ],
        "unruled_recurring": [
            _unruled_item(key, value)
            for key, value in recurring
            if key not in accepted_by_key
        ],
        "accepted_unruled": [
            _unruled_item(key, value, accepted_by_key[key].reason)
            for key, value in recurring
            if key in accepted_by_key
        ],
        "stale_allowlist": [
            {
                "merchant": entry.merchant,
                "category": entry.category,
                "subcategory": entry.subcategory,
                "reason": entry.reason,
            }
            for entry in stale
        ],
        "dead_subcategories": sorted(dead, key=lambda item: item["id"]),
        "misc_composition": [
            {
                "category": key[0],
                "subcategory": key[1],
                "merchant": key[2],
                "rows": value[0],
                "spend": _money(value[1]),
            }
            for key, value in sorted(
                misc.items(), key=lambda item: (-item[1][1], -item[1][0])
            )
        ],
    }


def load_report(
    connection_string: str, accepted: Sequence[AcceptedMerchant] = ()
) -> dict[str, object]:
    """Read the live `finance` database and build the report."""

    uri = f"{connection_string}/{DATABASE}"
    with psycopg.connect(uri) as conn, conn.cursor() as cur:
        cur.execute(
            "select s.id, c.name, s.name from subcategories s "
            "join categories c on c.id = s.category_id order by s.id"
        )
        taxonomy = [TaxonomyEntry(*row) for row in cur.fetchall()]

        cur.execute(
            "select merchant_name, merchant_category, merchant_subcategory "
            "from merchant_name_auto_match"
        )
        exact = {
            merchant: (category, subcategory)
            for merchant, category, subcategory in cur.fetchall()
        }

        cur.execute(
            "select substring, merchant_category, merchant_subcategory "
            "from substring_auto_match order by id"
        )
        substrings = [Rule(*row) for row in cur.fetchall()]

        cur.execute(
            "select e.merchant, c.name, s.name, e.cost from expenses e "
            "join categories c on c.id = e.category_id "
            "join subcategories s on s.id = e.subcategory_id order by e.id"
        )
        expenses = [Expense(*row) for row in cur.fetchall()]

    return build_report(taxonomy, exact, substrings, expenses, accepted)


def render_text(report: Mapping[str, object]) -> str:
    """The human-readable form of the same report."""

    summary = report["summary"]
    assert isinstance(summary, dict)
    lines = [
        "finance categorization health",
        f"  rows {summary['rows']}   spend ${summary['spend']:,.2f}",
        f"  rule matched {summary['matched']}   "
        f"contradictions {summary['contradictions']}   "
        f"overrides {summary['overrides']}   "
        f"no rule {summary['unruled']} "
        f"({summary['unruled_accepted']} allowlisted)   "
        f"agreement {summary['agreement_rate']:.1%}",
    ]

    broken = report["broken_rules"]
    assert isinstance(broken, list)
    lines.append(f"\nbroken rules ({len(broken)}) -- can never fire")
    for item in broken:
        lines.append(
            f"  {item['kind']:9} {item['pattern']!r} -> "
            f"{item['category']} / {item['subcategory']}"
        )

    contradictions = report["contradictions"]
    assert isinstance(contradictions, list)
    lines.append(
        f"\nrule contradictions ({summary['contradictions']} rows) -- stored vs today's rule"
    )
    for item in contradictions:
        lines.append(
            f"  {item['stored_category']} / {item['stored_subcategory']}  ->  "
            f"{item['rule_category']} / {item['rule_subcategory']}   "
            f"n={item['rows']}  ${item['spend']:,.2f}"
        )

    overrides = report["overrides"]
    assert isinstance(overrides, list)
    lines.append(
        f"\nintentional overrides ({summary['overrides']} rows) -- "
        "stored value is a deliberate choice"
    )
    for item in overrides:
        lines.append(
            f"  {item['stored_category']} / {item['stored_subcategory']}  ->  "
            f"{item['rule_category']} / {item['rule_subcategory']}   "
            f"n={item['rows']}  ${item['spend']:,.2f}  ({item['reason']})"
        )

    recurring = report["unruled_recurring"]
    assert isinstance(recurring, list)
    lines.append(
        f"\nunruled recurring merchants (>= {UNRULED_MIN_ROWS} rows, "
        f"{len(recurring)} new)"
    )
    for item in recurring:
        lines.append(
            f"  n={item['rows']:>3}  ${item['spend']:>9,.2f}  {item['merchant']}  "
            f"({item['category']} / {item['subcategory']})"
        )

    accepted_rows = report["accepted_unruled"]
    assert isinstance(accepted_rows, list)
    lines.append(
        f"\naccepted unruled merchants ({len(accepted_rows)} allowlisted) -- "
        "deliberate, excluded from the queue above"
    )
    for item in accepted_rows:
        lines.append(
            f"  n={item['rows']:>3}  ${item['spend']:>9,.2f}  {item['merchant']}  "
            f"({item['category']} / {item['subcategory']})  -- {item['reason']}"
        )

    stale = report["stale_allowlist"]
    assert isinstance(stale, list)
    lines.append(f"\nstale allowlist entries ({len(stale)}) -- match no unruled rows")
    for item in stale:
        lines.append(
            f"  {item['merchant']}  ({item['category']} / {item['subcategory']})  "
            f"-- {item['reason']}"
        )

    dead = report["dead_subcategories"]
    assert isinstance(dead, list)
    lines.append(f"\nsubcategories with no rules and no rows ({len(dead)})")
    for item in dead:
        lines.append(f"  {item['id']:>3}  {item['category']} / {item['subcategory']}")

    misc = report["misc_composition"]
    assert isinstance(misc, list)
    lines.append(f"\ncatch-all composition ({len(misc)} merchants)")
    for item in misc:
        lines.append(
            f"  {item['category']} / {item['subcategory']}: n={item['rows']:>3}  "
            f"${item['spend']:>9,.2f}  {item['merchant']}"
        )

    return "\n".join(lines)


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print the report as JSON instead of a table.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    report = load_report(
        Config(debug=False).postgres_connection_string,
        load_allowlist(ALLOWLIST_PATH),
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(render_text(report))

    broken = report["broken_rules"]
    if isinstance(broken, list) and broken:
        print(f"\n{len(broken)} rule(s) can never fire")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
