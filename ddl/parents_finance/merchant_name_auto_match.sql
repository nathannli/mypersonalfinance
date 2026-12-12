CREATE TABLE IF NOT EXISTS merchant_name_auto_match (
    id serial NOT NULL,
    merchant_name text NOT NULL,
    merchant_category text NOT NULL,
    merchant_subcategory text NOT NULL,
    CONSTRAINT merchant_name_auto_match_pkey PRIMARY KEY (id),
    CONSTRAINT merchant_name_auto_match_merchant_name_merchant_category_key UNIQUE (merchant_name)
);

-- No seed here. These are real bank descriptors and this repository is
-- public. The rows live in the gitignored
-- ddl/seed/parents_finance.merchant_name_auto_match.sql, regenerated from live
-- by scripts/export_ddl_seed.py --database parents_finance.
