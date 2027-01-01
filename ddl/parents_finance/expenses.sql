-- Expenses schema for parents_finance. Safe to apply repeatedly, including to
-- an existing table. The whole file is one transaction so a failure leaves the
-- old schema and data intact.
BEGIN;

CREATE TABLE IF NOT EXISTS expenses (
    id serial NOT NULL,
    date date NOT NULL,
    merchant text NOT NULL,
    category_id integer NOT NULL,
    subcategory_id integer NOT NULL,
    cost numeric(10,2) NOT NULL,
    source_account text,
    CONSTRAINT expenses_pkey PRIMARY KEY (id),
    CONSTRAINT expenses_category_id_fkey FOREIGN KEY (category_id) REFERENCES categories (id),
    CONSTRAINT expenses_subcategory_id_fkey FOREIGN KEY (subcategory_id) REFERENCES subcategories (id)
);

ALTER TABLE expenses ADD COLUMN IF NOT EXISTS comments TEXT;
ALTER TABLE expenses ADD COLUMN IF NOT EXISTS adjusted_cost numeric(10,2);
ALTER TABLE expenses ADD COLUMN IF NOT EXISTS is_capital boolean NOT NULL DEFAULT false;

-- Nullable account code; NULL means unknown. No default, and never an empty or
-- whitespace-only string. Existing rows stay NULL (no backfill).
ALTER TABLE expenses ADD COLUMN IF NOT EXISTS source_account text;
ALTER TABLE expenses ALTER COLUMN source_account DROP NOT NULL;
ALTER TABLE expenses ALTER COLUMN source_account DROP DEFAULT;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conrelid = 'expenses'::regclass
          AND conname = 'expenses_source_account_nonblank'
    ) THEN
        ALTER TABLE expenses
            ADD CONSTRAINT expenses_source_account_nonblank
            CHECK (source_account IS NULL OR source_account ~ '[^[:space:]]');
    ELSIF EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conrelid = 'expenses'::regclass
          AND conname = 'expenses_source_account_nonblank'
          AND NOT convalidated
    ) THEN
        ALTER TABLE expenses VALIDATE CONSTRAINT expenses_source_account_nonblank;
    END IF;
END
$$;

-- One known account cannot load the same purchase twice.
CREATE UNIQUE INDEX IF NOT EXISTS expenses_date_merchant_cost_source_account_key
    ON expenses (date, merchant, cost, source_account)
    WHERE source_account IS NOT NULL;

-- Historical rows keep the old global deduplication rule among themselves.
CREATE UNIQUE INDEX IF NOT EXISTS expenses_date_merchant_cost_null_source_key
    ON expenses (date, merchant, cost)
    WHERE source_account IS NULL;

-- Only after both replacement indexes exist: remove the old global unique
-- constraint (and its index). Rerunning this file never restores it.
ALTER TABLE expenses DROP CONSTRAINT IF EXISTS expenses_date_merchant_cost_key;
DROP INDEX IF EXISTS expenses_date_merchant_cost_key;

COMMIT;
