CREATE TABLE IF NOT EXISTS expenses (
    id serial NOT NULL,
    date date NOT NULL,
    merchant text NOT NULL,
    category_id integer NOT NULL,
    subcategory_id integer NOT NULL,
    cost numeric(10,2) NOT NULL,
    CONSTRAINT expenses_pkey PRIMARY KEY (id),
    CONSTRAINT expenses_date_merchant_cost_key UNIQUE (date, merchant, cost),
    CONSTRAINT expenses_category_id_fkey FOREIGN KEY (category_id) REFERENCES categories (id),
    CONSTRAINT expenses_subcategory_id_fkey FOREIGN KEY (subcategory_id) REFERENCES subcategories (id)
);

ALTER TABLE expenses ADD COLUMN IF NOT EXISTS comments TEXT;
ALTER TABLE expenses ADD COLUMN IF NOT EXISTS adjusted_cost numeric(10,2);
ALTER TABLE expenses ADD COLUMN IF NOT EXISTS is_capital boolean NOT NULL DEFAULT false;
