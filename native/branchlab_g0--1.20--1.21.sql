-- A strictly certified generation zero can be published without G1/G2.
ALTER TABLE branchlab_g0.transaction_generations
    DROP CONSTRAINT transaction_generations_stage_check,
    DROP CONSTRAINT transaction_generations_check2,
    ADD CONSTRAINT transaction_generations_stage_check CHECK
        (stage IN ('REPLAYING','G0_READY','G1_READY','G2_READY','G0_COMMITTED')),
    ADD CONSTRAINT generation_stage_state CHECK
        ((stage='G0_COMMITTED' AND generation=0 AND state='ACTIVE') OR
         (stage<>'G0_COMMITTED' AND ((state='BUILDING')=(stage<>'G2_READY'))));
