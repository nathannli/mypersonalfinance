CREATE TABLE IF NOT EXISTS subcategories (
    id serial NOT NULL,
    name text NOT NULL,
    category_id integer NOT NULL,
    expense_type_id integer NOT NULL DEFAULT 1,
    CONSTRAINT subcategories_pkey PRIMARY KEY (id),
    CONSTRAINT subcategories_category_id_fkey FOREIGN KEY (category_id) REFERENCES categories (id),
    CONSTRAINT subcategories_expense_type_id_fkey FOREIGN KEY (expense_type_id) REFERENCES expense_type (id)
);

-- Twenty ids kept their number and took a clearer name. Eleven names are new
-- (25-35). Ids 15 (ApartmentRental) and 20 (Kitchen) were removed after their
-- rows moved, so the gaps at 6, 15, 16 and 20 stay: the ids are authoritative,
-- every live expense points at one of these rows, and a densified re-seed
-- would shift every id above a gap.
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (1, 'Clothing & Shoes', 3, 1) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (2, 'Donations', 8, 1) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (3, 'Events & Hobbies', 5, 1) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (4, 'Groceries', 2, 1) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (5, 'Money Transfers', 9, 1) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (7, 'Repairs & Renovations', 1, 1) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (8, 'Home Supplies & Tools', 1, 1) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (9, 'Insurance', 7, 2) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (10, 'Loan Payments', 7, 2) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (11, 'Doctors & Clinics', 3, 2) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (12, 'Home Purchase', 1, 1) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (13, 'Fuel & Tolls', 4, 2) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (14, 'Tuition & Fees', 6, 1) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (17, 'Uncategorized', 10, 1) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (18, 'Taxes & Legal', 7, 2) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (19, 'Bank Fees & Interest', 7, 2) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (21, 'Personal Items', 3, 1) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (22, 'Utilities', 1, 2) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (23, 'Cash & ATM', 10, 1) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (24, 'Rent & Mortgage', 1, 2) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (25, 'Restaurants & Cafes', 2, 1) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (26, 'Property Tax & Condo Fees', 1, 2) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (27, 'Natural & Integrative Care', 3, 2) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (28, 'Pharmacy & Health Products', 3, 2) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (29, 'Therapy & Fitness', 3, 2) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (30, 'Dental & Vision', 3, 2) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (31, 'Car Repairs & Fines', 4, 2) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (32, 'Transit & Parking', 4, 2) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (33, 'Auto Insurance', 4, 2) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (34, 'House Insurance', 1, 2) ON CONFLICT DO NOTHING;
INSERT INTO subcategories (id, name, category_id, expense_type_id) VALUES (35, 'Life Insurance', 3, 2) ON CONFLICT DO NOTHING;

SELECT setval(pg_get_serial_sequence('subcategories', 'id'), (SELECT max(id) FROM subcategories));
