CREATE TABLE branchlab_g0.frozen_graph_revisions (
    graph text PRIMARY KEY REFERENCES branchlab_g0.graphs(id) ON DELETE CASCADE,
    revision uuid NOT NULL DEFAULT pg_catalog.gen_random_uuid(),
    format_version int NOT NULL DEFAULT 1 CHECK (format_version = 1)
);
REVOKE ALL ON branchlab_g0.frozen_graph_revisions FROM PUBLIC;

-- Every write generates a fresh token, including administrative SQL.
CREATE FUNCTION branchlab_g0.fresh_frozen_revision() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, branchlab_g0 AS $$
BEGIN
    NEW.revision := pg_catalog.gen_random_uuid();
    RETURN NEW;
END;
$$;
CREATE TRIGGER fresh_revision BEFORE INSERT OR UPDATE ON branchlab_g0.frozen_graph_revisions
FOR EACH ROW EXECUTE FUNCTION branchlab_g0.fresh_frozen_revision();

INSERT INTO branchlab_g0.frozen_graph_revisions(graph)
SELECT graph FROM branchlab_g0.semantic_graphs;

CREATE FUNCTION branchlab_g0.revise_frozen_graphs() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, branchlab_g0 AS $$
DECLARE
    column_name text := TG_ARGV[0];
    affected_query text;
BEGIN
    IF TG_OP = 'TRUNCATE' THEN
        DELETE FROM branchlab_g0.frozen_graph_revisions;
        RETURN NULL;
    END IF;
    IF TG_OP = 'INSERT' THEN
        affected_query := pg_catalog.format('SELECT DISTINCT %I AS graph FROM new_rows', column_name);
    ELSIF TG_OP = 'DELETE' THEN
        affected_query := pg_catalog.format('SELECT DISTINCT %I AS graph FROM old_rows', column_name);
    ELSE
        affected_query := pg_catalog.format('SELECT %1$I AS graph FROM old_rows UNION SELECT %1$I FROM new_rows', column_name);
    END IF;
    EXECUTE 'WITH locked AS MATERIALIZED (SELECT r.graph FROM branchlab_g0.frozen_graph_revisions r JOIN ('
         || affected_query || ') a ON a.graph=r.graph ORDER BY r.graph COLLATE "C" FOR NO KEY UPDATE OF r) '
         || 'UPDATE branchlab_g0.frozen_graph_revisions r SET revision=r.revision FROM locked WHERE r.graph=locked.graph';
    RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION branchlab_g0.fresh_frozen_revision() FROM PUBLIC;
REVOKE ALL ON FUNCTION branchlab_g0.revise_frozen_graphs() FROM PUBLIC;

DO $$
DECLARE
    catalog_name text;
    key_name text;
BEGIN
    FOREACH catalog_name IN ARRAY ARRAY[
        'graphs','relations','nodes','edges','shared_sets','set_positions',
        'edge_effective_sets','core_graphs','semantic_plans','semantic_nodes',
        'semantic_graphs','semantic_route_coverage'
    ] LOOP
        key_name := CASE WHEN catalog_name='graphs' THEN 'id' ELSE 'graph' END;
        EXECUTE format('CREATE TRIGGER frozen_insert AFTER INSERT ON branchlab_g0.%I REFERENCING NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION branchlab_g0.revise_frozen_graphs(%L)', catalog_name, key_name);
        EXECUTE format('CREATE TRIGGER frozen_update AFTER UPDATE ON branchlab_g0.%I REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION branchlab_g0.revise_frozen_graphs(%L)', catalog_name, key_name);
        EXECUTE format('CREATE TRIGGER frozen_delete AFTER DELETE ON branchlab_g0.%I REFERENCING OLD TABLE AS old_rows FOR EACH STATEMENT EXECUTE FUNCTION branchlab_g0.revise_frozen_graphs(%L)', catalog_name, key_name);
        EXECUTE format('CREATE TRIGGER frozen_truncate AFTER TRUNCATE ON branchlab_g0.%I FOR EACH STATEMENT EXECUTE FUNCTION branchlab_g0.revise_frozen_graphs()', catalog_name);
    END LOOP;
END;
$$;
