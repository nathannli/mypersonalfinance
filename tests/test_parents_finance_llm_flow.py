import unittest
from datetime import date
from unittest.mock import patch

import polars as pl

from db.parents_finance import ParentsFinanceDB
from services.enriched_categorization import PacketResolution
from services.llm_categorizer import (
    EnrichedAbstain,
    EnrichedExecution,
    EnrichedSelect,
    EnrichedSuggestion,
)
from services.research_packets import (
    FetchedPage,
    PacketStatus,
    ResearchPacket,
    SearchResult,
)
from services.transaction_categorization import (
    Resolution,
    TransactionStatus,
    UnresolvedReason,
)

EVIDENCE_URL = "https://acme.example/about"


# (subcategory_id, category_id, subcategory, category), the same shape the
# production join returns.
CHOICE_ROWS = [
    (11, 1, "Grocery", "Food"),
    (22, 2, "Rent", "Home"),
    (33, 10, "Ignore", "Misc"),
    (44, 4, "Transportation", "Transportation"),
]

CHOICE_SCHEMA = {
    "subcategory_id": pl.Int64,
    "category_id": pl.Int64,
    "subcategory": pl.Utf8,
    "category": pl.Utf8,
}


def make_packet(merchant: str) -> ResearchPacket:
    return ResearchPacket(
        normalized_merchant=merchant,
        derived_query=merchant,
        status=PacketStatus.COMPLETE,
        searched_at="2026-09-17T12:00:00+00:00",
        search_results=(
            SearchResult(
                position=0,
                site_name="Acme",
                title="Acme",
                snippet="s",
                url=EVIDENCE_URL,
            ),
        ),
        fetched_pages=(
            FetchedPage(
                url=EVIDENCE_URL,
                final_url=EVIDENCE_URL,
                title="Acme",
                description="d",
                text="t",
                relevance_matched_tokens=("acme",),
            ),
        ),
    )


class FakeCategorizer:
    def __init__(self, execution=None, authorized=False):
        self.execution = execution or select_result(11)
        self.authorized = authorized
        self.calls = []
        self.authorization_calls = []

    @property
    def contexts(self):
        return [context for context, _ in self.calls]

    def categorize_enriched(self, context, packet):
        self.calls.append((context, packet))
        return self.execution

    def can_write_enriched(self, context, packet, choice_id):
        self.authorization_calls.append((context, packet, choice_id))
        return self.authorized


class FakeParentsFinanceDB(ParentsFinanceDB):
    auto_match: tuple[str, str] | None
    auto_match_error: ValueError | None

    def __init__(self, cron: bool = False):
        self.cron = cron
        self.exact_duplicate = False
        self.auto_match = None
        self.auto_match_error = None
        self.choice_rows = list(CHOICE_ROWS)
        self.insert_calls = []
        self.packet_reason = None
        self.resolved_merchants = []
        self.suggestions = []
        self._packet_resolver = self.resolve_packet
        self._suggestion_recorder = self.record

    def resolve_packet(self, merchant):
        self.resolved_merchants.append(merchant)
        if self.packet_reason is not None:
            return PacketResolution(reason=self.packet_reason)
        return PacketResolution(packet=make_packet(merchant))

    def record(self, suggestion):
        self.suggestions.append(suggestion)
        return suggestion

    def check_if_expense_exists(self, date, merchant, cost, card_type=None):
        return self.exact_duplicate

    def get_subcategory_and_category(self):
        return pl.DataFrame(
            self.choice_rows,
            schema=CHOICE_SCHEMA,
            orient="row",
        ).sort(by=["category", "subcategory"])

    def get_auto_match_category(self, merchant):
        if self.auto_match_error is not None:
            raise self.auto_match_error
        return self.auto_match

    def _insert_expense_row(
        self, date, merchant, cost, category_id, subcategory_id, source_account
    ):
        self.insert_calls.append(
            (date, merchant, cost, category_id, subcategory_id, source_account)
        )
        return len(self.insert_calls)


class TestParentsReferenceChoice(unittest.TestCase):
    def test_only_the_parents_merchant_table_is_used(self):
        db = FakeParentsFinanceDB()
        calls = []

        def auto_match():
            calls.append(1)
            return ("Food", "Food")

        reference = db.reference_choice(
            card_type="simplii_visa",
            cc_category=None,
            merchant="LONGO'S # 5 SAMPLEVILLE",
            amount=200.0,
            auto_match=auto_match,
        )

        self.assertEqual(reference, ("Food", "Food"))
        self.assertEqual(calls, [1])


