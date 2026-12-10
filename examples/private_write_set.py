"""Real staged A/X order, C1/SVN/G2 and three independent committed scenarios."""
import json
import os

import psycopg

from branchlab.pruning import generate_and_apply_pruning
from branchlab.semantic import generate_and_install_semantic_nodes
from examples.physical_dependency_graph import run as run_g0
from examples.pruning_rules import TASK, example_model as pruning_model
from examples.semantic_nodes import example_model as semantic_model


def run(db):
    if not db.autocommit:
        raise ValueError("example owns transaction boundaries; use autocommit")
    cases = []
    for scenario in ("baseline", "price_over_budget", "external_key_collision"):
        released_check = {}
        def inspect(g):
            g.init_effective_sets()
            generate_and_apply_pruning(g, TASK, pruning_model)
            nodes = {n["event"]: n["id"] for n in g.snapshot()["nodes"] if n["event"]}
            g.build_core_graph([nodes["Q1"], nodes["Q2"]])
            generate_and_install_semantic_nodes(g, TASK, semantic_model)
            g.build_semantic_graph()
            db.commit()
            tables = {}
            for name, event in (("servers", "Q1"), ("orders", "Q3")):
                oid = g.record(nodes[event])["logical_dependencies"][0]["table_id"]
                tables[name] = db.execute("SELECT %s::oid::regclass::text", (oid,)).fetchone()[0]
            before = (g.snapshot(), g.core_graph(), g.semantic_graph(), g.private_write_set())
            assert before[3]["intent_count"] == 1
            assert len(g.record(nodes["Q3"])["write_set_ref"]) == 3
            with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"], autocommit=True) as other:
                assert db.execute(f"TABLE {tables['orders']}").fetchall() == []
                assert other.execute(f"TABLE {tables['orders']}").fetchall() == []
                if scenario == "price_over_budget":
                    other.execute(f"UPDATE {tables['servers']} SET price=12000 WHERE id='A'")
                elif scenario == "external_key_collision":
                    other.execute(f"INSERT INTO {tables['orders']} VALUES(1001,'external','external')")
                business = other.execute(f"TABLE {tables['orders']}").fetchall()
                db.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
                try:
                    report = g.propagate_invalidations()
                finally:
                    db.execute("ROLLBACK")
                assert before == (g.snapshot(), g.core_graph(), g.semantic_graph(), g.private_write_set())
                validation = report["validation_report"]
                states = {s["event"]: s["state"] for s in report["node_states"]}
                if scenario == "baseline":
                    assert all(s == "VALID" for s in states.values())
                    assert not validation["unverifiable_data_node_ids"]
                    assert validation["private_write_observations"][0]["key_status"] == "OBSERVED_KEY_ABSENT"
                elif scenario == "price_over_budget":
                    assert states["Q1"] == states["L1"] == "INVALID"
                    assert all(states[e] == "PENDING" for e in ("Q2", "L2", "Q3", "Q4"))
                else:
                    observation = validation["private_write_observations"][0]
                    assert observation["key_status"] == "KEY_COLLISION" and observation["commit_candidate_blocked"]
                    assert states["Q4"] == "INVALID" and states["Q3"] == "VALID"
                assert other.execute(f"TABLE {tables['orders']}").fetchall() == business
                case = dict(scenario=scenario, execution_nodes=nodes,
                            staged_result=g.record(nodes["Q3"]), own_read=g.record(nodes["Q4"]),
                            private_write_set=before[3], effective_read_set=g.effective_read_set(),
                            metadata_committed_orders_empty=True, report=report,
                            history_and_pws_unchanged=True, business_rows_after_validation=business)
                released_check.update(table=tables["orders"], business=business)
                cases.append(case)
        def after_release():
            assert db.execute(f"TABLE {released_check['table']}").fetchall() == released_check["business"]
            cases[-1]["release_preserved_external_rows"] = True
        run_g0(db, on_sealed=inspect, on_released=after_release, staged=True)
    return dict(method="independent native staged orders; committed G2; external commits; fresh RR propagation", cases=cases)


if __name__ == "__main__":
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"], autocommit=True) as db:
        print(json.dumps(run(db), ensure_ascii=False, indent=2))
