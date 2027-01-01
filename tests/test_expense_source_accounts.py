"""Offline tests for stored expense source accounts."""

import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

import polars as pl

from db.my_finance import MyFinanceDB
from scripts import shadow_audit
from services.enriched_categorization import PacketResolution
from services.llm_categorizer import EnrichedExecution, EnrichedSelect
from services.research_packets import (
    FetchedPage,
    PacketStatus,
    ResearchPacket,
    SearchResult,
)
from services.transaction_categorization import (
    Resolution,
    TransactionOutcome,
    TransactionStatus,
)
from services.transaction_processor import TransactionProcessor
from sources.registry import CARD_TYPES, source_account_code

EVIDENCE_URL = "https://example.test/about"

CHOICES = [
    {
        "subcategory_id": 1,
        "category_id": 1,
        "subcategory_name": "Grocery",
        "category_name": "Food",
    },
    {
        "subcategory_id": 2,
        "category_id": 2,
        "subcategory_name": "Ignore",
        "category_name": "Misc",
    },
]


def make_packet(merchant: str) -> ResearchPacket:
    return ResearchPacket(
        normalized_merchant=merchant,
        derived_query=merchant,
        status=PacketStatus.COMPLETE,
        searched_at="2026-09-17T12:00:00+00:00",
        search_results=(
            SearchResult(
                position=0,
                site_name="Example",
                title="Example",
                snippet="An example site",
                url=EVIDENCE_URL,
            ),
        ),
        fetched_pages=(
            FetchedPage(
                url=EVIDENCE_URL,
                final_url=EVIDENCE_URL,
                title="Example",
                description="An example site",
                text="An example page body.",
                relevance_matched_tokens=("example",),
            ),
        ),
    )


class FakeCategorizer:
    def __init__(self, choice_id=1, authorized=True):
        self.choice_id = choice_id
        self.authorized = authorized
        self.calls = []

    def categorize_enriched(self, context, packet):
        self.calls.append((context, packet))
        return EnrichedExecution(
            decision=EnrichedSelect(
                choice_id=self.choice_id,
                evidence_urls=(EVIDENCE_URL,),
                context_fingerprint="f" * 64,
            )
        )

    def can_write_enriched(self, context, packet, choice_id):
        return self.authorized


class FakeSourceFinanceDB(MyFinanceDB):
    """Real expense decision logic; no database connection."""

    def __init__(self):
        self.exact_duplicate = False
        self.reimbursement_duplicate = False
        self.reference = None
        self.choices = list(CHOICES)
        self.insert_calls = []
        self.check_calls = []
        self.insert_result = 1
        self._packet_resolver = lambda merchant: PacketResolution(
            packet=make_packet(merchant)
        )
        self._suggestion_recorder = lambda suggestion: suggestion

    def check_if_expense_exists(self, date, merchant, cost, card_type=None):
        self.check_calls.append((date, merchant, cost, card_type))
        return self.exact_duplicate

    def check_if_reimbursement_expense_exists(self, date, merchant):
        return self.reimbursement_duplicate

    def _is_reimbursement_merchant(self, merchant):
        return False

    def get_categorization_choices(self):
        return list(self.choices)

    def get_auto_match_category(self, merchant):
        return self.reference

    def _insert_expense_row(
        self, date, merchant, cost, category_id, subcategory_id, source_account
    ):
        self.insert_calls.append(
            (date, merchant, cost, category_id, subcategory_id, source_account)
        )
        return self.insert_result


