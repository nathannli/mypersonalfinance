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
from enum import StrEnum

from services.transaction_categorization import normalize_context_text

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
    two subcategories named ``Other`` (under both Misc and Entertainment), so a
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


def find_named_subcategory_choice(
    choices: Sequence[Mapping[str, object]], name: str
) -> Mapping[str, object] | None:
    """The one live choice whose subcategory name matches exactly.

    ``parents_finance`` statement categories use whatever name the card
    printed, often an old one-level category name. A name that matches no live
    subcategory returns ``None`` so the merchant rules get their turn. A name
    two live subcategories share is ambiguous and raises, exactly like an
    ambiguous exact merchant mapping.
    """
    key = normalize_context_text(name)
    matches = [
        choice
        for choice in choices
        if normalize_context_text(str(choice["subcategory_name"])) == key
    ]
    if len(matches) > 1:
        raise ValueError(f"Multiple categories found for {name}. Something is wrong.")
    return matches[0] if matches else None


def resolve_deterministic_choice(
    *,
    choices: Sequence[Mapping[str, object]],
    reference_choice: Callable[[], tuple[str, str] | None],
    statement_choice: Callable[[], Mapping[str, object] | None] | None = None,
) -> DeterministicResolution:
    """Resolve one row deterministically, before any packet or LLM work (V1).

    ``statement_choice`` is the database's own first look at the statement
    category. ``reference_choice`` supplies the category/subcategory reference
    when that look finds nothing; each database passes its own policy, so no
    finance card-type or gift-card rule can leak into another database.

    Any ``ValueError`` raised while deriving the reference (an ambiguous exact
    merchant mapping, or a statement reference table that has become
    inconsistent) is an invalid mapping rather than a no-match, because a
    mapping does exist and simply cannot be honoured.
    """
    try:
        if statement_choice is not None:
            direct = statement_choice()
            if direct is not None:
                return DeterministicResolution(DeterministicOutcome.MATCHED, direct)
        reference = reference_choice()
    except ValueError:
        return DeterministicResolution(DeterministicOutcome.INVALID_MAPPING)

    if reference is None:
        return DeterministicResolution(DeterministicOutcome.NO_MATCH)

    choice = find_reference_choice(choices, reference)
    if choice is None:
        return DeterministicResolution(DeterministicOutcome.INVALID_MAPPING)
    return DeterministicResolution(DeterministicOutcome.MATCHED, choice)
