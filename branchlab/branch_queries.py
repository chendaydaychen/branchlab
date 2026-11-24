"""Finite branch query plans over an immutable table and ordered private deltas.

Supported plans: complete/point scans, conjunctions of eq/ge/le predicates,
projection, ordering, and count/sum/min. Public scans and filters are shared;
private touched rows correct the public result. Unsupported plans fail closed.
"""
from copy import deepcopy
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import json
import math
import time
from uuid import uuid4

from branchlab.shared_computations import SharedReadCache, SourceDependency, digest


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


@dataclass(frozen=True)
class Query:
    keys: tuple[str, ...] | None = None
    predicates: tuple[tuple[str, str, object], ...] = ()
    projection: tuple[str, ...] = ()
    aggregate: str = "rows"
    field: str | None = None
    order_by: str | None = None

    def __post_init__(self):
        if self.aggregate not in {"rows", "count", "sum", "min", "max"}:
            raise ValueError("unsupported aggregate")
        if self.aggregate in {"sum", "min", "max"} and not self.field:
            raise ValueError("aggregate field required")
        if self.keys is not None and (len(set(self.keys)) != len(self.keys) or any(not isinstance(k, str) for k in self.keys)):
            raise ValueError("query keys must be unique strings")
        if any(op not in {"eq", "ge", "le", "lt"} for _, op, _ in self.predicates):
            raise ValueError("unsupported predicate")
        canonical(asdict(self))


@dataclass(frozen=True)
class Delta:
    operation_id: str
    key: str
    kind: str
    payload_json: str = "{}"

    @classmethod
    def make(cls, operation_id, key, kind, **payload):
        return cls(operation_id, key, kind, canonical(payload))


@dataclass(frozen=True)
class Branch:
    branch_id: str
    operations: tuple[Delta, ...] = ()

    def __post_init__(self):
        if not isinstance(self.branch_id, str) or not self.branch_id:
            raise ValueError("nonempty branch ID required")

    @property
    def revision(self):
        return digest([self.branch_id, [asdict(o) for o in self.operations]])


@dataclass(frozen=True)
class QueryResult:
    value_json: str
    evidence_json: str

    @property
    def value(self):
        return json.loads(self.value_json)

    @property
    def evidence(self):
        return json.loads(self.evidence_json)


def apply_operations(rows, operations):
    """Independent full-view materialization also used as a correctness oracle."""
    result = deepcopy(rows)
    seen = set()
    for operation in operations:
        if not operation.operation_id or operation.operation_id in seen:
            raise ValueError("private operation IDs must be nonempty and unique")
        seen.add(operation.operation_id)
        data = json.loads(operation.payload_json)
        key = operation.key
        if not isinstance(key, str) or not isinstance(data, dict):
            raise ValueError("invalid private operation payload")
        if operation.kind in {"insert", "replace"} and not isinstance(data.get("row"), dict):
            raise ValueError("insert/replace requires a row object")
        if operation.kind == "insert":
            if key in result:
                raise ValueError("insert collides with existing key")
            result[key] = deepcopy(data["row"])
        elif operation.kind == "replace":
            if key not in result:
                raise ValueError("replace requires an existing row")
            result[key] = deepcopy(data["row"])
        elif operation.kind == "delete":
            if key not in result:
                raise ValueError("delete requires an existing row")
            del result[key]
        elif operation.kind == "adjust":
            if key not in result:
                raise ValueError("adjust requires an existing row")
            field, amount = data["field"], data["amount"]
            before = result[key][field]
            if type(before) not in {int, float} or type(amount) not in {int, float} or not math.isfinite(before + amount):
                raise ValueError("adjust requires finite numeric values")
            result[key][field] = before + amount
        else:
            raise ValueError("unsupported private operation")
    canonical(result)
    return result


def matches(row, query):
    for field, op, value in query.predicates:
        actual = row[field]
        if op != "eq" and actual is None:
            return False
        if not {"eq": lambda: actual == value, "ge": lambda: actual >= value,
                "le": lambda: actual <= value, "lt": lambda: actual < value}[op]():
            return False
    return True