class TestSourceAccountRegistry(unittest.TestCase):
    def test_every_registered_type_has_a_stored_code(self):
        for card_type in CARD_TYPES:
            with self.subTest(card_type=card_type):
                expected = "amex" if card_type == "amex_annual" else card_type
                self.assertEqual(source_account_code(card_type), expected)

    def test_only_the_two_amex_import_types_share_an_account(self):
        aliases = {
            card_type
            for card_type in CARD_TYPES
            if source_account_code(card_type) != card_type
        }
        self.assertEqual(aliases, {"amex_annual"})

    def test_membership_is_exact_and_missing_blank_or_unknown_is_rejected(self):
        for bad in (
            "",
            " ",
            "\t",
            " amex",
            "amex ",
            "AMEX",
            "amex_annual ",
            "unknown_card",
            None,
            True,
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                source_account_code(bad)


class TestSourceAccountWrites(unittest.TestCase):
    def setUp(self):
        self.db = FakeSourceFinanceDB()
        self.day = date(2026, 9, 15)

    def test_rule_path_stores_the_selected_account_and_normalizes_annual_amex(self):
        self.db.reference = ("Food", "Grocery")

        outcome = self.db.insert_expense(
            self.day, "TEST SHOP", 20.0, "amex_annual", "Services"
        )

        self.assertEqual(outcome.status, TransactionStatus.INSERTED)
        self.assertEqual(outcome.resolution, Resolution.DETERMINISTIC)
        self.assertEqual(
            self.db.insert_calls,
            [(self.day, "TEST SHOP", 20.0, 1, 1, "amex")],
        )

    def test_other_registered_types_store_their_registry_key(self):
        self.db.reference = ("Food", "Grocery")

        outcome = self.db.insert_expense(self.day, "TEST SHOP", 20.0, "ws_credit", None)

        self.assertEqual(outcome.status, TransactionStatus.INSERTED)
        self.assertEqual(self.db.insert_calls[0][5], "ws_credit")

    def test_llm_select_path_stores_the_selected_account(self):
        categorizer = FakeCategorizer(choice_id=1, authorized=True)

        outcome = self.db.insert_expense(
            self.day, "OPENAI", 20.0, "ws_debit", None, categorizer=categorizer
        )

        self.assertEqual(outcome.status, TransactionStatus.INSERTED)
        self.assertEqual(outcome.resolution, Resolution.LLM)
        self.assertEqual(self.db.insert_calls[0][5], "ws_debit")

    def test_ignored_row_never_writes_even_with_a_valid_source(self):
        self.db.reference = ("Misc", "Ignore")

        outcome = self.db.insert_expense(self.day, "TEST SHOP", 20.0, "amex", None)

        self.assertEqual(outcome.status, TransactionStatus.IGNORED)
        self.assertEqual(self.db.insert_calls, [])

    def test_no_returned_id_means_duplicate_not_inserted(self):
        self.db.reference = ("Food", "Grocery")
        self.db.insert_result = None

        outcome = self.db.insert_expense(self.day, "TEST SHOP", 20.0, "amex", None)

        self.assertEqual(outcome.status, TransactionStatus.DUPLICATE)
        self.assertEqual(outcome.resolution, Resolution.DETERMINISTIC)
        self.assertEqual(len(self.db.insert_calls), 1)

    def test_invalid_source_is_rejected_before_precheck_or_write(self):
        self.db.reference = ("Food", "Grocery")
        for bad in ("", " ", "\t", " amex", "AMEX", "unknown", None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.db.insert_expense(self.day, "TEST SHOP", 20.0, bad, None)
        self.assertEqual(self.db.check_calls, [])
        self.assertEqual(self.db.insert_calls, [])

    def test_amex_annual_precheck_uses_the_normalized_account(self):
        self.db.exact_duplicate = True

        outcome = self.db.insert_expense(
            self.day, "TEST SHOP", 20.0, "amex_annual", None
        )

        self.assertEqual(outcome.status, TransactionStatus.DUPLICATE)
        self.assertEqual(self.db.check_calls, [(self.day, "TEST SHOP", 20.0, "amex")])
        self.assertEqual(self.db.insert_calls, [])

    def test_manual_save_stores_the_selected_account_and_resolution(self):
        outcome = self.db.insert_manual_transfer(
            self.day, "Interac e-Transfer: Example", 20.0, 1, "amex_annual"
        )

        self.assertEqual(outcome.status, TransactionStatus.INSERTED)
        self.assertEqual(outcome.resolution, Resolution.MANUAL)
        self.assertEqual(self.db.insert_calls[0][5], "amex")
        self.assertEqual(self.db.check_calls[0][3], "amex")

    def test_manual_save_rejects_missing_or_unregistered_types_before_writing(self):
        for bad in (None, "", " ", " amex", "AMEX", "unknown"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.db.insert_manual_transfer(
                    self.day, "Interac e-Transfer: Example", 20.0, 1, bad
                )
        self.assertEqual(self.db.insert_calls, [])

    def test_manual_save_duplicate_never_writes(self):
        self.db.exact_duplicate = True

        outcome = self.db.insert_manual_transfer(
            self.day, "Interac e-Transfer: Example", 20.0, 1, "ws_debit"
        )

        self.assertEqual(outcome.status, TransactionStatus.DUPLICATE)
        self.assertEqual(outcome.resolution, Resolution.MANUAL)
        self.assertEqual(self.db.insert_calls, [])


class TestSourceAccountLookups(unittest.TestCase):
    def setUp(self):
        self.db = MyFinanceDB.__new__(MyFinanceDB)
        self.calls = []
        self.rows = [(1,)]

        def select(query, params=None):
            self.calls.append((query, params))
            return list(self.rows)

        self.db.select = select
        self.day = date(2026, 9, 15)

    def test_known_source_query_matches_that_source_or_null(self):
        self.db.check_if_expense_exists(self.day, "TEST SHOP", 20.0, "ws_credit")
        self.db.check_if_expense_exists(self.day, "TEST SHOP", 20.0, "amex_annual")

        first, second = self.calls
        self.assertIn("(source_account = %s OR source_account IS NULL)", first[0])
        self.assertEqual(first[1][-1], "ws_credit")
        self.assertEqual(second[1][-1], "amex")

    def test_source_less_check_keeps_the_plain_key_lookup(self):
        self.db.check_if_expense_exists(self.day, "TEST SHOP", 20.0)

        query, params = self.calls[0]
        self.assertNotIn("source_account", query)
        self.assertEqual(params, (self.day, "TEST SHOP", 20.0))

    def test_invalid_source_is_rejected_by_lookups(self):
        for query in (
            lambda: self.db.check_if_expense_exists(
                self.day, "TEST SHOP", 20.0, "unknown"
            ),
            lambda: self.db.get_expense_id(self.day, "TEST SHOP", 20.0, "unknown"),
        ):
            with self.assertRaises(ValueError):
                query()

    def test_get_expense_id_without_source_refuses_an_ambiguous_key(self):
        self.rows = [(5,), (6,)]
        with self.assertRaisesRegex(ValueError, "Multiple expenses"):
            self.db.get_expense_id(self.day, "TEST SHOP", 20.0)

    def test_get_expense_id_with_source_returns_matching_row(self):
        self.rows = [(6,)]

        found = self.db.get_expense_id(self.day, "TEST SHOP", 20.0, source="ws_credit")

        self.assertEqual(found, 6)
        query, params = self.calls[0]
        self.assertIn("(source_account = %s OR source_account IS NULL)", query)
        self.assertEqual(params[-1], "ws_credit")

    def test_get_expense_id_accepts_an_explicit_id_when_ambiguous(self):
        self.rows = [(6,)]

        found = self.db.get_expense_id(self.day, "TEST SHOP", 20.0, expense_id=6)

        self.assertEqual(found, 6)
        self.assertIn("and id = %s", self.calls[0][0])
        self.assertEqual(self.calls[0][1][-1], 6)

    def test_explicit_id_must_belong_to_the_key(self):
        self.rows = []
        with self.assertRaises(ValueError):
            self.db.get_expense_id(self.day, "TEST SHOP", 20.0, expense_id=6)

    def test_get_expense_id_missing_key_raises(self):
        self.rows = []
        with self.assertRaisesRegex(ValueError, "No expense"):
            self.db.get_expense_id(self.day, "TEST SHOP", 20.0, "amex")


class TestProcessorSourceThreading(unittest.TestCase):
    def frame(self):
        return pl.DataFrame(
            {
                "date": [date(2026, 9, 15)],
                "merchant": ["OPENAI"],
                "cost": [20.0],
                "cc_category": ["Services"],
            }
        )

    def test_precheck_uses_normalized_account_and_insert_keeps_selected_type(self):
        database = Mock()
        database.check_if_expense_exists.return_value = False
        database.insert_expense.return_value = TransactionOutcome(
            TransactionStatus.INSERTED, Resolution.LLM
        )
        categorizer = object()
        processor = TransactionProcessor(database, Mock(), categorizer)

        processor._insert_transactions(self.frame(), "amex_annual")

        database.check_if_expense_exists.assert_called_once_with(
            date(2026, 9, 15), "OPENAI", 20.0, "amex"
        )
        args, kwargs = database.insert_expense.call_args
        self.assertEqual(
            args, (date(2026, 9, 15), "OPENAI", 20.0, "amex_annual", "Services")
        )
        self.assertIs(kwargs["categorizer"], categorizer)

    def test_duplicate_precheck_uses_source_and_never_inserts(self):
        database = Mock()
        database.check_if_expense_exists.return_value = True
        processor = TransactionProcessor(database, Mock(), object())

        totals, _, _ = processor._insert_transactions(self.frame(), "ws_credit")

        self.assertEqual(totals[TransactionStatus.DUPLICATE], 1)
        database.check_if_expense_exists.assert_called_once_with(
            date(2026, 9, 15), "OPENAI", 20.0, "ws_credit"
        )
        database.insert_expense.assert_not_called()

    def test_invalid_source_is_rejected_before_reading_or_writing(self):
        database = Mock()
        loader = Mock()
        processor = TransactionProcessor(database, loader, object())

        with self.assertRaises(ValueError):
            processor._insert_transactions(self.frame(), "")
        with self.assertRaises(ValueError):
            processor.process_files(" unknown ", ["statement.csv"])

        database.check_if_expense_exists.assert_not_called()
        database.insert_expense.assert_not_called()
        loader.load.assert_not_called()


class TestShadowAuditSourceLookup(unittest.TestCase):
    def test_duplicate_precheck_uses_the_amex_account(self):
        database_calls = []

        class AuditDB:
            def get_categorization_choices(self):
                return []

            def check_if_expense_exists(self, *args):
                database_calls.append(args)
                return True

            def get_auto_match_category(self, merchant):
                raise AssertionError("duplicate must not be matched")

        class AuditLoader:
            def load(self, card_type, path):
                return pl.DataFrame(
                    {
                        "date": [date(2026, 9, 15)],
                        "merchant": ["OPENAI"],
                        "cost": [20.0],
                        "cc_category": ["Services"],
                    }
                )

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "statement.csv").write_text("")
            with (
                patch.object(shadow_audit, "Config", return_value=Mock()),
                patch.object(shadow_audit, "MyFinanceDB", return_value=AuditDB()),
                patch.object(
                    shadow_audit, "TransactionLoader", return_value=AuditLoader()
                ),
                patch.object(shadow_audit, "FOLDER", root),
                patch.object(shadow_audit, "REPORT", root / "report.json"),
            ):
                code = shadow_audit.main()

        self.assertEqual(code, 0)
        self.assertEqual(
            database_calls,
            [(date(2026, 9, 15), "OPENAI", 20.0, "amex")],
        )


if __name__ == "__main__":
    unittest.main()
