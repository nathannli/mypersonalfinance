from collections.abc import Callable, Mapping
from functools import partial

from db.finance_base import TwoLevelFinanceDB
from services.deterministic_categorization import find_named_subcategory_choice
from services.enriched_categorization import PacketResolution
from services.research_packets import CategorySuggestion
from services.transaction_categorization import normalize_context_text


class ParentsFinanceDB(TwoLevelFinanceDB):
    database_name = "parents_finance"
    strict_substring_match = True
    cron: bool

    def __init__(
        self,
        debug: bool = False,
        cron: bool = False,
        packet_resolver: Callable[[str], PacketResolution] | None = None,
        suggestion_recorder: Callable[[CategorySuggestion], CategorySuggestion]
        | None = None,
    ):
        super().__init__(
            database_name="parents_finance",
            debug=debug,
            packet_resolver=packet_resolver,
            suggestion_recorder=suggestion_recorder,
        )
        self.cron = cron

    def statement_choice(
        self, choices: list[dict[str, object]], cc_category: str | None
    ) -> Callable[[], Mapping[str, object] | None] | None:
        """A parents statement category names a subcategory directly.

        Most parents cards print the subcategory name itself, so this keeps the
        statement-category-first order every parents card already had.
        """
        if not cc_category or not normalize_context_text(cc_category):
            return None
        return partial(find_named_subcategory_choice, choices, cc_category)
