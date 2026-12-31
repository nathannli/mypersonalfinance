BEGIN;

ALTER TABLE registered_contributions
    DROP CONSTRAINT registered_contributions_plan_check,
    ADD CONSTRAINT registered_contributions_plan_check CHECK (plan IN ('TFSA', 'RRSP', 'FHSA'));

ALTER TABLE contribution_room
    DROP CONSTRAINT contribution_room_plan_check,
    ADD CONSTRAINT contribution_room_plan_check CHECK (plan IN ('TFSA', 'RRSP', 'FHSA'));

COMMIT;