def select_result(choice_id):
    return EnrichedExecution(
        decision=EnrichedSelect(choice_id, (EVIDENCE_URL,), "f" * 64)
    )


class ParentsFlowTestCase(unittest.TestCase):
    def setUp(self):
        self.db = FakeParentsFinanceDB()
        self.transaction_date = date(2026, 9, 15)

    def insert(self, categorizer=None, cc_category=None, merchant="HYDRO ONE"):
        return self.db.insert_expense(
            self.transaction_date,
            merchant,
            41.5,
            "td_debit",
            cc_category,
            categorizer=categorizer,
        )


class TestParentsDeterministicFlow(ParentsFlowTestCase):
    def test_finance_gift_card_rule_is_not_applied(self):
        # A round amount that is a finance gift-card rule must still resolve
        # through the parents merchant table when the loader runs.
        self.db.auto_match = ("Food", "Grocery")

        outcome = self.db.insert_expense(
            self.transaction_date,
            "LONGO'S # 5 SAMPLEVILLE",
            200.0,
            "simplii_visa",
        )

        self.assertEqual(outcome.status, TransactionStatus.INSERTED)
        self.assertEqual(self.db.insert_calls[-1][3:], (1, 11, "simplii_visa"))

    def test_exact_duplicate_returns_before_matching_or_llm(self):
        self.db.exact_duplicate = True
        categorizer = FakeCategorizer(select_result(22))

        outcome = self.insert(categorizer=categorizer, cc_category="Rent")

        self.assertEqual(outcome.status, TransactionStatus.DUPLICATE)
        self.assertEqual(outcome.resolution, Resolution.NONE)
        self.assertEqual(categorizer.contexts, [])
        self.assertEqual(self.db.insert_calls, [])

    def test_statement_category_resolves_without_llm(self):
        categorizer = FakeCategorizer(select_result(11))

        with patch("builtins.input", side_effect=AssertionError("prompted")):
            outcome = self.insert(categorizer=categorizer, cc_category="Rent\xa0")

        self.assertEqual(outcome.status, TransactionStatus.INSERTED)
        self.assertEqual(outcome.resolution, Resolution.DETERMINISTIC)
        self.assertEqual(categorizer.contexts, [])
        self.assertEqual(self.db.insert_calls[0][3:], (2, 22, "td_debit"))

    def test_merchant_auto_match_resolves_when_statement_category_missing(self):
        self.db.auto_match = ("Transportation", "Transportation")

        outcome = self.insert()

        self.assertEqual(outcome.status, TransactionStatus.INSERTED)
        self.assertEqual(outcome.resolution, Resolution.DETERMINISTIC)
        self.assertEqual(self.db.insert_calls[0][3:], (4, 44, "td_debit"))

    def test_ignore_subcategory_is_typed_ignored_without_insert(self):
        outcome = self.insert(cc_category="Ignore")

        self.assertEqual(outcome.status, TransactionStatus.IGNORED)
        self.assertEqual(outcome.resolution, Resolution.DETERMINISTIC)
        self.assertEqual(self.db.insert_calls, [])

    def test_ambiguous_auto_match_is_unresolved_without_llm(self):
        self.db.auto_match_error = ValueError("multiple matches")
        categorizer = FakeCategorizer(select_result(11))

        outcome = self.insert(categorizer=categorizer)

        self.assertEqual(outcome.status, TransactionStatus.UNRESOLVED)
        self.assertEqual(outcome.resolution, Resolution.DETERMINISTIC)
        self.assertEqual(outcome.reason, UnresolvedReason.INVALID_CHOICE)
        self.assertEqual(categorizer.contexts, [])

    def test_stale_auto_match_is_unresolved_without_llm(self):
        # V44: a stale mapping is surfaced deterministically in both
        # databases; it never silently reroutes to the LLM path.
        self.db.auto_match = ("Retired", "Gone")
        categorizer = FakeCategorizer(select_result(11))

        outcome = self.insert(categorizer=categorizer)

        self.assertEqual(outcome.status, TransactionStatus.UNRESOLVED)
        self.assertEqual(outcome.resolution, Resolution.DETERMINISTIC)
        self.assertEqual(outcome.reason, UnresolvedReason.INVALID_CHOICE)
        self.assertEqual(categorizer.contexts, [])
        self.assertEqual(self.db.insert_calls, [])


