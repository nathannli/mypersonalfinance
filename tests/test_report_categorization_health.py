"""Offline tests for scripts/report_categorization_health.py.

Every case builds its taxonomy, rules and expenses in memory. The report is a
pure function precisely so this file needs no database and no network.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from scripts.report_categorization_health import (
    AcceptedMerchant,
    Expense,
    Rule,
    TaxonomyEntry,
    build_report,
    load_allowlist,
    replay,
    render_text,
)
from utils.repo_paths import repo_root

TAXONOMY = [
    TaxonomyEntry(1, "Food", "Grocery"),
    TaxonomyEntry(2, "Food", "Eating Out"),
    TaxonomyEntry(3, "Commuting", "Rides"),
    TaxonomyEntry(4, "Misc", "Other"),
    TaxonomyEntry(5, "Shopping", "Misc"),
    TaxonomyEntry(6, "Shopping", "Electronics"),
    TaxonomyEntry(7, "Full Reimburse", "Full Reimburse"),
    TaxonomyEntry(8, "Travel", "Travel"),
    TaxonomyEntry(9, "Travel", "China2026"),
    TaxonomyEntry(10, "Travel", "Paris2026"),
    TaxonomyEntry(11, "Shopping", "Gift Cards"),
]


def expense(merchant: str, category: str, subcategory: str, cost: str) -> Expense:
    return Expense(merchant, category, subcategory, Decimal(cost))


class TestReplay(unittest.TestCase):
    def test_exact_match_wins_over_substring(self):
        exact = {"METRO  752": ("Food", "Grocery")}
        substrings = [Rule("metro", "Shopping", "Misc")]

        self.assertEqual(replay("METRO  752", exact, substrings), ("Food", "Grocery"))

    def test_first_matching_substring_wins(self):
        substrings = [
            Rule("uber eats", "Food", "Food Delivery"),
            Rule("uber", "Commuting", "Rides"),
        ]

        self.assertEqual(
            replay("UBER EATS TORONTO", {}, substrings),
            ("Food", "Food Delivery"),
        )

    def test_substring_rule_is_matched_against_lowercased_merchant(self):
        substrings = [Rule("amzn", "Shopping", "Amazon")]

        self.assertEqual(
            replay("AMZN MKTP CA*123", {}, substrings), ("Shopping", "Amazon")
        )

    def test_short_rule_does_not_match_inside_a_longer_word(self):
        substrings = [Rule("esso", "Commuting", "Gas")]

        self.assertIsNone(replay("ISTANBUL CAFE & ESPRESSO", {}, substrings))
        self.assertEqual(
            replay("ESSO CIRCLE K 0302", {}, substrings), ("Commuting", "Gas")
        )

    def test_no_match_is_none(self):
        self.assertIsNone(replay("A NEW RESTAURANT", {}, []))
        self.assertIsNone(
            replay("A NEW RESTAURANT", {}, [Rule("grocery", "Food", "Grocery")])
        )


class TestReportSections(unittest.TestCase):
    def test_contradictions_are_grouped_with_rows_and_spend(self):
        report = build_report(
            TAXONOMY,
            {},
            [Rule("uber eats", "Food", "Food Delivery")],
            [
                expense("UBER EATS A", "Commuting", "Rides", "10.00"),
                expense("UBER EATS B", "Commuting", "Rides", "15.50"),
                expense("UBER EATS C", "Food", "Food Delivery", "20.00"),
            ],
        )

        self.assertEqual(report["summary"]["contradictions"], 2)
        self.assertEqual(report["summary"]["matched"], 3)
        self.assertEqual(
            report["contradictions"],
            [
                {
                    "stored_category": "Commuting",
                    "stored_subcategory": "Rides",
                    "rule_category": "Food",
                    "rule_subcategory": "Food Delivery",
                    "rows": 2,
                    "spend": 25.5,
                }
            ],
        )

    def test_unruled_recurring_uses_the_row_threshold(self):
        report = build_report(
            TAXONOMY,
            {},
            [],
            [
                expense("ONE OFF", "Food", "Eating Out", "5.00"),
                expense("RAMEN SHOP", "Food", "Eating Out", "10.00"),
                expense("RAMEN SHOP", "Food", "Eating Out", "10.00"),
                expense("RAMEN SHOP", "Food", "Eating Out", "10.00"),
            ],
        )

        self.assertEqual(report["summary"]["unruled"], 4)
        self.assertEqual(
            report["unruled_recurring"],
            [
                {
                    "merchant": "RAMEN SHOP",
                    "category": "Food",
                    "subcategory": "Eating Out",
                    "rows": 3,
                    "spend": 30.0,
                }
            ],
        )

    def test_broken_rules_are_reported_for_both_tables(self):
        report = build_report(
            TAXONOMY,
            {"OLD MERCHANT": ("Food", "Missing")},
            [Rule("pattern", "Food", "Grocery")],
            [],
        )

        self.assertEqual(len(report["broken_rules"]), 1)
        self.assertEqual(report["broken_rules"][0]["kind"], "exact")
        self.assertEqual(report["broken_rules"][0]["subcategory"], "Missing")

        report = build_report(TAXONOMY, {}, [Rule("pattern", "Food", "Missing")], [])
        self.assertEqual(len(report["broken_rules"]), 1)
        self.assertEqual(report["broken_rules"][0]["kind"], "substring")

    def test_dead_subcategories_need_no_rows_and_no_rules(self):
        report = build_report(
            TAXONOMY,
            {},
            [Rule("electronics", "Shopping", "Electronics")],
            [expense("MARKET", "Food", "Grocery", "10.00")],
        )

        dead = {
            (item["category"], item["subcategory"])
            for item in report["dead_subcategories"]
        }
        # Eating Out, Rides, Misc/Other and Shopping/Misc have neither rows
        # nor rules.
        self.assertIn(("Food", "Eating Out"), dead)
        self.assertIn(("Misc", "Other"), dead)
        self.assertNotIn(("Shopping", "Electronics"), dead)
        self.assertNotIn(("Food", "Grocery"), dead)

    def test_misc_composition_covers_both_catch_all_buckets(self):
        report = build_report(
            TAXONOMY,
            {},
            [],
            [
                expense("AMZN MKTP CA", "Misc", "Other", "25.00"),
                expense("AMZN MKTP CA", "Misc", "Other", "25.00"),
                expense("LONGO'S", "Shopping", "Misc", "100.00"),
                expense("FARM BOY", "Food", "Grocery", "40.00"),
            ],
        )

        self.assertEqual(
            report["misc_composition"][0],
            {
                "category": "Shopping",
                "subcategory": "Misc",
                "merchant": "LONGO'S",
                "rows": 1,
                "spend": 100.0,
            },
        )
        self.assertEqual(
            {
                (item["category"], item["merchant"])
                for item in report["misc_composition"]
            },
            {("Misc", "AMZN MKTP CA"), ("Shopping", "LONGO'S")},
        )

    def test_full_reimburse_stored_row_is_an_override_not_a_contradiction(self):
        report = build_report(
            TAXONOMY,
            {},
            [Rule("newegg", "Shopping", "Electronics")],
            [expense("NEWEGG CANADA", "Full Reimburse", "Full Reimburse", "100.00")],
        )

        self.assertEqual(report["summary"]["contradictions"], 0)
        self.assertEqual(report["summary"]["overrides"], 1)
        self.assertEqual(report["contradictions"], [])
        self.assertEqual(report["overrides"][0]["reason"], "stored in Full Reimburse")
        # A disagreement is neither agreement nor a contradiction.
        self.assertEqual(report["summary"]["agreement_rate"], 0.0)

    def test_rule_targeting_full_reimburse_is_an_override(self):
        report = build_report(
            TAXONOMY,
            {"PRESTO": ("Full Reimburse", "Full Reimburse")},
            [],
            [expense("PRESTO", "Commuting", "Transit", "10.00")],
        )

        self.assertEqual(report["summary"]["contradictions"], 0)
        self.assertEqual(report["summary"]["overrides"], 1)
        self.assertEqual(
            report["overrides"][0]["reason"], "rule target is Full Reimburse"
        )

    def test_trip_rows_are_overrides_for_every_trip_subcategory(self):
        report = build_report(
            TAXONOMY,
            {},
            [Rule("starbucks", "Food", "Coffee & Snacks")],
            [
                expense("STARBUCKS A", "Travel", "Travel", "5.00"),
                expense("STARBUCKS B", "Travel", "China2026", "5.00"),
                expense("STARBUCKS C", "Travel", "Paris2026", "5.00"),
            ],
        )

        self.assertEqual(report["summary"]["contradictions"], 0)
        self.assertEqual(report["summary"]["overrides"], 3)
        self.assertEqual({item["reason"] for item in report["overrides"]}, {"trip row"})

    def test_a_real_contradiction_is_still_counted(self):
        report = build_report(
            TAXONOMY,
            {},
            [Rule("newegg", "Shopping", "Electronics")],
            [expense("NEWEGG CANADA", "Shopping", "Misc", "100.00")],
        )

        self.assertEqual(report["summary"]["contradictions"], 1)
        self.assertEqual(report["summary"]["overrides"], 0)

    def test_dead_subcategory_check_compares_pairs_not_names(self):
        # `Entertainment / Other` has a rule, so a name-only check would mark
        # `Misc / Other` dead even though it has neither rows nor rules.
        taxonomy = [
            TaxonomyEntry(1, "Misc", "Other"),
            TaxonomyEntry(2, "Entertainment", "Other"),
            TaxonomyEntry(3, "Food", "Grocery"),
        ]
        report = build_report(
            taxonomy,
            {},
            [Rule("market", "Entertainment", "Other")],
            [expense("MARKET", "Food", "Grocery", "10.00")],
        )

        dead = {
            (item["category"], item["subcategory"])
            for item in report["dead_subcategories"]
        }
        self.assertIn(("Misc", "Other"), dead)
        self.assertNotIn(("Entertainment", "Other"), dead)

    def test_live_pair_with_expenses_is_not_dead_even_if_names_are_shared(self):
        taxonomy = [
            TaxonomyEntry(1, "Misc", "Other"),
            TaxonomyEntry(2, "Entertainment", "Other"),
        ]
        report = build_report(
            taxonomy, {}, [], [expense("SHOW", "Entertainment", "Other", "10.00")]
        )

        dead = {
            (item["category"], item["subcategory"])
            for item in report["dead_subcategories"]
        }
        self.assertNotIn(("Entertainment", "Other"), dead)
        self.assertIn(("Misc", "Other"), dead)

    def test_agreement_rate_counts_matched_rows_only(self):
        report = build_report(
            TAXONOMY,
            {"GOOD": ("Food", "Grocery"), "BAD": ("Food", "Grocery")},
            [],
            [
                expense("GOOD", "Food", "Grocery", "1.00"),
                expense("BAD", "Food", "Eating Out", "1.00"),
                expense("UNKNOWN", "Food", "Eating Out", "1.00"),
            ],
        )

        self.assertEqual(report["summary"]["matched"], 2)
        self.assertEqual(report["summary"]["contradictions"], 1)
        self.assertEqual(report["summary"]["agreement_rate"], round(1 / 3, 4))

    def test_empty_database_reports_zeroes_without_dividing_by_zero(self):
        report = build_report(TAXONOMY, {}, [], [])

        self.assertEqual(report["summary"]["rows"], 0)
        self.assertEqual(report["summary"]["agreement_rate"], 0.0)
        self.assertEqual(report["contradictions"], [])


class TestTextRendering(unittest.TestCase):
    def test_rendered_report_names_every_section(self):
        report = build_report(
            TAXONOMY,
            {},
            [Rule("uber eats", "Food", "Food Delivery")],
            [expense("UBER EATS", "Commuting", "Rides", "10.00")],
        )

        rendered = render_text(report)

        for heading in (
            "finance categorization health",
            "broken rules",
            "rule contradictions",
            "intentional overrides",
            "unruled recurring merchants",
            "subcategories with no rules and no rows",
            "catch-all composition",
        ):
            self.assertIn(heading, rendered)


class TestGiftCardOverride(unittest.TestCase):
    def test_round_multiple_at_grocery_store_is_a_gift_card_override(self):
        report = build_report(
            TAXONOMY,
            {},
            [Rule("longo's", "Food", "Grocery"), Rule("metro ", "Food", "Grocery")],
            [
                expense("LONGO'S # 5", "Shopping", "Gift Cards", "200.00"),
                expense("METRO  752", "Shopping", "Gift Cards", "100.00"),
            ],
        )

        self.assertEqual(report["summary"]["contradictions"], 0)
        self.assertEqual(report["summary"]["overrides"], 2)
        self.assertEqual(
            {item["reason"] for item in report["overrides"]}, {"gift-card pattern"}
        )
        self.assertEqual(report["overrides"][0]["spend"], 300.0)

    def test_non_round_gift_card_is_a_real_contradiction(self):
        report = build_report(
            TAXONOMY,
            {},
            [Rule("longo's", "Food", "Grocery")],
            [expense("LONGO'S # 5", "Shopping", "Gift Cards", "203.47")],
        )

        self.assertEqual(report["summary"]["contradictions"], 1)
        self.assertEqual(report["summary"]["overrides"], 0)

    def test_round_amount_at_another_merchant_is_a_real_contradiction(self):
        report = build_report(
            TAXONOMY,
            {},
            [Rule("farm boy", "Food", "Grocery")],
            [expense("FARM BOY #28", "Shopping", "Gift Cards", "200.00")],
        )

        self.assertEqual(report["summary"]["contradictions"], 1)
        self.assertEqual(report["summary"]["overrides"], 0)


class TestAcceptedUnruledAllowlist(unittest.TestCase):
    def test_allowlisted_recurring_merchant_leaves_the_new_queue(self):
        accepted = [
            AcceptedMerchant(
                "RAMEN SHOP", "Food", "Eating Out", "occasional restaurant"
            )
        ]
        report = build_report(
            TAXONOMY,
            {},
            [],
            [expense("RAMEN SHOP", "Food", "Eating Out", "10.00")] * 3,
            accepted,
        )

        self.assertEqual(report["unruled_recurring"], [])
        self.assertEqual(report["summary"]["unruled"], 3)
        self.assertEqual(report["summary"]["unruled_accepted"], 3)
        self.assertEqual(
            report["accepted_unruled"],
            [
                {
                    "merchant": "RAMEN SHOP",
                    "category": "Food",
                    "subcategory": "Eating Out",
                    "rows": 3,
                    "spend": 30.0,
                    "reason": "occasional restaurant",
                }
            ],
        )

    def test_allowlist_is_keyed_by_merchant_and_pair(self):
        accepted = [AcceptedMerchant("MARKET", "Food", "Grocery", "accepted")]
        report = build_report(
            TAXONOMY,
            {},
            [],
            [expense("MARKET", "Food", "Eating Out", "10.00")] * 3,
            accepted,
        )

        self.assertEqual(len(report["unruled_recurring"]), 1)
        self.assertEqual(report["accepted_unruled"], [])

    def test_below_threshold_allowlisted_merchant_is_neither_new_nor_stale(self):
        accepted = [AcceptedMerchant("MARKET", "Food", "Grocery", "accepted")]
        report = build_report(
            TAXONOMY,
            {},
            [],
            [expense("MARKET", "Food", "Grocery", "10.00")],
            accepted,
        )

        self.assertEqual(report["unruled_recurring"], [])
        self.assertEqual(report["accepted_unruled"], [])
        self.assertEqual(report["stale_allowlist"], [])
        self.assertEqual(report["summary"]["unruled_accepted"], 1)

    def test_allowlist_entry_matching_no_unruled_row_is_stale(self):
        accepted = [AcceptedMerchant("GONE SHOP", "Food", "Grocery", "accepted")]
        report = build_report(
            TAXONOMY,
            {},
            [],
            [expense("MARKET", "Food", "Grocery", "10.00")],
            accepted,
        )

        self.assertEqual(
            report["stale_allowlist"],
            [
                {
                    "merchant": "GONE SHOP",
                    "category": "Food",
                    "subcategory": "Grocery",
                    "reason": "accepted",
                }
            ],
        )

    def test_rendered_report_segments_accepted_from_new(self):
        accepted = [
            AcceptedMerchant(
                "RAMEN SHOP", "Food", "Eating Out", "occasional restaurant"
            )
        ]
        report = build_report(
            TAXONOMY,
            {},
            [],
            [expense("RAMEN SHOP", "Food", "Eating Out", "10.00")] * 3,
            accepted,
        )

        rendered = render_text(report)

        self.assertIn("unruled recurring merchants (>= 3 rows, 0 new)", rendered)
        self.assertIn("accepted unruled merchants (1 allowlisted)", rendered)
        self.assertIn("stale allowlist entries (0)", rendered)


class TestAllowlistLoading(unittest.TestCase):
    def test_missing_file_is_an_empty_allowlist(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "allowlist.json"

            self.assertEqual(load_allowlist(path), [])

    def test_entries_are_read_with_their_reason(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "allowlist.json"
            path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "accepted": [
                            {
                                "merchant": "RAMEN SHOP",
                                "category": "Food",
                                "subcategory": "Eating Out",
                                "reason": "occasional restaurant",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                load_allowlist(path),
                [
                    AcceptedMerchant(
                        "RAMEN SHOP", "Food", "Eating Out", "occasional restaurant"
                    )
                ],
            )

    def test_entry_without_a_reason_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "allowlist.json"
            path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "accepted": [
                            {
                                "merchant": "RAMEN SHOP",
                                "category": "Food",
                                "subcategory": "Eating Out",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            with self.assertRaises(ValueError):
                load_allowlist(path)

    def test_duplicate_entry_is_rejected(self):
        entry = {
            "merchant": "RAMEN SHOP",
            "category": "Food",
            "subcategory": "Eating Out",
            "reason": "occasional restaurant",
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "allowlist.json"
            path.write_text(
                json.dumps({"version": 1, "accepted": [entry, entry]}),
                encoding="utf-8",
            )

            with self.assertRaises(ValueError):
                load_allowlist(path)

    def test_unknown_version_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "allowlist.json"
            path.write_text(
                json.dumps({"version": 2, "accepted": []}), encoding="utf-8"
            )

            with self.assertRaises(ValueError):
                load_allowlist(path)

    def test_allowlist_path_is_gitignored(self):
        # The file names real bank descriptors and this repository is public.
        ignore = (repo_root() / ".gitignore").read_text(encoding="utf-8")
        self.assertIn(".categorization-accepted-unruled.json", ignore)


if __name__ == "__main__":
    unittest.main()
