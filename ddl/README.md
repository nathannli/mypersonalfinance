# ddl

Schema and seed for the two live databases, `finance` and `parents_finance`.

Everything here is safe to apply more than once. Every `CREATE TABLE` and
`ADD COLUMN` is `IF NOT EXISTS`, every seeded `INSERT` carries its explicit id
and `ON CONFLICT DO NOTHING`, and every file that seeds rows ends with a
`setval` guard. Applying the whole tree twice inserts 0 rows and raises 0
errors. `expenses.sql` wraps its migration in `BEGIN`/`COMMIT`, so each
database's change applies completely or leaves the previous schema intact.

## Schema vs seed

| | |
| --- | --- |
| `ddl/common/` | database creation only |
| `ddl/finance/`, `ddl/parents_finance/` | tracked schema plus taxonomy rows (same seven tables in both, plus the contribution relations in `finance`) |
| `ddl/seed/` | **gitignored** merchant rows, generated from live |

The split is not cosmetic. This repository is public, and a merchant row is a
behavioural profile: the exact-match and substring rows in `finance` alone name
insurers, dentists, a gym, a student-loan servicer, TCM and rehab providers, and
specific neighbourhood grocers. So the tracked files carry `CREATE TABLE`,
constraints, and the taxonomy, and nothing else. The taxonomy — categories,
subcategories, `expense_type` — is generic, names no merchant, and stays
committed.

`ddl/seed/` is gitignored for the same reason `tests/test_private_*.py` already
was. It is not a data-loss risk because it is regenerable: see below.

## Apply order

Order matters in two places, because of foreign keys.

```
ddl/common/databases.sql

ddl/finance/            categories → expense_type → subcategories → expenses
                        → expense_splits → merchant_name_auto_match → substring_auto_match
                        → registered_contributions → contribution_room
                        → contribution_status
ddl/seed/finance.*.sql

ddl/parents_finance/    expense_type → categories → subcategories → expenses
                        → expense_splits → merchant_name_auto_match → substring_auto_match
ddl/seed/parents_finance.*.sql
```

- `expense_type` before `subcategories`, which carries a foreign key to it.
- `categories` before `subcategories` and `expenses`, same reason.
- schema before seed. The seed files insert into tables the schema files
  create.

## Rebuilding a database from scratch

The commands below use the standard `psql` client, which is **not** bundled
with this repository and is not on every developer's `PATH`. There is no Python
driver for them on purpose: `psql` is the one tool a rebuild is expected to use
regardless of which virtualenv is active.

```sh
createdb finance          # or: psql -f ddl/common/databases.sql
uv run python scripts/export_ddl_seed.py --database finance   # writes ddl/seed/
psql -d finance -f ddl/finance/categories.sql
psql -d finance -f ddl/finance/expense_type.sql
psql -d finance -f ddl/finance/subcategories.sql
psql -d finance -f ddl/finance/expenses.sql
psql -d finance -f ddl/finance/expense_splits.sql
psql -d finance -f ddl/finance/merchant_name_auto_match.sql
psql -d finance -f ddl/finance/substring_auto_match.sql
psql -d finance -f ddl/finance/registered_contributions.sql
psql -d finance -f ddl/finance/contribution_room.sql
psql -d finance -f ddl/finance/contribution_status.sql
psql -d finance -f ddl/seed/finance.merchant_name_auto_match.sql
psql -d finance -f ddl/seed/finance.substring_auto_match.sql
```

Swap `finance` for `parents_finance` and the file list for that directory. The
result is schema and taxonomy identical to live, with 0 `expenses` rows. Expense
data is personal and is never in this directory; restore it separately.

## Regenerating the seed

`ddl/seed/` is written from a live database, never by hand:

```sh
uv run --frozen python scripts/export_ddl_seed.py --database finance
uv run --frozen python scripts/export_ddl_seed.py --database parents_finance
```

`--check` is the read-only mode. It renders in memory, writes nothing, and
exits 1 if any file on disk differs from live:

```sh
uv run --frozen python scripts/export_ddl_seed.py --database parents_finance --check
```

The script only reads. It never writes to a database.

## Why seeded ids are explicit

Every runtime insert in this repo (`db/my_finance.py`, `db/parents_finance.py`)
omits the id and relies on `nextval`. A seed that assigns its own ids would
therefore leave the sequence at 1, and the first insert after a rebuild would
collide with a seeded primary key. Every seeded file ends with:

```sql
SELECT setval(pg_get_serial_sequence('<table>', 'id'), (SELECT max(id) FROM <table>));
```

`parents_finance.subcategories` also has live id gaps at 6, 15, 16 and 20.
They are kept. 4650 live expenses reference 30 distinct `subcategory_id`
values, and a densified 1..31 re-seed would shift every id above a gap —
`Repairs & Renovations` (7) would become 6, and every one of those expenses
would report the wrong subcategory with no constraint violated.

## The two databases share one shape

