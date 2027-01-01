from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import date
from functools import partial
from typing import Any

import polars as pl

from db.base import PostgresDB
from services.deterministic_categorization import (
    DeterministicOutcome,
    DeterministicResolution,
    find_exact_auto_match,
    find_substring_auto_match,
    resolve_deterministic_choice,
    substring_rule_matches,
)
from services.enriched_categorization import PacketResolution, resolve_approved_packet
from services.llm_categorizer import (
    EnrichedAbstain,
    EnrichedDecision,
    EnrichedSelect,
    EnrichedSuggestion,
    LlmCategorizer,
)
from services.manual_etransfers import needs_manual_context
from services.research_packets import (
    CategorySuggestion,
    ResearchPacket,
    record_suggestion,
)
from services.transaction_categorization import (
    CanonicalContext,
    Resolution,
    TransactionOutcome,
    TransactionStatus,
    UnresolvedReason,
    build_canonical_context,
    normalize_context_text,
)
from sources.registry import source_account_code


class TwoLevelFinanceDB(PostgresDB):
    """The two-level taxonomy every supported database shares.

    `finance` and `parents_finance` differ only in their taxonomy rows, their
    merchant rules and a handful of database-specific policies. Everything
    else -- the category/subcategory join, the auto-match lookup, the insert
    shape and the packet-gated LLM path -- lives here once.
    """

    # Taxonomy snapshot: read once per run (V43). Class-level None default
    # so subclasses that skip __init__ still observe the lazy cache.
    _categorization_choices: list[dict[str, object]] | None = None

    # A second matching substring rule is a data error in parents_finance and
    # surfaces as INVALID_CHOICE (V44). finance keeps the first rule.
    strict_substring_match = False

    def __init__(
        self,
        database_name: str,
        debug: bool = False,
        packet_resolver: Callable[[str], PacketResolution] | None = None,
        suggestion_recorder: Callable[[CategorySuggestion], CategorySuggestion]
        | None = None,
    ):
        super().__init__(database_name=database_name, debug=debug)
        # Both default to this database's private research state, never
        # finance's: the partial binds the database name explicitly.
        self._packet_resolver = packet_resolver or partial(
            resolve_approved_packet, database=database_name
        )
        self._suggestion_recorder = suggestion_recorder or partial(
            record_suggestion, database=database_name
        )

    def get_subcategory_and_category(self) -> pl.DataFrame:
        """
        Get all subcategories and categories.
        """
        query = """
        select 
            subcategories.id as subcategory_id, 
            categories.id as category_id,
            subcategories.name as subcategory, 
            categories.name as category 
        from subcategories 
            join categories on 
                subcategories.category_id = categories.id
        """
        schema = {
            "subcategory_id": pl.Int64,
            "category_id": pl.Int64,
            "subcategory": pl.Utf8,
            "category": pl.Utf8,
        }
        return pl.DataFrame(self.select(query), schema=schema, orient="row").sort(
            by=["category", "subcategory"]
        )

    def get_categorization_choices(self) -> list[dict[str, object]]:
        if self._categorization_choices is None:
            self._categorization_choices = [
                {
                    "subcategory_id": row["subcategory_id"],
                    "category_id": row["category_id"],
                    "subcategory_name": row["subcategory"],
                    "category_name": row["category"],
                }
                for row in self.get_subcategory_and_category().iter_rows(named=True)
            ]
        return self._categorization_choices

    def statement_choice(
        self, choices: list[dict[str, object]], cc_category: str | None
    ) -> Callable[[], Mapping[str, object] | None] | None:
        """The database's own first look at the statement category.

        The shared base has none. `parents_finance` overrides this because its
        statement categories name subcategories directly; `finance` lets its
        card-type reference table decide.
        """
        return None

    def reference_choice(
        self,
        *,
        card_type: str,
        cc_category: str | None,
        merchant: str,
        amount: object,
        auto_match: Callable[[], tuple[str, str] | None],
    ) -> tuple[str, str] | None:
        """The category reference used when the statement category gives none.

        The shared base uses only the database's merchant table; a database
        with card-specific rules overrides this.
        """
        return auto_match()

    def resolve_deterministic(
        self,
        choices: list[dict[str, object]],
        *,
        merchant: str,
        amount: object,
        card_type: str = "",
        cc_category: str | None = None,
    ) -> DeterministicResolution:
        """Resolve one row through this database's own statement and rule policy.

        The loader and the gold validator both call this, so a card-specific,
        gift-card or statement-category rule has exactly one implementation
        (V1). Callers vary only in the spelling and card type they supply.
        """
        return resolve_deterministic_choice(
            choices=choices,
            reference_choice=partial(
                self.reference_choice,
                card_type=card_type,
                cc_category=cc_category,
                merchant=merchant,
                amount=amount,
                auto_match=partial(self.get_auto_match_category, merchant),
            ),
            statement_choice=self.statement_choice(choices, cc_category),
        )

    def _duplicate_before_matching(self, date: date, merchant: str) -> bool:
        """A database-specific duplicate check that precedes any matching."""
        return False

    def _should_skip_insert(
        self, date: date, merchant: str, choice: Mapping[str, object]
    ) -> bool:
        """A database-specific duplicate check just before the insert."""
        return False

    def _is_ignored(self, choice: Mapping[str, object]) -> bool:
        return (
            str(choice["category_name"]).strip().lower() == "ignore"
            or str(choice["subcategory_name"]).strip().lower() == "ignore"
        )

    def _insert_choice(
        self,
        date: date,
        merchant: str,
        cost: float,
        choice: Mapping[str, object],
        resolution: Resolution,
        source_account: str,
    ) -> TransactionOutcome:
        source_account = source_account_code(source_account)
        category_id = choice["category_id"]
        subcategory_id = choice["subcategory_id"]
        if (
            isinstance(category_id, bool)
            or not isinstance(category_id, int)
            or isinstance(subcategory_id, bool)
            or not isinstance(subcategory_id, int)
        ):
            return TransactionOutcome(
                TransactionStatus.UNRESOLVED,
                resolution,
                UnresolvedReason.INVALID_CHOICE,
            )
        if self._is_ignored(choice):
            return TransactionOutcome(TransactionStatus.IGNORED, resolution)
        if self._should_skip_insert(date, merchant, choice):
            return TransactionOutcome(TransactionStatus.DUPLICATE, resolution)
        inserted_id = self._insert_expense_row(
            date, merchant, cost, category_id, subcategory_id, source_account
        )
        if inserted_id is None:
            return TransactionOutcome(TransactionStatus.DUPLICATE, resolution)
        return TransactionOutcome(TransactionStatus.INSERTED, resolution)

    def _insert_expense_row(
        self,
        date: date,
        merchant: str,
        cost: float,
        category_id: int,
        subcategory_id: int,
        source_account: str,
    ) -> int | None:
        """Write one new expense and return its id, or None for a duplicate.

        The NOT EXISTS guard skips a matching historical NULL-source row,
        because the partial indexes cannot enforce a match against a known
        source. The partial-index conflict clause absorbs concurrent inserts of
        the same known source. The existing connection/cursor pattern lives
        here locally because PostgresDB.insert discards results.
        """
        query = (
            "insert into expenses "
            "(date, merchant, cost, category_id, subcategory_id, source_account) "
            "select %s, %s, %s, %s, %s, %s "
            "where not exists ("
            "select 1 from expenses where date = %s and merchant = %s "
            "and cost = %s and source_account is null"
            ") "
            "on conflict (date, merchant, cost, source_account) "
            "where source_account is not null "
            "do nothing returning id"
        )
        params = (
            date,
            merchant,
            cost,
            category_id,
            subcategory_id,
            source_account,
            date,
            merchant,
            cost,
        )
        if self.config.debug:
            print(f"{query=}")
            print(f"{params=}")
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(query, params)
                inserted = cur.fetchone()
                conn.commit()
        return inserted[0] if inserted else None

    @staticmethod
    def _expense_source(
        card_type: str | None = None,
        source: str | None = None,
        source_account: str | None = None,
    ) -> str | None:
        """Resolve a supplied card type or source argument to a stored code."""
        supplied = [
            value for value in (card_type, source, source_account) if value is not None
        ]
        if not supplied:
            return None
        normalized = {source_account_code(value) for value in supplied}
        if len(normalized) > 1:
            raise ValueError("card_type and source disagree")
        return normalized.pop()

    def insert_manual_transfer(
        self,
        date: date,
        merchant: str,
        cost: float,
        subcategory_id: int,
        card_type: str | None = None,
        *,
        source: str | None = None,
        source_account: str | None = None,
    ) -> TransactionOutcome:
        """Save the user's choice for one held row, without learning a rule."""
        stored_source = self._expense_source(card_type, source, source_account)
        if stored_source is None:
            raise ValueError("card_type is required to save an expense source")
        if not needs_manual_context(
            normalize_context_text(merchant), self.database_name
        ):
            raise ValueError(
                "Manual categorization requires a transfer, cheque or cash row"
            )
        if isinstance(subcategory_id, bool) or not isinstance(subcategory_id, int):
            raise ValueError("subcategory_id must be an integer")
        choice = next(
            (
                row
                for row in self.get_categorization_choices()
                if row["subcategory_id"] == subcategory_id
            ),
            None,
        )
        if choice is None:
            raise ValueError(f"Unknown subcategory_id: {subcategory_id}")
        if self.check_if_expense_exists(date, merchant, cost, stored_source):
            return TransactionOutcome(TransactionStatus.DUPLICATE, Resolution.MANUAL)
        return self._insert_choice(
            date, merchant, cost, choice, Resolution.MANUAL, stored_source
        )

    def insert_expense(
        self,
        date: date,
        merchant: str,
        cost: float,
        card_type: str = "",
        cc_category: str | None = None,
        categorizer: LlmCategorizer | None = None,
    ) -> TransactionOutcome:
        source_account = source_account_code(card_type)
        print(f"Transaction on {date} at {merchant} for {cost}")
        if self.check_if_expense_exists(date, merchant, cost, source_account):
            return TransactionOutcome(TransactionStatus.DUPLICATE)
        if self._duplicate_before_matching(date, merchant):
            return TransactionOutcome(
                TransactionStatus.DUPLICATE, Resolution.DETERMINISTIC
            )

        choices = self.get_categorization_choices()
        deterministic = self.resolve_deterministic(
            choices,
            merchant=merchant,
            amount=cost,
            card_type=card_type,
            cc_category=cc_category,
        )
        if deterministic.outcome is DeterministicOutcome.INVALID_MAPPING:
            # V44: a stale or ambiguous mapping is surfaced deterministically,
            # never silently rerouted to the LLM path.
            return TransactionOutcome(
                TransactionStatus.UNRESOLVED,
                Resolution.DETERMINISTIC,
                UnresolvedReason.INVALID_CHOICE,
            )
        if deterministic.outcome is DeterministicOutcome.MATCHED:
            assert deterministic.choice is not None
            return self._insert_choice(
                date,
                merchant,
                cost,
                deterministic.choice,
                Resolution.DETERMINISTIC,
                source_account,
            )

        if needs_manual_context(normalize_context_text(merchant), self.database_name):
            return TransactionOutcome(
                TransactionStatus.UNRESOLVED,
                reason=UnresolvedReason.MANUAL_CONTEXT_REQUIRED,
            )

        try:
            context = build_canonical_context(
                database=self.database_name,
                merchant=merchant,
                amount=cost,
                statement_category=cc_category,
                allowed_choices=choices,
            )
        except ValueError:
            return TransactionOutcome(
                TransactionStatus.UNRESOLVED,
                reason=UnresolvedReason.INVALID_CONTEXT,
            )

        # The frozen packet gates the enriched path. Its state reasons surface
        # even with no provider client configured, and a packet that is missing,
        # stale, tampered or unapproved never falls back to unenriched
        # categorization (V15, V25, V55).
        resolution = self._packet_resolver(context.merchant)
        if resolution.packet is None:
            return TransactionOutcome(
                TransactionStatus.UNRESOLVED,
                reason=resolution.reason,
            )
        packet = resolution.packet

        # Bind the approved packet into the context *after* resolution: the
        # fingerprint shared by the cache, the gold set and the approval record
        # is the packet-bound one (V30), and the categorizer refuses any
        # context whose packet identity does not match the packet it is given.
        context = replace(
            context,
            research_packet_sha256=packet.packet_sha256,
            research_packet_schema_version=packet.schema_version,
            research_packet_query_version=packet.query_version,
        )

        if categorizer is None:
            return TransactionOutcome(
                TransactionStatus.UNRESOLVED,
                reason=UnresolvedReason.PROVIDER_ERROR,
            )

        execution = categorizer.categorize_enriched(context, packet)
        if execution.decision is None:
            return TransactionOutcome(
                TransactionStatus.UNRESOLVED,
                reason=execution.reason or UnresolvedReason.MALFORMED,
            )
        return self._apply_enriched_decision(
            date,
            merchant,
            cost,
            choices,
            context,
            packet,
            execution.decision,
            execution.source or categorizer,
            source_account,
        )

    def get_auto_match_category(self, merchant: str) -> tuple[str, str] | None:
        """
        Get the category and subcategory for the merchant.
        """
        query = (
            "select merchant_category, merchant_subcategory "
            "from merchant_name_auto_match where merchant_name = %s"
        )
        exact = find_exact_auto_match(merchant, self.select(query, (merchant,)))
        if exact is not None:
            return exact
        # ORDER BY id: find_substring_auto_match returns the FIRST rule that
        # matches, and many live merchants match more than one rule, so without
        # a deterministic order the winning row is whatever the planner hands
        # back. This changes no live result; it makes the result reproducible
        # instead of arbitrary, and stable across vacuum and plan changes.
        query = (
            "select substring, merchant_category, merchant_subcategory "
            "from substring_auto_match order by id"
        )
        rows = self.select(query)
        if self.strict_substring_match and (
            sum(
                substring_rule_matches(pattern, merchant.lower())
                for pattern, _, _ in rows
            )
            > 1
        ):
            raise ValueError(
                f"Multiple categories found for {merchant}. Something is wrong."
            )
        return find_substring_auto_match(merchant, rows)

    def insert_into_auto_match(
        self, merchant: str, category: str, subcategory: str
    ) -> None:
        """
        Insert a new merchant into the merchant_name_auto_match table.
        """
        query = (
            "insert into merchant_name_auto_match "
            "(merchant_name, merchant_category, merchant_subcategory) "
            "values (%s, %s, %s)"
        )
        self.insert(query, (merchant, category, subcategory))

    def _check_exists(self, table: str, filters: dict[str, Any]) -> bool:
        """
        Generic method to check if a row exists in the database table.
        """
        conditions = " AND ".join(f"{key} = %s" for key in filters)
        query = f"SELECT id FROM {table} WHERE {conditions}"
        params = tuple(filters.values())
        return len(self.select(query, params)) > 0

    def check_if_expense_exists(
        self,
        date: date,
        merchant: str,
        cost: float,
        card_type: str | None = None,
        *,
        source: str | None = None,
        source_account: str | None = None,
    ) -> bool:
        """Check for a matching expense key.

        With a known source, a row matches when its source is that account or
        historical NULL. Without one, any row with the key matches; callers
        writing new rows always supply a known source.
        """
        stored_source = self._expense_source(card_type, source, source_account)
        conditions = ["date = %s", "merchant = %s", "cost = %s"]
        params: list[Any] = [date, merchant, cost]
        if stored_source is not None:
            conditions.append("(source_account = %s OR source_account IS NULL)")
            params.append(stored_source)
        query = "select id from expenses where " + " and ".join(conditions)
        return len(self.select(query, tuple(params))) > 0

    def get_expense_id(
        self,
        date: date,
        merchant: str,
        cost: float,
        card_type: str | None = None,
        *,
        source: str | None = None,
        source_account: str | None = None,
        expense_id: int | None = None,
    ) -> int:
        """Get the id of an expense in the database.

        An explicit expense_id wins. A known source matches that source or
        historical NULL. Without either, the key must identify exactly one row;
        several rows are ambiguous and raise rather than silently selecting one.
        """
        if expense_id is not None:
            if isinstance(expense_id, bool) or not isinstance(expense_id, int):
                raise ValueError("expense_id must be an integer")
            rows = self.select(
                "select id from expenses where date = %s and merchant = %s "
                "and cost = %s and id = %s",
                (date, merchant, cost, expense_id),
            )
            if not rows:
                raise ValueError(
                    f"No expense {expense_id} for {date} {merchant} {cost}"
                )
            return expense_id
        stored_source = self._expense_source(card_type, source, source_account)
        conditions = ["date = %s", "merchant = %s", "cost = %s"]
        params: list[Any] = [date, merchant, cost]
        if stored_source is not None:
            conditions.append("(source_account = %s OR source_account IS NULL)")
            params.append(stored_source)
        query = "select id from expenses where " + " and ".join(conditions)
        rows = self.select(query, tuple(params))
        if len(rows) != 1:
            if not rows:
                raise ValueError(f"No expense for {date} {merchant} {cost}")
            raise ValueError(
                f"Multiple expenses for {date} {merchant} {cost}; "
                "supply the source account or an explicit expense ID"
            )
        return rows[0][0]

    def delete_expense(self, expense_id: int) -> None:
        """
        Delete an expense from the database.
        """
        query = "delete from expenses where id = %s"
        self.insert(query, (expense_id,))

    def _apply_enriched_decision(
        self,
        date: date,
        merchant: str,
        cost: float,
        choices: list[dict[str, object]],
        context: CanonicalContext,
        packet: ResearchPacket,
        decision: EnrichedDecision,
        categorizer: LlmCategorizer,
        source_account: str,
    ) -> TransactionOutcome:
        """Map one validated enriched decision to exactly one outcome (V25)."""
        if isinstance(decision, EnrichedAbstain):
            return TransactionOutcome(
                TransactionStatus.UNRESOLVED,
                Resolution.LLM,
                UnresolvedReason.ABSTAINED,
            )

        if isinstance(decision, EnrichedSuggestion):
            # V19/V21/V22: review-only. The proposal is persisted before the
            # outcome is reported, so a row is never counted as suggested
            # without a stored grouped proposal; a store failure propagates
            # rather than reporting an unpersisted suggestion.
            suggestion = CategorySuggestion(
                normalized_merchant=context.merchant,
                category_name=decision.category_name,
                subcategory_name=decision.subcategory_name,
                parent_category_id=decision.parent_category_id,
                rationale=decision.rationale,
                evidence_urls=decision.evidence_urls,
                research_packet_sha256=packet.packet_sha256,
                context_fingerprints=(context.fingerprint,),
            )
            stored = self._suggestion_recorder(suggestion)
            return TransactionOutcome(
                TransactionStatus.SUGGESTED,
                Resolution.LLM,
                suggestion_id=stored.suggestion_id,
            )

        assert isinstance(decision, EnrichedSelect)
        authorized_choice = next(
            (item for item in choices if item["subcategory_id"] == decision.choice_id),
            None,
        )
        if authorized_choice is None:
            return TransactionOutcome(
                TransactionStatus.UNRESOLVED,
                Resolution.LLM,
                UnresolvedReason.INVALID_CHOICE,
            )
        # V33: write mode authorizes only an exact approved select for this
        # context, packet hash and choice. Every other selection stays shadow.
        if categorizer.can_write_enriched(context, packet, decision.choice_id):
            return self._insert_choice(
                date,
                merchant,
                cost,
                authorized_choice,
                Resolution.LLM,
                source_account,
            )
        return TransactionOutcome(
            TransactionStatus.SHADOW,
            Resolution.LLM,
            suggested_choice_id=decision.choice_id,
        )
