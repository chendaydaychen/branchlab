CREATE OR REPLACE FUNCTION branchlab_g0.fresh_frozen_revision() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, branchlab_g0 AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        -- Synchronize publication of the first marker with old RR writers.
        -- A writer that saw the earlier root version must serialize or retry.
        UPDATE branchlab_g0.graphs SET sealed = sealed WHERE id = NEW.graph;
    END IF;
    NEW.revision := pg_catalog.gen_random_uuid();
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION branchlab_g0.revise_frozen_graphs() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, branchlab_g0 AS $$
DECLARE
    affected text[];
BEGIN
    IF TG_OP = 'TRUNCATE' THEN
        DELETE FROM branchlab_g0.frozen_graph_revisions;
        RETURN NULL;
    END IF;

    -- Transition rows provide the exact keys. These statements have fixed
    -- text and avoid generating and planning an UPDATE for every edge.
    IF TG_TABLE_NAME = 'graphs' THEN
        IF TG_OP = 'INSERT' THEN
            SELECT array_agg(DISTINCT id) INTO affected FROM new_rows;
        ELSIF TG_OP = 'DELETE' THEN
            SELECT array_agg(DISTINCT id) INTO affected FROM old_rows;
        ELSE
            SELECT ARRAY(SELECT id FROM old_rows UNION SELECT id FROM new_rows) INTO affected;
        END IF;
    ELSE
        IF TG_OP = 'INSERT' THEN
            SELECT array_agg(DISTINCT graph) INTO affected FROM new_rows;
        ELSIF TG_OP = 'DELETE' THEN
            SELECT array_agg(DISTINCT graph) INTO affected FROM old_rows;
        ELSE
            SELECT ARRAY(SELECT graph FROM old_rows UNION SELECT graph FROM new_rows) INTO affected;
        END IF;
    END IF;
    IF coalesce(cardinality(affected), 0) = 0 THEN
        RETURN NULL;
    END IF;

    -- Keep this lock statement separate from the marker update. Under RC
    -- the UPDATE must get its snapshot after a concurrent first publication.
    IF TG_TABLE_NAME <> 'graphs' THEN
        PERFORM id FROM branchlab_g0.graphs
        WHERE id = ANY(affected) ORDER BY id COLLATE "C" FOR SHARE;
    END IF;
    WITH locked AS MATERIALIZED (
        SELECT graph FROM branchlab_g0.frozen_graph_revisions
        WHERE graph = ANY(affected) ORDER BY graph COLLATE "C" FOR NO KEY UPDATE
    )
    UPDATE branchlab_g0.frozen_graph_revisions r
    SET revision = r.revision FROM locked WHERE r.graph = locked.graph;
    RETURN NULL;
END;
$$;

-- Existing identities remain valid after re-audit. The marker lock also
-- serializes this upgrade with in-flight final certification.
UPDATE branchlab_g0.frozen_graph_revisions SET revision = revision;
