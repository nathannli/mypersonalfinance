CREATE TABLE IF NOT EXISTS categories (
    id serial NOT NULL,
    name text NOT NULL,
    CONSTRAINT categories_pkey PRIMARY KEY (id)
);

-- Top level of the two-level taxonomy, the same shape as finance.categories.
-- The 28 subcategory names live in subcategories.sql under these groups.
INSERT INTO categories (id, name) VALUES (1, 'Home') ON CONFLICT DO NOTHING;
INSERT INTO categories (id, name) VALUES (2, 'Food') ON CONFLICT DO NOTHING;
INSERT INTO categories (id, name) VALUES (3, 'Personal Care') ON CONFLICT DO NOTHING;
INSERT INTO categories (id, name) VALUES (4, 'Transportation') ON CONFLICT DO NOTHING;
INSERT INTO categories (id, name) VALUES (5, 'Entertainment') ON CONFLICT DO NOTHING;
INSERT INTO categories (id, name) VALUES (6, 'Education') ON CONFLICT DO NOTHING;
INSERT INTO categories (id, name) VALUES (7, 'Financial') ON CONFLICT DO NOTHING;
INSERT INTO categories (id, name) VALUES (8, 'Giving') ON CONFLICT DO NOTHING;
INSERT INTO categories (id, name) VALUES (9, 'Transfers') ON CONFLICT DO NOTHING;
INSERT INTO categories (id, name) VALUES (10, 'Misc') ON CONFLICT DO NOTHING;

SELECT setval(pg_get_serial_sequence('categories', 'id'), (SELECT max(id) FROM categories));
