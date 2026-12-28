CREATE TABLE IF NOT EXISTS expense_splits (
    expense_id integer NOT NULL,
    position smallint NOT NULL,
    subcategory_id integer NOT NULL,
    amount numeric(10,2) NOT NULL,
    CONSTRAINT expense_splits_pkey PRIMARY KEY (expense_id, position),
    CONSTRAINT expense_splits_amount_check CHECK (amount <> 0),
    CONSTRAINT expense_splits_expense_id_fkey FOREIGN KEY (expense_id) REFERENCES expenses (id) ON DELETE CASCADE,
    CONSTRAINT expense_splits_subcategory_id_fkey FOREIGN KEY (subcategory_id) REFERENCES subcategories (id)
);
