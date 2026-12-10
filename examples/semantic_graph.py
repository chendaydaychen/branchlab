"""Real order G2 partition and supplied-result gates; no concurrent verifier."""
import json
import os

import psycopg

from examples.semantic_nodes import run as run_svn


def run(db):
    result={}
    def inspect(g):
        before=(g.snapshot(),g.core_graph(),g.effective_read_set(),g.semantic_nodes())
        masks={e["id"]:g.effective_set(e["id"]) for e in before[0]["edges"] if e["type"]=="DATA_FLOW"}
        tables=[t["table_id"] for t in g.call("get_pruning_context")["tables"]]
        # Table names come from the real catalog, not model data.
        names=[db.execute("SELECT %s::oid::regclass::text",(oid,)).fetchone()[0] for oid in tables]
        rows=[db.execute(f"SELECT to_jsonb(t) FROM {name} t ORDER BY to_jsonb(t)::text").fetchall() for name in names]
        result["status"]=g.build_semantic_graph()
        result["g2"]=g.semantic_graph()
        labels={f"{n['record']['row_id']['id']}.{n['record']['column_id']}":n["id"]
                for n in before[0]["nodes"] if n["kind"]=="Data"}
        result["data_labels"]=labels
        ers=before[2]["physical_data_nodes"]
        result["all_effective_routes"]=g.semantic_affected_routes(ers)
        def scenario(label,changed,svn_id=None,frame=None):
            ids=[labels[k] for k in changed]
            nodes=g.affected_semantic_nodes(ids)
            evaluation=g.evaluate_semantic_node(svn_id,mode="supplied",values={
                k:dict(type="numeric",value=v) for k,v in frame.items()}) if svn_id else None
            provided=[] if evaluation is None else [{k:evaluation[k] for k in ("svn_id","result")}]
            return dict(label=label,changed=changed,affected_nodes=nodes,evaluation=evaluation,
                        gates=g.resolve_semantic_gates(ids,provided))
        result["scenarios"]=[
            scenario("price within budget",["A.price"],1,{"price":"9000"}),
            scenario("price over budget",["A.price"],1,{"price":"12000"}),
            scenario("price unchecked",["A.price"]),
            scenario("two changed inputs, one S3",["A.weight","X.max_weight"],3,{"weight":"20","capacity":"30"}),
            scenario("S3 false",["A.weight","X.max_weight"],3,{"weight":"35","capacity":"30"}),
            scenario("S3 incomplete frame",["A.weight","X.max_weight"],3,{"weight":"20"}),
            scenario("pruned data",["A.brand","B.price"]),
            scenario("protected and residual same target",["A.weight","Y.max_weight"],3,{"weight":"20","capacity":"30"})]
        result["unchanged"] = before==(g.snapshot(),g.core_graph(),g.effective_read_set(),g.semantic_nodes()) and all(
            g.effective_set(e)==m for e,m in masks.items()) and rows==[
                db.execute(f"SELECT to_jsonb(t) FROM {name} t ORDER BY to_jsonb(t)::text").fetchall() for name in names]
        assert result["unchanged"]
    run_svn(db,on_installed=inspect)
    return result


if __name__=="__main__":
    with psycopg.connect(os.environ["BRANCHLAB_G0_DSN"]) as db:
        print(json.dumps(run(db),ensure_ascii=False,indent=2))
