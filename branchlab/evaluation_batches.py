"""Sealed finite-table candidate frames, explicitly separated from branch heads.

This is a finite query adapter, not a general SQL optimizer. Comparisons bind
the entire declared membership, including currently infeasible candidates.
"""
from copy import deepcopy
from dataclasses import asdict
import json
from branchlab.branch_queries import Branch, BranchQueryEngine, Query, canonical
from branchlab.shared_computations import digest


class EvaluationBatch:
    def __init__(self, rows, branches, query, *, evidence_format="reference", share_public=True):
        branches = tuple(deepcopy(branches))
        if not branches or len({b.branch_id for b in branches}) != len(branches):
            raise ValueError("nonempty unique candidate set required")
        # JSON sealing also freezes nested mutable predicate values.
        self._rows_json = canonical(rows)
        self._branches = branches
        self._query_json = canonical(asdict(query))
        self._manifest_json = canonical({"snapshot": digest(rows),
            "members": [{"id": b.branch_id, "revision": b.revision} for b in branches],
            "query": json.loads(self._query_json)})
        self._frame_id = digest(json.loads(self._manifest_json))
        self._engine = BranchQueryEngine(json.loads(self._rows_json), evidence_format=evidence_format,
                                        share_public=share_public)

    @property
    def frame_id(self):
        return self._frame_id

    @property
    def manifest(self):
        return json.loads(self._manifest_json)

    @property
    def query(self):
        q = json.loads(self._query_json)
        return Query(keys=None if q["keys"] is None else tuple(q["keys"]),
                     predicates=tuple(tuple(p) for p in q["predicates"]),
                     projection=tuple(q["projection"]), aggregate=q["aggregate"],
                     field=q["field"], order_by=q["order_by"])

    def evaluate(self):
        return self._engine.execute_many(self._branches, self.query)

    def compare_min(self, results):
        if set(results) != {b.branch_id for b in self._branches}:
            raise ValueError("comparison membership mismatch")
        for branch in self._branches:
            if not self._engine.verify_result(branch, self.query, results[branch.branch_id]):
                raise ValueError("invalid candidate evidence")
        values = {bid: r.value for bid, r in results.items()}
        if any(v is not None and type(v) not in {float, int} for v in values.values()):
            raise ValueError("comparison requires numeric scalar results")
        ranked = sorted((v, bid) for bid, v in values.items() if v is not None)
        return {"frame_id": self.frame_id, "manifest": self.manifest, "values": values,
                "winner": ranked[0][1] if ranked else None,
                "result_refs": {bid: r.evidence["computation_id"] for bid, r in results.items()}}

    def bundle(self, results):
        return self._engine.cache.evidence_bundle(r.evidence["computation_id"] for r in results.values())


def branch_local_join(left_results, right_results, left_field, right_field):
    """Finite inner equijoin; reject mismatched branch revisions/snapshots.

    Caller must verify each source against its trusted engine first. This
    helper preserves identities but does not itself authenticate evidence.
    """
    if set(left_results) != set(right_results):
        raise ValueError("join membership mismatch")
    output = {}
    for bid, left in left_results.items():
        right = right_results[bid]
        for key in ("branch_id", "snapshot_id", "delta_revision"):
            if left.evidence[key] != right.evidence[key]:
                raise ValueError("join frame mismatch")
        if left.evidence["branch_id"] != bid:
            raise ValueError("join identity mismatch")
        output[bid] = [{"branch_id": bid, "left": l, "right": r}
                       for l in left.value for r in right.value
                       if l["row"][left_field] == r["row"][right_field]]
    return output
