ALTER TABLE branchlab_g0.commit_receipts DROP CONSTRAINT commit_receipts_mode_check;
ALTER TABLE branchlab_g0.commit_receipts ADD CONSTRAINT commit_receipts_mode_check
    CHECK (mode IN ('strict_version','exact_refresh','semantic_commit'));
