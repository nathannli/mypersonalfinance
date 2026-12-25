CREATE OR REPLACE VIEW contribution_status AS
SELECT plan, tax_year, r.room,
       COALESCE(c.contributed, 0) AS contributed,
       r.room - COALESCE(c.contributed, 0) AS remaining
FROM contribution_room r
FULL JOIN (
    SELECT plan, tax_year, sum(amount) AS contributed
    FROM registered_contributions GROUP BY plan, tax_year
) c USING (plan, tax_year);