class TestParentsLlmFlow(ParentsFlowTestCase):
    def test_unknown_merchant_stays_shadow_without_authorization(self):
        categorizer = FakeCategorizer(select_result(11), authorized=False)

        with patch("builtins.input", side_effect=AssertionError("prompted")):
            outcome = self.insert(categorizer=categorizer)

        self.assertEqual(outcome.status, TransactionStatus.SHADOW)
        self.assertEqual(outcome.resolution, Resolution.LLM)
        self.assertEqual(outcome.suggested_choice_id, 11)
        self.assertEqual(self.db.insert_calls, [])
        ((context, packet),) = categorizer.calls
        self.assertEqual(context.database, "parents_finance")
        self.assertEqual(context.amount_minor_units, 4150)
        self.assertEqual(context.research_packet_sha256, packet.packet_sha256)

    def test_exact_approved_context_and_choice_inserts(self):
        categorizer = FakeCategorizer(select_result(44), authorized=True)

        outcome = self.insert(categorizer=categorizer)

        self.assertEqual(outcome.status, TransactionStatus.INSERTED)
        self.assertEqual(outcome.resolution, Resolution.LLM)
        self.assertEqual(categorizer.authorization_calls[0][2], 44)
        self.assertEqual(self.db.insert_calls[0][3:], (4, 44, "td_debit"))

    def test_authorized_ignore_choice_is_ignored_not_inserted(self):
        categorizer = FakeCategorizer(select_result(33), authorized=True)

        outcome = self.insert(categorizer=categorizer)

        self.assertEqual(outcome.status, TransactionStatus.IGNORED)
        self.assertEqual(outcome.resolution, Resolution.LLM)
        self.assertEqual(self.db.insert_calls, [])

    def test_abstain_is_unresolved_without_authorization_or_insert(self):
        categorizer = FakeCategorizer(
            EnrichedExecution(decision=EnrichedAbstain("thin", "f" * 64)),
            authorized=True,
        )

        outcome = self.insert(categorizer=categorizer)

        self.assertEqual(outcome.status, TransactionStatus.UNRESOLVED)
        self.assertEqual(outcome.reason, UnresolvedReason.ABSTAINED)
        self.assertEqual(categorizer.authorization_calls, [])
        self.assertEqual(self.db.insert_calls, [])

    def test_suggestion_is_recorded_and_writes_nothing(self):
        decision = EnrichedSuggestion(
            category_name="Misc",
            subcategory_name="Gadgets",
            parent_category_id=None,
            rationale="widgets",
            evidence_urls=(EVIDENCE_URL,),
            context_fingerprint="f" * 64,
        )
        categorizer = FakeCategorizer(
            EnrichedExecution(decision=decision), authorized=True
        )

        outcome = self.insert(categorizer=categorizer)

        self.assertEqual(outcome.status, TransactionStatus.SUGGESTED)
        (stored,) = self.db.suggestions
        self.assertEqual(outcome.suggestion_id, stored.suggestion_id)
        self.assertEqual(stored.subcategory_name, "Gadgets")
        self.assertEqual(self.db.insert_calls, [])

    def test_provider_failure_keeps_its_reason(self):
        categorizer = FakeCategorizer(
            EnrichedExecution(reason=UnresolvedReason.TIMEOUT)
        )

        self.assertEqual(
            self.insert(categorizer=categorizer).reason, UnresolvedReason.TIMEOUT
        )

    def test_choice_outside_live_categories_is_unresolved(self):
        categorizer = FakeCategorizer(select_result(999), authorized=True)

        outcome = self.insert(categorizer=categorizer)

        self.assertEqual(outcome.status, TransactionStatus.UNRESOLVED)
        self.assertEqual(outcome.reason, UnresolvedReason.INVALID_CHOICE)
        self.assertEqual(self.db.insert_calls, [])

    def test_unusable_packet_reports_its_reason_without_a_provider_call(self):
        for reason in (
            UnresolvedReason.RESEARCH_MISSING,
            UnresolvedReason.RESEARCH_STALE,
            UnresolvedReason.RESEARCH_TAMPERED,
            UnresolvedReason.RESEARCH_UNAPPROVED,
            UnresolvedReason.RESEARCH_IRRELEVANT,
        ):
            for categorizer in (FakeCategorizer(authorized=True), None):
                with self.subTest(reason=reason, categorizer=categorizer):
                    self.db.packet_reason = reason

                    outcome = self.insert(categorizer=categorizer)

                    self.assertEqual(outcome.reason, reason)
                    self.assertEqual(getattr(categorizer, "calls", []), [])
                    self.assertEqual(self.db.insert_calls, [])

    def test_cron_run_never_prompts_and_returns_typed_outcome(self):
        self.db = FakeParentsFinanceDB(cron=True)
        categorizer = FakeCategorizer(select_result(11), authorized=False)

        with patch("builtins.input", side_effect=AssertionError("prompted")):
            outcome = self.insert(categorizer=categorizer)

        self.assertEqual(outcome.status, TransactionStatus.SHADOW)
        self.assertEqual(self.db.insert_calls, [])

    def test_missing_categorizer_returns_provider_error_without_prompt(self):
        with patch("builtins.input", side_effect=AssertionError("prompted")):
            outcome = self.insert()

        self.assertEqual(outcome.status, TransactionStatus.UNRESOLVED)
        self.assertEqual(outcome.reason, UnresolvedReason.PROVIDER_ERROR)
        self.assertEqual(self.db.insert_calls, [])


