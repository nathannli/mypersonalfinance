CREATE TABLE IF NOT EXISTS expense_type (
    id serial NOT NULL,
    type character varying NOT NULL,
    CONSTRAINT expense_type_pkey PRIMARY KEY (id),
    CONSTRAINT expense_type_type_key UNIQUE (type)
);

-- Same ids and spellings as finance.expense_type, so a subcategory row copies
-- across the two databases without mis-bucketing any expense.
INSERT INTO expense_type (id, type) VALUES (1, 'variable') ON CONFLICT DO NOTHING;
INSERT INTO expense_type (id, type) VALUES (2, 'fixed') ON CONFLICT DO NOTHING;

-- The INSERTs above pin explicit ids, so the sequence is still at 1 and the
-- first runtime insert after a rebuild would collide with a seeded id.
SELECT setval(pg_get_serial_sequence('expense_type', 'id'), (SELECT max(id) FROM expense_type));
