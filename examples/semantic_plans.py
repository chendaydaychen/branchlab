"""Deterministic providers for the value-only semantic_view_v1 protocol."""
from branchlab.exact_json import loads
from examples.local_reexecution import order_contract
from examples.pruning_rules import example_model as prune_order
from examples.semantic_nodes import example_model as guard_order


def envelope(view, plan):
    return dict(scope=view["protocol"]["scope"], groups=view["needed"], plan=plan)


def independent(view):
    """Independent single-row choices. Guard the observed score on both sides."""
    family = view["family"]
    rules = []
    ids = view["handles"]["nodes"]
    records = {n["event"]: n for n in view["nodes"]}
    for name in view["needed"]:
        source = "q" + name[1:]
        row = records[source]["result"][0]
        oid = records[source]["logical"][0]["table_id"]
        pk = {"id": row["id"]}
        key = {"id": dict(kind="protected_output", key="id")}
        if "tag" in row:
            pk["tag"] = row["tag"]
            key["tag"] = dict(kind="fixed", value=row["tag"])
        if family == "pruning":
            rules.append(dict(source_sql_id=ids[source], target_llm_id=ids[name], table_id=oid,
                              remove_columns=["note"]))
        elif family == "svn":
            for op in ("le", "ge"):
                rules.append(dict(rule_id=name+op, protected_result=ids[name],
                                  bindings=[dict(name="n", source_sql_id=ids[source], table_id=oid,
                                                 row_id=pk, column_id="n")],
                                  predicate=dict(op=op, args=[{"ref": "n"}, {"const": {"type": "numeric",
                                                                                       "value": str(row["n"])}}])))
        else:
            edges = [e["id"] for e in view["handles"]["edges"]
                     if e["dst"] == ids[name] and e["type"] in ("DATA_FLOW", "OUTPUT")]
            rules.append(dict(contract_id=name, protected_result_id=ids[name], output_field="id",
                              covered_input_edge_ids=edges,
                              bindings=[dict(name="n", source_sql_id=ids[source], table_id=oid,
                                             column_id="n", row_key=key)],
                              predicate=dict(op="ge", args=[{"ref": "n"}, {"const": {"type": "numeric", "value": "0"}}])))
    key = "contracts" if family == "reuse" else "rules"
    return envelope(view, {"version": 1, key: rules})


def order(view):
    """Adapt the original order stubs using only the current server view."""
    ids = view["handles"]["nodes"]
    records = {n["event"]: {"logical_dependencies": n["logical"]} for n in view["nodes"] if n["kind"] == "SQL"}
    execution = {kind: [dict(event=n["event"], node_id=ids[n["event"]], record=records.get(n["event"]))
                        for n in view["nodes"] if n["kind"].lower() == kind] for kind in ("sql", "llm")}
    execution["writes"] = [dict(actual_rows=[n["write"][3]]) for n in view["nodes"] if n["write"]]
    if view["family"] == "pruning":
        plan = loads(prune_order(execution))
    elif view["family"] == "svn":
        sql = {n["event"]: n for n in view["nodes"]}
        candidates = []
        for src, dst, kind, positions in view["edges"]:
            if kind == "DATA_FLOW":
                for pos in positions:
                    oid, pk, column, value, producer, _ = sql[src]["reads"][pos]
                    if producer is None and value is not None:
                        candidates.append(dict(source_sql_id=ids[src], protected_result=ids[dst],
                                               table_id=oid, row_id=pk, column_id=column))
        plan = loads(guard_order(dict(execution=execution, binding_candidates=candidates)))
    else:
        plan = order_contract(view["handles"]["edges"], ids, records)
    return envelope(view, plan)

