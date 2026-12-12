-- NULL preserves the full-relation contract of all existing registrations.
ALTER TABLE branchlab_g0.relations ADD COLUMN point_key integer;
