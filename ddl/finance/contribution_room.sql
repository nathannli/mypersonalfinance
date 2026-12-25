CREATE TABLE IF NOT EXISTS contribution_room (
    plan text NOT NULL CHECK (plan IN ('TFSA', 'RRSP')),
    tax_year smallint NOT NULL,
    room numeric(10,2) NOT NULL,
    PRIMARY KEY (plan, tax_year)
);
