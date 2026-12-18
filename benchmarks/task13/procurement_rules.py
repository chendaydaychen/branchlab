"""Compile checked, decision-local evidence for the fixed procurement benchmark."""
from branchlab.exact_json import dumps
from .mechanism_benchmark import ProcurementWorkflow, procurement_contract
from .workloads import TASK


INSTRUCTIONS = """
Return one JSON object with the requested decision field plus two fields:
"keep": list of relevant server column names for this decision alone, excluding id.
"conditions": list of [column, comparison, rhs] triples, all required to keep
the decision feasible. Use bare field names, comparisons "le" or "ge", and
integer thresholds or the name of the other column for a cross-table test.
Use server fields on the left. Derive conditions from the stated constraints,
not the observed numbers. Input order is only an initial tie breaker. IDs and
existence are checked separately. Do not include conditions from another step.
"""


class GeneratedRules(ProcurementWorkflow):
    def __init__(self):
        self.active = {}
        self.history = []
        self.providers = (("C1", "pruning", self.prune), ("C2", "svn", self.guards),
                          ("C3", "reuse", self.reuse))

    def record(self, event, response):
        key = "server" if event == "L1" else "logistics"
        decision = {key: response.get(key)}
        self.active.pop(event, None)
        constraints = TASK["constraints"]
        expected = ({"price": ("le", constraints["max_price"]), "memory": ("ge", constraints["min_memory_gb"])}
                    if event == "L1" else {"weight": ("le", "max_weight")})
        keep, tests = response.get("keep"), response.get("conditions")
        # Fail closed on missing coverage, untrusted identifiers and weaker bounds.
        ok = (set(response) == {key, "keep", "conditions"} and isinstance(keep, list)
              and all(isinstance(k, str) for k in keep) and sorted(keep) == sorted(expected)
              and isinstance(tests, list) and len(tests) == len(expected)
              and all(isinstance(t, list) and len(t) == 3 and isinstance(t[0], str)
                      and type(t[2]) in (int, str) and expected.get(t[0]) == tuple(t[1:]) for t in tests)
              and sorted(t[0] for t in tests) == sorted(keep))
        if ok:
            self.active[event] = (keep, tests)
        self.history.append(dict(event=event, accepted=ok, keep=keep if ok else [], conditions=tests if ok else []))
        return decision

    def prune(self, execution):
        rules = []
        if len(self.active) == 2:
            source = next(n for n in execution["sql"] if n["event"] == "Q1")
            targets = {n["event"]: n["node_id"] for n in execution["llm"]}
            selected = execution["writes"][-1]["actual_rows"][0]["server_id"]
            for event, (keep, _) in self.active.items():
                rules.append(dict(source_sql_id=source["node_id"], target_llm_id=targets[event],
                                  table_id=source["record"]["logical_dependencies"][0]["table_id"],
                                  remove_rows=dict(mode="except", row_ids=[{"id": selected}]),
                                  remove_columns=[k for k in ("id", "price", "memory", "weight", "brand")
                                                  if k not in keep]))
        return dumps(dict(version=1, rules=rules))

    def guards(self, context):
        execution = context["execution"]
        nodes = {n["event"]: n["node_id"] for n in execution["sql"] + execution["llm"]}
        order = execution["writes"][-1]["actual_rows"][0]
        rules = []
        if len(self.active) == 2:
            for event, (_, tests) in self.active.items():
                for column, op, rhs in tests:
                    bindings = []
                    for field in [column] + ([rhs] if isinstance(rhs, str) else []):
                        source, key = ("Q2", "logistics_id") if field == "max_weight" else ("Q1", "server_id")
                        matches = [c for c in context["binding_candidates"]
                                   if c["source_sql_id"] == nodes[source] and c["protected_result"] == nodes[event]
                                   and c["row_id"] == {"id": order[key]} and c["column_id"] == field]
                        if len(matches) != 1:
                            raise ValueError("ambiguous procurement binding")
                        bindings.append(dict(name=field, source_sql_id=nodes[source], table_id=matches[0]["table_id"],
                                             row_id={"id": order[key]}, column_id=field))
                    right = {"ref": rhs} if isinstance(rhs, str) else {"const": dict(type="numeric", value=str(rhs))}
                    rules.append(dict(rule_id="S"+str(len(rules)+1), protected_result=nodes[event],
                                      bindings=bindings, predicate=dict(op=op, args=[{"ref": column}, right])))
        return dumps(dict(version=1, rules=rules))

    def reuse(self, context):
        return procurement_contract(context) if len(self.active) == 2 else dict(version=1, contracts=[])