class TestParentsHeldRows(ParentsFlowTestCase):
    """V2/V3: rules win; unmatched transfers, cheques and cash stay local."""

    def test_unmatched_held_rows_make_no_packet_or_provider_call(self):
        for merchant in ("CAD DRAFT JANE EXAMPLE", "TD ATM W/D 004"):
            with self.subTest(merchant=merchant):
                categorizer = FakeCategorizer(authorized=True)

                outcome = self.insert(categorizer=categorizer, merchant=merchant)

                self.assertEqual(
                    outcome.reason, UnresolvedReason.MANUAL_CONTEXT_REQUIRED
                )
                self.assertEqual(categorizer.calls, [])
                self.assertEqual(self.db.resolved_merchants, [])
                self.assertEqual(self.db.insert_calls, [])

    def test_a_rule_matched_cash_row_still_resolves(self):
        self.db.auto_match = ("Home", "Rent")
        categorizer = FakeCategorizer()

        outcome = self.insert(categorizer=categorizer, merchant="TD ATM W/D 004")

        self.assertEqual(outcome.status, TransactionStatus.INSERTED)
        self.assertEqual(outcome.resolution, Resolution.DETERMINISTIC)
        self.assertEqual(categorizer.calls, [])

    def test_markers_inside_an_ordinary_token_are_not_held(self):
        for merchant in ("NEW/DEAL SHOP", "XCHQMART"):
            with self.subTest(merchant=merchant):
                outcome = self.insert(categorizer=FakeCategorizer(), merchant=merchant)

                self.assertEqual(outcome.status, TransactionStatus.SHADOW)


class TestTaxonomySnapshotAndContextReason(ParentsFlowTestCase):
    def test_parents_taxonomy_read_once_across_rows(self):
        reads = []
        original_read = self.db.get_subcategory_and_category

        def counting_read():
            reads.append(1)
            return original_read()

        self.db.get_subcategory_and_category = counting_read
        categorizer = FakeCategorizer(select_result(11), authorized=False)

        for merchant in ("UNKNOWN SHOP", "OTHER SHOP"):
            outcome = self.db.insert_expense(
                self.transaction_date, merchant, 41.5, "td_debit", None, categorizer
            )
            self.assertEqual(outcome.status, TransactionStatus.SHADOW)

        self.assertEqual(len(reads), 1)

    def test_non_cent_amount_is_unresolved_invalid_context(self):
        categorizer = FakeCategorizer(select_result(11))

        outcome = self.db.insert_expense(
            self.transaction_date, "HYDRO ONE", 12.345, "td_debit", None, categorizer
        )

        self.assertEqual(outcome.status, TransactionStatus.UNRESOLVED)
        self.assertEqual(outcome.reason, UnresolvedReason.INVALID_CONTEXT)
        self.assertEqual(categorizer.contexts, [])
        self.assertEqual(self.db.insert_calls, [])


class TestStrictSubstringRule(unittest.TestCase):
    """Two matching substring rules are a data error, not a silent pick (V44)."""

    ROWS = (
        ("coffee", "Food", "Restaurants & Cafes"),
        ("shop", "Misc", "Other"),
    )

    def make_db(self):
        db = ParentsFinanceDB.__new__(ParentsFinanceDB)

        def select(query, params=None):
            return [] if "merchant_name_auto_match" in query else self.ROWS

        db.select = select
        return db

    def test_two_matching_rules_raise(self):
        with self.assertRaises(ValueError) as caught:
            self.make_db().get_auto_match_category("CORNER COFFEE SHOP")

        self.assertIn("Multiple categories found", str(caught.exception))

    def test_one_matching_rule_still_resolves(self):
        self.assertEqual(
            self.make_db().get_auto_match_category("COFFEE TIME"),
            ("Food", "Restaurants & Cafes"),
        )


if __name__ == "__main__":
    unittest.main()
