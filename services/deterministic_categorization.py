"""Pure deterministic (non-LLM) categorization resolution.

Shared by the transaction-load path and the research path so both decide
"already known" versus "unknown" from exactly one implementation (V1, V2).

This module performs no database access of its own: callers read the live
taxonomy and the auto-match tables and pass them in, which keeps every rule
here testable without a database and makes the research runner structurally
incapable of mutating anything (V4).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from services.gift_cards import TARGET_PAIR, is_gift_card_purchase
from services.transaction_categorization import normalize_context_text
from sources.csv.rogers import RogersStatement
from sources.csv.simplii_visa import SimpliiVisaStatement

ROGERS_CARD_TYPE = "rogers"
SIMPLII_VISA_CARD_TYPE = "simplii_visa"
# Rules this short turn up inside unrelated words ("esso" in "espresso").
SHORT_RULE_LENGTH = 5


def substring_rule_matches(rule: str, merchant: str) -> bool:
    """Whether a lowercase rule matches a lowercased merchant.

    A short rule must be a whole word: no letter may touch a letter at either end
    of it, though digits and symbols may, and a plural "s" is allowed. This is
    what keeps the gas-station rule ``esso`` from matching ``espresso`` while
    still matching ``ESSO STATION``, ``NORTH ESSO`` and ``ESSO'S``.
    """
    if len(rule) > SHORT_RULE_LENGTH:
        return rule in merchant
    letter = r"[^\W\d_]"
    start = f"(?<!{letter})" if rule[:1].isalpha() else ""
    end = f"(?:'?s)?(?!{letter})" if rule[-1:].isalpha() else ""
    return re.search(start + re.escape(rule) + end, merchant) is not None


class DeterministicOutcome(StrEnum):
    """The three ways one deterministic resolution attempt can end."""

    MATCHED = "matched"
    NO_MATCH = "no_match"
    INVALID_MAPPING = "invalid_mapping"


@dataclass(frozen=True)
class DeterministicResolution:
    """One resolution attempt: a live choice, no mapping, or a broken one.

    ``INVALID_MAPPING`` is distinct from ``NO_MATCH`` on purpose. A mapping
    exists but the live taxonomy cannot honour it, so the row must not fall
    through to a packet lookup or an LLM request: guessing would silently
    mis-categorize a row whose mapping a human needs to fix.
    """

    outcome: DeterministicOutcome
    choice: Mapping[str, object] | None = None

    def __post_init__(self) -> None:
        matched = self.outcome is DeterministicOutcome.MATCHED
        if matched and self.choice is None:
            raise ValueError("a matched resolution requires a choice")
        if not matched and self.choice is not None:
            raise ValueError("only a matched resolution carries a choice")


def find_exact_auto_match(
    merchant: str, rows: Sequence[tuple[str, str]]
) -> tuple[str, str] | None:
    """The single exact merchant mapping, or ``None`` when there is none.

    Two rows for one exact merchant name means the table itself is
    inconsistent, so this raises rather than picking one.
    """
    if len(rows) > 1:
        raise ValueError(
            f"Multiple categories found for {merchant}. Something is wrong."
        )
    if not rows:
        return None
    return (rows[0][0], rows[0][1])


def find_substring_auto_match(
    merchant: str, rows: Sequence[tuple[str, str, str]]
) -> tuple[str, str] | None:
    """The first ``(substring, category, subcategory)`` rule that matches.

    The stored pattern is compared as written, against a lowercased merchant
    only, because the rows are authored lowercase. A rule of five characters or
    fewer must match a whole word, so ``esso`` does not match ``espresso``.
    Several matching rules resolve to the first row rather than raising, which
    is the established behaviour of this table.
    """
    lowered = merchant.lower()
    for pattern, category, subcategory in rows:
        if substring_rule_matches(pattern, lowered):
            return (category, subcategory)
    return None


def find_reference_choice(
    choices: Sequence[Mapping[str, object]], reference: tuple[str, str]
) -> Mapping[str, object] | None:
    """The one live choice matching both the category and subcategory names.

    Matching the subcategory name alone is not enough: the live taxonomy holds
    two subcategories named ``Misc`` (under both Shopping and Misc), so a
    subcategory-only match would silently pick the wrong category.
    """
    category, subcategory = reference
    matches = [
        choice
        for choice in choices
        if choice["category_name"] == category
        and choice["subcategory_name"] == subcategory
    ]
    if len(matches) != 1:
        return None
    return matches[0]


def resolve_statement_reference(
    card_type: str,
    cc_category: str | None,
    *,
    auto_match: Callable[[], tuple[str, str] | None],
) -> tuple[str, str] | None:
    """The statement-specific category reference, falling back to auto-match.

    ``auto_match`` is the caller's merchant-table lookup, invoked at most once
    and only when the statement itself does not supply an answer, so the
    underlying reads keep their existing order and cost.
    """
    if card_type == ROGERS_CARD_TYPE and cc_category is not None:
        return RogersStatement.auto_match_category(cc_category) or auto_match()
    if card_type == SIMPLII_VISA_CARD_TYPE:
        # This card is only ever used for restaurants.
        return SimpliiVisaStatement.auto_match_category()
    return auto_match()


def resolve_deterministic_choice(
    *,
    card_type: str,
    cc_category: str | None,
    choices: Sequence[Mapping[str, object]],
    auto_match: Callable[[], tuple[str, str] | None],
    merchant: str = "",
    amount: object = None,
) -> DeterministicResolution:
    """Resolve one row deterministically, before any packet or LLM work (V1).

    Any ``ValueError`` raised while deriving the reference (an ambiguous exact
    merchant mapping, or a statement reference table that has become
    inconsistent) is an invalid mapping rather than a no-match, because a
    mapping does exist and simply cannot be honoured.
    """
    try:
        if (
            card_type == "amex"
            and normalize_context_text(merchant) == "github, inc. san francisco"
            and amount == Decimal("9.00")
        ):
            reference = ("Coding", "AI")
        elif is_gift_card_purchase(merchant, amount):
            reference = TARGET_PAIR
        else:
            reference = resolve_statement_reference(
                card_type, cc_category, auto_match=auto_match
            )
    except ValueError:
        return DeterministicResolution(DeterministicOutcome.INVALID_MAPPING)

    if reference is None:
        return DeterministicResolution(DeterministicOutcome.NO_MATCH)

    choice = find_reference_choice(choices, reference)
    if choice is None:
        return DeterministicResolution(DeterministicOutcome.INVALID_MAPPING)
    return DeterministicResolution(DeterministicOutcome.MATCHED, choice)


def resolve_parents_choice(
    *,
    cc_category: str | None,
    choices: Sequence[Mapping[str, object]],
    auto_match: Callable[[], str | None],
) -> DeterministicResolution:
    """The one-level ``parents_finance`` order: statement category, then rules.

    ``auto_match`` is the caller's exact-then-substring rule lookup; it raises
    ``ValueError`` when the rules themselves are ambiguous.
    """

    def named(name: str) -> list[Mapping[str, object]]:
        key = normalize_context_text(name)
        return [
            choice
            for choice in choices
            if normalize_context_text(str(choice["category_name"])) == key
        ]

    invalid = DeterministicResolution(DeterministicOutcome.INVALID_MAPPING)
    if cc_category and normalize_context_text(cc_category):
        matches = named(cc_category)
        if len(matches) > 1:
            return invalid
        if matches:
            return DeterministicResolution(DeterministicOutcome.MATCHED, matches[0])

    try:
        name = auto_match()
    except ValueError:
        return invalid
    if name is None:
        return DeterministicResolution(DeterministicOutcome.NO_MATCH)
    matches = named(name)
    if len(matches) != 1:
        return invalid
    return DeterministicResolution(DeterministicOutcome.MATCHED, matches[0])