Both databases have the same seven tables and columns: `expense_type` →
`categories` → `subcategories`, `expenses` carrying both `category_id` and
`subcategory_id`, `expense_splits` holding the parts of a split expense, and the
two rule tables carrying `merchant_category` and
`merchant_subcategory`. `db/finance_base.py` serves both; a database subclass
supplies only its taxonomy rows, merchant rules and policies.

`expenses.adjusted_cost` is the amount set by hand in `myfinanceweb`. Empty means
not edited. Never overwrite `cost`: the loader uses it to recognize loaded
transactions. Reports use `COALESCE(adjusted_cost, cost)`.

`expenses.is_capital` is a boolean set by hand in `myfinanceweb` (default
`false`, non-capital) to separate one-off capital purchases from recurring
operating expenses. For split transactions, it applies to the whole transaction.

`expenses.source_account` is the stable account code that paid for an expense:
`amex`, `ws_debit`, `ws_credit`, `simplii_debit`, or another registered import
type. It is a nullable `text` column with **no default**. `NULL` means unknown;
an empty or whitespace-only string is rejected by the
`expenses_source_account_nonblank` check constraint, which is validated against
existing rows. Never store a display label, filename, card number or empty
string there. Existing expenses keep `NULL` permanently: there is no backfill,
including on a statement replay.

The old global `UNIQUE (date, merchant, cost)` constraint
(`expenses_date_merchant_cost_key`) is gone. Two different accounts can buy the
same thing on the same day for the same cost, so that rule would reject a
legitimate second expense. Uniqueness is now enforced by two partial unique
indexes:

- `expenses_date_merchant_cost_source_account_key` on
  `(date, merchant, cost, source_account)` where `source_account IS NOT NULL`,
  so one known account cannot load the same purchase twice.
- `expenses_date_merchant_cost_null_source_key` on
  `(date, merchant, cost)` where `source_account IS NULL`, so historical rows
  keep the old deduplication rule among themselves.

`expenses.sql` creates both partial indexes before dropping
`expenses_date_merchant_cost_key`, so rerunning it never restores the old
constraint. The indexes alone cannot stop a known source from matching a
historical `NULL` row; the import writers enforce that rule in their insert
path.

`expense_splits` holds the parts of an expense that `myfinanceweb` splits across
categories. The parts add up to `COALESCE(adjusted_cost, cost)`; the app checks
that, the database does not. An expense without rows there is not split. A report
by category must use the parts instead of the expense's own category.

`finance` alone also has `registered_contributions`, `contribution_room` and the
view `contribution_status`, for TFSA, RRSP and FHSA room tracking. Their rows are
personal, so the tracked files create them empty.

For existing databases with TFSA/RRSP-only constraints, run the migration once.

```sh
psql -v ON_ERROR_STOP=1 -d finance -f scripts/one-time/enable_fhsa.sql
```

`parents_finance` holds 31 subcategory names under 10 top-level categories:
20 inherited ids with clearer names, eleven new names at ids 25-35, and two
removed ids (15 and 20). The grouping is in
`ddl/parents_finance/subcategories.sql`.

The fixed/variable ids match, so a subcategory row copies across the two
databases without mis-bucketing an expense:

| | id 1 | id 2 |
| --- | --- | --- |
| `finance.expense_type` | `variable` | `fixed` |
| `parents_finance.expense_type` | `variable` | `fixed` |

`parents_finance` carried the opposite order (1 `Fixed`, 2 `Variable`) until
`scripts/one-time/migrate_parents_main_category_swap.py` flipped it, and
`scripts/one-time/migrate_parents_two_level_taxonomy.py` later renamed the table
to `expense_type` and split the old `categories` into `categories` and
`subcategories`.

## Verifying

`scripts/verify_spec_claims.py` checks every claim this directory makes against
the live databases — column and constraint parity, sequence positions, row ids,
and which rows are absent from the tracked files:

```sh
uv run --frozen python -m scripts.verify_spec_claims
```

It needs a live connection and `gh`, so it is not part of the unit suite and
never runs in CI. Run it before and after editing anything in `ddl/`.

`scripts/rebuild_ddl_scratch.py` proves the rebuild recipe above still works.
It builds both databases into scratch databases with distinct names, applies
the tracked tree plus the generated seed, and asserts parity with live:
column-for-column across all 14 shared-shape tables and the three `finance`-only
relations, id sequences including the 6 and 16
gaps, `expenses` empty, `parents_finance.expenses.comments` present, every
seeded sequence past its max id, the whole tree re-applied with 0 rows inserted
and 0 errors, and every live `parents_finance` expense replayed into the scratch
copy resolving to the same category/subcategory pair. It then drops both scratch
databases and never writes to live:

```sh
uv run --frozen python scripts/rebuild_ddl_scratch.py
```

It needs a live connection and an exported `ddl/seed/`, so like
`scripts/verify_spec_claims.py` it is not part of the unit suite and never runs
in CI. Run it after changing anything in the tree itself: a schema or seed edit
can pass every claim check and still break the rebuild.
