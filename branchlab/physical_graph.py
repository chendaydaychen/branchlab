"""Thin client for the native G0 adapter; all graph construction runs in C.

The caller owns physical transactions and logical graph lifetime. This module
does not commit, publish, or change the legacy runtime's behavior.
"""
from psycopg.types.json import Jsonb


class PhysicalGraph:
    def __init__(self, db, transaction_id, *, create=True):
        self.db = db
        self.transaction_id = transaction_id
        if create:
            self.call("create_graph")

    def call(self, operation, **payload):
        return self.db.execute(
            "SELECT branchlab_g0.call(%s,%s)",
            (operation, Jsonb(dict(payload, graph=self.transaction_id))),
        ).fetchone()[0]

    def register(self, relation):
        return self.call("register", relation=relation)

    def read(self, event, relation, *, filter=None, predicates=(), bindings=(), controls=()):
        return self.call("read", event=event, relation=relation, filter=filter or {},
                         predicates=list(predicates), bindings=list(bindings),
                         controls=list(controls))["node"]

    def insert(self, event, relation, values, *, bindings=(), controls=()):
        return self.call("insert", event=event, relation=relation, values=values,
                         bindings=list(bindings), controls=list(controls))["node"]

    def record(self, node):
        return self.call("get_execution_record", node=node)["record"]

    def invoke_llm(self, event, model, context, *, inputs=(), controls=()):
        """Pass actual referenced results/history to a callable model or stub.

        On redelivery, avoid calling the model twice. The backend compares the
        complete event, including context, references and recorded output.
        """
        inputs, controls = list(inputs), list(controls)
        previous = self.call("get_event", event=event)
        if previous is None:
            materialized = []
            for node in inputs:
                record = self.record(node)
                value = record.get("result_ref", record.get("output_ref"))
                materialized.append({"node": node, "value": value})
            output = model({"context": context, "inputs": materialized,
                            "controls": [{"node": n, "value": self.record(n)["output_ref"]}
                                         for n in controls]})
        else:
            output = previous["record"].get("output_ref")
        return self.call("llm", event=event, context=context, inputs=inputs,
                         controls=controls, output=output)["node"]

    def snapshot(self):
        return self.call("snapshot")

    def seal(self):
        return self.call("seal")

    def release(self):
        return self.call("release")
