from collections.abc import Callable, Mapping
from datetime import date
from decimal import Decimal

from db.finance_base import TwoLevelFinanceDB
from services.enriched_categorization import PacketResolution
from services.gift_cards import TARGET_PAIR, is_gift_card_purchase
from services.research_packets import CategorySuggestion
from services.transaction_categorization import normalize_context_text
from sources.csv.rogers import RogersStatement
from sources.csv.simplii_visa import SimpliiVisaStatement
from sources.ref_data import reimbursement_merchant_ref

ROGERS_CARD_TYPE = "rogers"
SIMPLII_VISA_CARD_TYPE = "simplii_visa"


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


def finance_reference_choice(
    *,
    card_type: str,
    cc_category: str | None,
    merchant: str = "",
    amount: object = None,
    auto_match: Callable[[], tuple[str, str] | None],
) -> tuple[str, str] | None:
    """The finance-only reference rules, in their live order.

    These rules name finance taxonomy pairs and card formats. Keeping them
    here, passed only by `finance`, is what stops them from running against
    `parents_finance` rows that happen to share a card type.
    """
    if (
        card_type == "amex"
        and normalize_context_text(merchant) == "github, inc. san francisco"
        and amount == Decimal("9.00")
    ):
        return ("Coding", "AI")
    if is_gift_card_purchase(merchant, amount):
        return TARGET_PAIR
    return resolve_statement_reference(card_type, cc_category, auto_match=auto_match)


class MyFinanceDB(TwoLevelFinanceDB):
    database_name = "finance"
    reimbursement_subcategory_id = 14

    def __init__(
        self,
        debug: bool = False,
        packet_resolver: Callable[[str], PacketResolution] | None = None,
        suggestion_recorder: Callable[[CategorySuggestion], CategorySuggestion]
        | None = None,
    ):
        super().__init__(
            database_name="finance",
            debug=debug,
            packet_resolver=packet_resolver,
            suggestion_recorder=suggestion_recorder,
        )

    def check_if_reimbursement_expense_exists(self, date: date, merchant: str) -> bool:
        """
        Check if a reimbursement expense exists in the database.
        """
        return self._check_exists("expenses", {"date": date, "merchant": merchant})

    @staticmethod
    def _is_reimbursement_merchant(merchant: str) -> bool:
        return any(
            merchant.lower() in reimbursement_merchant.lower()
            for reimbursement_merchant in reimbursement_merchant_ref
        )

    def reference_choice(
        self,
        *,
        card_type: str,
        cc_category: str | None,
        merchant: str,
        amount: object,
        auto_match: Callable[[], tuple[str, str] | None],
    ) -> tuple[str, str] | None:
        """Finance's card and gift-card rules, then its merchant table."""
        return finance_reference_choice(
            card_type=card_type,
            cc_category=cc_category,
            merchant=merchant,
            amount=amount,
            auto_match=auto_match,
        )

    def _duplicate_before_matching(self, date: date, merchant: str) -> bool:
        return self._is_reimbursement_merchant(
            merchant
        ) and self.check_if_reimbursement_expense_exists(date, merchant)

    def _should_skip_insert(
        self, date: date, merchant: str, choice: Mapping[str, object]
    ) -> bool:
        return (
            self._is_reimbursement_merchant(merchant)
            or choice["subcategory_id"] == self.reimbursement_subcategory_id
        ) and self.check_if_reimbursement_expense_exists(date, merchant)
