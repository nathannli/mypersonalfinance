"""
Transaction Processor - Process credit card transaction files.

This module provides a service class that orchestrates the processing
of credit card transaction files, including loading data and inserting
into the database.
"""

import os
from collections.abc import Sequence

import polars as pl

from db.finance_base import TwoLevelFinanceDB
from services.llm_categorizer import LlmCategorizer
from services.transaction_categorization import TransactionStatus
from services.transaction_loader import TransactionLoader
from sources.registry import source_account_code
from utils.processing_results import ProcessingResults


class TransactionProcessor:
    """
    Service for processing credit card transaction files.

    Orchestrates the workflow of loading transaction data from files
    and inserting them into the database.
    """

    def __init__(
        self,
        database: TwoLevelFinanceDB,
        loader: TransactionLoader,
        categorizer: LlmCategorizer,
    ):
        """
        Initialize transaction processor.

        Args:
            database: Database instance for storing transactions
            loader: Transaction loader service for loading card data
        """
        self.database = database
        self.loader = loader
        self.categorizer = categorizer
        # Rows this run inserted, mapped to the file that inserted them, so a
        # later file repeating one can name its origin instead of looking like
        # an ordinary pre-existing duplicate.
        self._inserted_rows: dict[tuple, str] = {}
        self._cross_file_duplicates: list[dict] = []

    def _record_row(self, key: tuple, file_name: str | None) -> None:
        """Remember which file inserted a row, when the file is known."""

        if file_name is not None:
            self._inserted_rows[key] = file_name

    def _note_duplicate(self, key: tuple, file_name: str | None) -> None:
        """Record a duplicate that repeats a row this same run inserted."""

        origin = self._inserted_rows.get(key)
        if origin is None or origin == file_name:
            # Either already in the database before this run, or a genuine
            # repeat inside one file. Neither is a cross-file collision.
            return
        date, merchant, cost, source_account = key
        self._cross_file_duplicates.append(
            {
                "date": date,
                "merchant": merchant,
                "cost": cost,
                "source_account": source_account,
                "file": file_name,
                "first_seen_in": origin,
            }
        )

    def _insert_transactions(
        self, df: pl.DataFrame, card_type: str, file_name: str | None = None
    ) -> tuple[dict[TransactionStatus, int], list[dict], list[str]]:
        """
        Insert transactions from DataFrame into database.

        Args:
            df: DataFrame containing transactions
            card_type: Type of credit card
            file_name: File the rows came from, used only to attribute
                cross-file duplicates

        Returns:
            Tuple of (typed outcome totals, unresolved row details, suggestion
            ids). Every processed row contributes exactly one typed outcome.
        """
        source_account = source_account_code(card_type)
        totals = {status: 0 for status in TransactionStatus}
        unresolved_rows: list[dict] = []
        suggestion_ids: list[str] = []

        for row in df.iter_rows(named=True):
            date = row["date"]
            merchant = row["merchant"]
            cost = row["cost"]
            cc_category = row["cc_category"]
            key = (date, merchant, cost, source_account)

            # Check if transaction already exists in expenses table
            if self.database.check_if_expense_exists(
                date, merchant, cost, source_account
            ):
                totals[TransactionStatus.DUPLICATE] += 1
                self._note_duplicate(key, file_name)
                continue

            print("\n\n")
            print("New transaction found")
            outcome = self.database.insert_expense(
                date,
                merchant,
                cost,
                card_type,
                cc_category,
                categorizer=self.categorizer,
            )
            totals[outcome.status] += 1
            if outcome.status is TransactionStatus.INSERTED:
                self._record_row(key, file_name)
            elif outcome.status is TransactionStatus.DUPLICATE:
                self._note_duplicate(key, file_name)
            if outcome.status == TransactionStatus.SUGGESTED and outcome.suggestion_id:
                suggestion_ids.append(outcome.suggestion_id)
            if outcome.status == TransactionStatus.UNRESOLVED:
                unresolved_rows.append(
                    {
                        "date": date,
                        "merchant": merchant,
                        "reason": outcome.reason.value if outcome.reason else "unknown",
                    }
                )

        return totals, unresolved_rows, suggestion_ids

    def _process_single_file(
        self, card_type: str, file_path: str | None, file_name: str
    ) -> tuple[dict[TransactionStatus, int], int, list[dict], list[str]]:
        """
        Process a single transaction file.

        Args:
            card_type: Type of credit card
            file_path: Path to file (or None for online sources)
            file_name: Display name for the file

        Returns:
            Tuple of (typed outcome totals, total_rows, unresolved rows,
            suggestion ids)

        Raises:
            Exception: If file processing fails
        """
        source_account_code(card_type)
        # Load data
        if file_path is None:
            print(f"Loading {card_type} data from online source")
        else:
            print(f"Loading {card_type} data from {file_path}")

        df = self.loader.load(card_type, file_path)
        print("Data loaded")

        # Insert transactions if DataFrame has data
        if df.height > 0:
            totals, unresolved_rows, suggestion_ids = self._insert_transactions(
                df, card_type, file_name
            )
            return (totals, df.height, unresolved_rows, suggestion_ids)
        else:
            print("No data to process in the file")
            return ({status: 0 for status in TransactionStatus}, 0, [], [])

    def process_files(
        self, card_type: str, files: Sequence[str | None]
    ) -> ProcessingResults:
        """
        Process multiple transaction files.

        Args:
            card_type: Type of credit card
            files: List of file paths to process (or [None] for online sources)

        Returns:
            ProcessingResults object with processing summary
        """
        source_account_code(card_type)
        results = ProcessingResults()
        # A processor can be reused, so per-run memory starts empty.
        self._inserted_rows = {}
        self._cross_file_duplicates = []

        # Process each file
        for idx, file_path in enumerate(files, 1):
            # Determine file name for display
            if file_path is None:
                file_name = f"{card_type} (online)"
            else:
                file_name = os.path.basename(file_path)

            # Print progress header
            if len(files) > 1:
                print(f"\n{'=' * 80}")
                print(f"Processing file {idx}/{len(files)}: {file_name}")
                print(f"{'=' * 80}\n")
            else:
                print(f"Processing: {file_name}\n")

            # Process the file
            try:
                totals, total, unresolved_rows, suggestion_ids = (
                    self._process_single_file(card_type, file_path, file_name)
                )
                results.add_success(
                    file_name, totals, total, unresolved_rows, suggestion_ids
                )

            except KeyboardInterrupt:
                print("Keyboard interrupt")
                raise

            except Exception as e:
                print(f"ERROR processing file {file_name}: {e}")
                results.add_failure(file_name, str(e))
                # Continue processing remaining files
                continue

        results.set_cross_file_duplicates(self._cross_file_duplicates)
        return results
