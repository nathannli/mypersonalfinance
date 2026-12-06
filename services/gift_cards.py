"""The Amazon gift-card predicate shared by the loader, report and backfill.

User direction 2026-12-05: Longo's and Metro sell Amazon gift cards, and every
such purchase is an exact multiple of $50. The merchant side reuses the Longo's
and Metro grocery substrings, so it covers exactly those descriptors and no
other Metro-named merchant.

The signal has to be the amount: the merchant is an ordinary grocery store, and
merchant rules cannot see amounts.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

TARGET_PAIR = ("Shopping", "Gift Cards")
MERCHANT_PATTERNS = ("longo's", "metro  752", "metro  771")
AMOUNT_MULTIPLE = Decimal("50")


def is_gift_card_purchase(merchant: str, amount: object) -> bool:
    """Whether this row is an Amazon gift card bought at a grocery store.

    A positive exact multiple of $50 at one of the grocery descriptors is a gift
    card; a normal receipt at the same store averages well under that and is
    never a round multiple.
    """

    try:
        value = Decimal(str(amount))
    except InvalidOperation:
        return False

    if not value.is_finite() or value <= 0 or value % AMOUNT_MULTIPLE != 0:
        return False
    lowered = merchant.lower()
    return any(pattern in lowered for pattern in MERCHANT_PATTERNS)