def render(rows, query):
    if query.aggregate == "count":
        return len(rows)
    if query.aggregate in {"sum", "min", "max"}:
        values = [row[query.field] for row in rows.values()]
        if any(type(v) not in {int, float} or not math.isfinite(v) for v in values):
            raise ValueError("aggregate requires finite numeric values")
        return sum(values) if query.aggregate == "sum" else (min(values, default=None) if query.aggregate == "min" else max(values, default=None))
    keys = sorted(rows, key=lambda k: (rows[k][query.order_by], k)) if query.order_by else sorted(rows)
    return [{"key": key, "row": {field: rows[key][field] for field in query.projection}
             if query.projection else deepcopy(rows[key])} for key in keys]


def independent_query(rows, branch, query):
    view = apply_operations(rows, branch.operations)
    selected = {k: row for k, row in view.items() if (query.keys is None or k in query.keys) and matches(row, query)}
    return render(selected, query)


class BranchQueryEngine:
    def __init__(self, rows, *, context="finite-table-query-v1", cache=None,
                 share_public=True, private_correction=True, profile=False, evidence_format="expanded"):
        if evidence_format not in {"expanded", "reference"}:
            raise ValueError("unsupported evidence format")
        self.evidence_format = evidence_format
        self._base = deepcopy(rows)
        if any(not isinstance(key, str) or not isinstance(row, dict) for key, row in self._base.items()):
            raise ValueError("table must map string keys to rows")
        self.snapshot_id = digest(self._base)
        self.context = context
        self.cache = cache or SharedReadCache()
        self.share_public = share_public
        self._isolation_id = uuid4().hex if not share_public else None
        self.private_correction = private_correction
        self.profile = profile
        self.phase_costs = {}
        self._phase_stack = []
        self.metrics = {"queries": 0, "public_scan_executions": 0, "public_rows_scanned": 0,
                        "public_filter_executions": 0, "public_filter_rows": 0,
                        "private_rows_recomputed": 0, "private_rows_materialized": 0,
                        "public_reuses": 0, "render_rows": 0,
                        "full_private_filter_rows": 0}

    @contextmanager
    def _phase(self, name):
        """Exclusive attribution: nested producer work is not counted twice.

        Profiling is optional and sequential, like execute_many. Cache resolve
        is evidence bookkeeping with its producer charged to public_scan.
        """
        if not self.profile:
            yield
            return
        entry = [time.perf_counter_ns(), time.process_time_ns(), 0, 0]
        self._phase_stack.append(entry)
        try:
            yield
        finally:
            wall, cpu = time.perf_counter_ns() - entry[0], time.process_time_ns() - entry[1]
            self._phase_stack.pop()
            total = self.phase_costs.setdefault(name, {"wall_ns": 0, "cpu_ns": 0})
            total["wall_ns"] += wall - entry[2]
            total["cpu_ns"] += cpu - entry[3]
            if self._phase_stack:
                self._phase_stack[-1][2] += wall
                self._phase_stack[-1][3] += cpu

    def execute(self, branch, query):
        with self._phase("other"):
            return self._execute(branch, query)

    def _execute(self, branch, query):
        self.metrics["queries"] += 1
        # Compute only touched private rows, preserving operation order. Do
        # validate all private operations, even those outside the query scope.
        touched = {o.key for o in branch.operations}
        with self._phase("private_materialization"):
            private = apply_operations({k: self._base[k] for k in touched if k in self._base}
                                       if self.private_correction else self._base, branch.operations)
        self.metrics["private_rows_materialized"] += len(touched) if self.private_correction else len(self._base)
        scan_arguments = {"keys": sorted(query.keys) if query.keys is not None else None}
        if not self.share_public:
            scan_arguments["isolated_execution"] = [self._isolation_id, self.metrics["queries"]]
        scan_key = "table_scan:" + canonical(scan_arguments)
        def scan():
            with self._phase("public_scan"):
                data = self._base if query.keys is None else {k: self._base[k] for k in query.keys if k in self._base}
                self.metrics["public_scan_executions"] += 1
                self.metrics["public_rows_scanned"] += len(data)
                content = canonical(data)
                return content, (SourceDependency("table_scan", scan_key.split(":", 1)[1], content,
                                                 self.snapshot_id, "complete_query_range"),)
        with self._phase("evidence"):
            source, reused, _ = self.cache.resolve(self.snapshot_id, scan_key, self.context, scan)
        self.metrics["public_reuses"] += int(reused)
        self.cache.register_consumer(source, branch.branch_id, "public_scan")
        # Full materialization filters its own view directly. It does not pay
        # for an unused public filter merely to inflate the ablation baseline.
        if not self.private_correction:
            filtered = source
        else:
            # Projection/aggregate/order changes share the same filtered rows.
            filter_key = "table_filter:" + canonical({"scan": source.computation_id, "predicates": query.predicates})
            filtered = self.cache.get_record(self.snapshot_id, filter_key, self.context)
            if filtered is None:
                with self._phase("public_filter"):
                    base_rows = json.loads(source.content)
                    selected = {k: row for k, row in base_rows.items() if matches(row, query)}
                    self.metrics["public_filter_executions"] += 1
                    self.metrics["public_filter_rows"] += len(base_rows)
                    selected_content = canonical(selected)
                with self._phase("evidence"):
                    filtered = self.cache.put(self.snapshot_id, filter_key, selected_content, context=self.context,
                                              dependencies=(), parents=(source.computation_id,))
            else:
                self.metrics["public_reuses"] += 1
            self.cache.register_consumer(filtered, branch.branch_id, "public_filter")
        relevant = touched if query.keys is None else touched.intersection(query.keys)
        with self._phase("private_filter_or_correction"):
            if self.private_correction:
                corrected = json.loads(filtered.content)
                for key in relevant:
                    corrected.pop(key, None)
                    if key in private and matches(private[key], query):
                        corrected[key] = private[key]
            else:
                # Full branch materialization and filtering, with complete
                # scope provenance inherited directly from the public scan.
                scoped = private if query.keys is None else {k: private[k] for k in query.keys if k in private}
                corrected = {k: row for k, row in scoped.items() if matches(row, query)}
                self.metrics["full_private_filter_rows"] += len(scoped)
        self.metrics["private_rows_recomputed"] += len(relevant)
        self.metrics["render_rows"] += len(corrected)
        with self._phase("render"):
            value = canonical(render(corrected, query))
        with self._phase("evidence"):
            return self._result(branch, query, filtered, value)

    def _result(self, branch, query, filtered, value):
        local = SourceDependency("private_delta", canonical({"branch_id": branch.branch_id,
                                 "revision": branch.revision}), canonical([asdict(o) for o in branch.operations]),
                                 self.snapshot_id, "branch_private_operations")
        result_key = "branch_result:" + canonical({"branch_id": branch.branch_id,
                         "revision": branch.revision, "query": asdict(query)})
        record = self.cache.put(self.snapshot_id, result_key, value, context=self.context,
                                dependencies=(local,), parents=(filtered.computation_id,))
        self.cache.register_consumer(record, branch.branch_id, "branch_result")
        evidence = {"snapshot_id": self.snapshot_id, "context": self.context, "branch_id": branch.branch_id,
                    "delta_revision": branch.revision, "query": asdict(query), "result_sha256": digest(json.loads(value)),
                    "computation_id": record.computation_id, "public_parent": filtered.computation_id}
        if self.evidence_format == "reference":
            evidence["evidence_format"] = "reference"
        else:
            evidence["dependencies"] = [asdict(d) for d in record.dependencies]
        return QueryResult(value, canonical(evidence))

    def execute_many(self, branches, query):
        if len({b.branch_id for b in branches}) != len(branches):
            raise ValueError("batch branch IDs must be unique")
        return {b.branch_id: self.execute(b, query) for b in branches}

    def verify_result(self, branch, query, result):
        evidence = result.evidence
        result_key = "branch_result:" + canonical({"branch_id": branch.branch_id,
                         "revision": branch.revision, "query": asdict(query)})
        record = self.cache.get_record(self.snapshot_id, result_key, self.context)
        if (record is None or record.computation_id != evidence.get("computation_id")
                or record.content != result.value_json
                or (evidence.get("evidence_format") != "reference"
                    and [asdict(d) for d in record.dependencies] != evidence.get("dependencies"))
                or list(record.parents) != [evidence.get("public_parent")]):
            return False
        if (evidence["snapshot_id"] != self.snapshot_id or evidence["context"] != self.context
                or evidence["branch_id"] != branch.branch_id or evidence["delta_revision"] != branch.revision
                or canonical(evidence["query"]) != canonical(asdict(query))
                or evidence["result_sha256"] != digest(result.value)):
            return False
        # Explicit independent full execution, never reuse its result cache.
        return result.value == independent_query(self._base, branch, query)
