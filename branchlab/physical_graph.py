"""Thin client for the native G0 adapter; all graph construction runs in C.

The caller owns physical transactions and logical graph lifetime. This module
does not commit, publish, or change the legacy runtime's behavior.
"""
from psycopg.types.json import Jsonb
from branchlab.exact_json import dumps, loads


class PhysicalGraph:
    def __init__(self, db, transaction_id, *, create=True, staged=False):
        self.db = db
        self.transaction_id = transaction_id
        if create:
            self.call("create_staged_graph" if staged else "create_graph")

    def call(self, operation, **payload):
        return self.db.execute(
            "SELECT branchlab_g0.call(%s,%s)",
            (operation, Jsonb(dict(payload, graph=self.transaction_id))),
        ).fetchone()[0]

    def register(self, relation):
        return self.call("register", relation=relation)

    def call_exact(self, operation, **payload):
        result = self.db.execute(
            "SELECT branchlab_g0.call(%s,%s::jsonb)::text",
            (operation, dumps(dict(payload, graph=self.transaction_id))),
        ).fetchone()[0]
        return loads(result)

    def read(self, event, relation, *, filter=None, predicates=(), bindings=(), controls=(), ordering_controls=False):
        return self.call("read", event=event, relation=relation, filter=filter or {},
                         predicates=list(predicates), bindings=list(bindings),
                         controls=list(controls),
                         **({"ordering_controls": True} if ordering_controls else {}))["node"]

    def insert(self, event, relation, values, *, bindings=(), controls=()):
        return self.call("insert", event=event, relation=relation, values=values,
                         bindings=list(bindings), controls=list(controls))["node"]

    def stage_insert(self, event, relation, values, *, bindings=(), controls=(), ordering_controls=False):
        return self.call("stage_insert",event=event,relation=relation,values=values,
                         bindings=list(bindings),controls=list(controls),
                         **({"ordering_controls": True} if ordering_controls else {}))["node"]

    def private_write_set(self):
        return self.call("get_private_write_set")

    def record(self, node):
        return self.call("get_execution_record", node=node)["record"]

    def invoke_llm(self, event, model, context, *, inputs=(), controls=()):
        """Pass actual referenced results/history to a callable model or stub.

        On redelivery, avoid calling the model twice. The backend compares the
        complete event, including context, references and recorded output.
        """
        inputs, controls = list(inputs), list(controls)
        previous = self.call_exact("get_event", event=event)
        if previous is None:
            materialized = []
            for node in inputs:
                record = self.call_exact("get_execution_record", node=node)["record"]
                value = record.get("result_ref", record.get("output_ref"))
                materialized.append({"node": node, "value": value})
            output = model({"context": context, "inputs": materialized,
                            "controls": [{"node": n, "value": self.call_exact("get_execution_record", node=n)["record"]["output_ref"]}
                                         for n in controls]})
        else:
            output = previous["record"].get("output_ref")
        return self.call_exact("llm", event=event, context=context, inputs=inputs,
                         controls=controls, output=output)["node"]

    def record_branch(self, observed, event, model, context, *, write, own, key, column):
        """Record a branch whose model consumes the same observed input twice."""
        inputs = [observed["node"]] * 2
        previous = observed["previous"]
        if previous is None:
            output = model({"context": context, "inputs": [
                {"node": node, "value": observed["value"]} for node in inputs], "controls": []})
        else:
            output = previous["output"]
        return self.call_exact("record_model_branch",
                               model=dict(event=event, context=context, output=output, inputs=inputs, controls=[]),
                               write=write, own=own, key=key, column=column)

    def snapshot(self):
        return self.call("snapshot")

    def seal(self):
        return self.call("seal")

    def release(self):
        return self.call("release")

    def init_effective_sets(self):
        return self.call("init_effective_sets")

    def shared_data_set(self, source_sql_id):
        return self.call("get_shared_data_set", source_sql_id=source_sql_id)

    def effective_set(self, edge):
        return self.call("get_effective_set", edge=edge)

    def select(self, universe, selector):
        return self.call("select_positions", universe=universe, selector=selector)

    def mask_op(self, op, a, b=None, *, node=None):
        payload = dict(op=op, a=a)
        if b is not None:
            payload["b"] = b
        if node is not None:
            payload["node"] = node
        return self.call("mask_op", **payload)

    def remove_from_edge(self, edge, *, mask=None, selector=None):
        if (mask is None) == (selector is None):
            raise ValueError("provide exactly one mask or selector")
        return self.call("remove_from_edge", edge=edge,
                         **({"mask": mask} if mask is not None else {"selector": selector}))

    def compile_pruning_plan(self, plan):
        return self.call("compile_pruning_plan", plan=plan)

    def apply_pruning_plan(self, plan):
        """Incremental deletion only. Business callers must reuse ONE accepted
        semantic plan per graph; alternatives require a future derived version.
        This low-level endpoint does not persist/coordinate semantic rounds.
        """
        return self.call("apply_pruning_plan", plan=plan)

    def build_core_graph(self, internal_sql_ids=()):
        """Runtime declaration, never model output. Default preserves direct reads.
        Only declare read-only tentative results with ALL uses traced as DATA_FLOW.
        """
        return self.call("build_core_graph", internal_sql_ids=list(internal_sql_ids))

    def core_graph(self):
        return self.call("get_core_graph")

    def effective_read_set(self):
        return self.call("get_effective_read_set")

    def affected_routes(self, data_node_ids):
        """Historical DataNode first hops only; no version/conflict detection."""
        return self.call("get_affected_routes", data_node_ids=list(data_node_ids))

    def logical_routes(self, sql_node_ids):
        return self.call("get_logical_routes", sql_node_ids=list(sql_node_ids))

    def compile_semantic_plan(self, plan):
        return self.call("compile_semantic_plan", plan=plan)

    def install_semantic_nodes(self, plan):
        return self.call("install_semantic_nodes", plan=plan)

    def semantic_nodes(self):
        return self.call("get_semantic_nodes")

    def evaluate_semantic_node(self, svn_id, *, mode="historical", values=None):
        payload = dict(svn_id=svn_id, mode=mode)
        if values is not None:
            payload["values"] = values
        return self.call("evaluate_semantic_node", **payload)

    def build_semantic_graph(self):
        return self.call("build_semantic_graph")

    def semantic_graph(self):
        return self.call("get_semantic_graph")

    def semantic_affected_routes(self, data_node_ids):
        """G2 physical first hops; C3 must separately handle logical/execution dependencies."""
        return self.call("get_semantic_affected_routes", data_node_ids=list(data_node_ids))

    def affected_semantic_nodes(self, data_node_ids):
        return self.call("get_affected_semantic_nodes", data_node_ids=list(data_node_ids))

    def resolve_semantic_gates(self, data_node_ids, validation_results=()):
        """Pure supplied-results experiment, without evaluator calls or commit authority."""
        return self.call("resolve_semantic_gates", data_node_ids=list(data_node_ids),
                         validation_results=list(validation_results))

    def validate_conflicts(self):
        """Caller must commit G2, then explicitly begin a fresh read-write RR transaction.

        This never commits an existing transaction and never authorizes publication.
        """
        return self.call("validate_conflicts")

    def propagate_invalidations(self):
        """One native RR validation + conditional propagation; no execution or commit."""
        return self.call("propagate_invalidations")

    def validate_conflicts_incremental(self):
        """Validate effective dependencies and all logical obligations in read-write RR."""
        return self.call_exact("validate_conflicts_incremental")

    def propagate_invalidations_incremental(self):
        """Propagate from an incremental validation in read-write RR."""
        return self.call_exact("propagate_invalidations_incremental")
