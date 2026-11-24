"""Snapshot-scoped read computations with immutable provenance and single flight.

This is an exact-result policy, not a cross-snapshot semantic equivalence engine.
Query dependencies retain the complete call/output, including empty results;
re-executing the query can therefore detect changes to its result range.
"""
from concurrent.futures import Future
from dataclasses import asdict, dataclass
import hashlib
import json
import threading


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class SourceDependency:
    name: str
    arguments_json: str
    content: str
    snapshot_id: str = ""
    kind: str = "tool_query_result"

    @property
    def arguments(self):
        return json.loads(self.arguments_json)

    @property
    def key(self):
        return f"{self.name}:{self.arguments_json}"


@dataclass(frozen=True)
class ComputationRecord:
    computation_id: str
    namespace: str
    key: str
    context: str
    content: str
    dependencies: tuple[SourceDependency, ...]
    parents: tuple[str, ...] = ()
    policy: str = "exact-input-context-snapshot-v1"


def verify_bundle_integrity(bundle):
    """Check transport integrity only; authority/freshness need a trusted store."""
    try:
        dependencies, nodes = bundle["dependencies"], bundle["nodes"]
        if any(digest(body) != did for did, body in dependencies.items()):
            return False
        visiting, visited = set(), set()
        def check(cid):
            if cid in visiting:
                return False
            if cid in visited:
                return True
            visiting.add(cid)
            node = nodes[cid]
            bodies = [dependencies[did] for did in node["dependencies"]]
            if digest([node["namespace"], node["key"], node["context"], node["content"], bodies, node["parents"]]) != cid:
                return False
            if node["computation_id"] != cid or any(d["snapshot_id"] not in {"", node["namespace"]} for d in bodies):
                return False
            for parent_id in node["parents"]:
                parent = nodes[parent_id]
                if (parent["namespace"] != node["namespace"] or parent["context"] != node["context"]
                        or not set(parent["dependencies"]).issubset(node["dependencies"]) or not check(parent_id)):
                    return False
            visiting.remove(cid)
            visited.add(cid)
            return True
        return all(check(cid) for cid in nodes)
    except (KeyError, TypeError, ValueError):
        return False


class SharedReadCache:
    def __init__(self):
        self._lock = threading.RLock()
        self._entries = {}
        self._records = {}
        self._consumers = {}
        self._pending = {}
        self._epochs = {}

    def get(self, namespace, key, context=""):
        record = self.get_record(namespace, key, context)
        return record.content if record else None

    def get_record(self, namespace, key, context=""):
        with self._lock:
            return self._entries.get((namespace, key, context))

    def active_record(self, computation_id):
        """Resolve references only against the live trusted evidence store."""
        with self._lock:
            record = self._records.get(computation_id)
            if record and self._entries.get((record.namespace, record.key, record.context)) == record:
                return record
            return None

    def evidence_bundle(self, computation_ids):
        """Export one deduplicated transport bundle; not a freshness certificate.

        Internal dependency closures remain expanded. This optimizes transport
        size, not the cost of constructing/hashing those closures.
        """
        with self._lock:
            nodes, dependencies = {}, {}
            def visit(cid):
                if cid in nodes:
                    return
                record = self.active_record(cid)
                if record is None:
                    raise ValueError("missing or inactive evidence")
                refs = []
                for dependency in record.dependencies:
                    body = asdict(dependency)
                    did = digest(body)
                    dependencies[did] = body
                    refs.append(did)
                nodes[cid] = {**asdict(record), "dependencies": refs}
                for parent in record.parents:
                    visit(parent)
            for cid in computation_ids:
                visit(cid)
            return {"nodes": nodes, "dependencies": dependencies}

    def put(self, namespace, key, content, *, context="", dependencies=None, parents=(), _publish=True):
        # Compatibility callers still produce a real query dependency.
        if dependencies is None:
            name, arguments_json = key.split(":", 1)
            dependencies = (SourceDependency(name, arguments_json, content, namespace),)
        with self._lock:
            closure = {digest(asdict(d)): d for d in dependencies}
            for parent_id in parents:
                parent = self._records[parent_id]
                if parent.namespace != namespace or parent.context != context:
                    raise ValueError("derived computations must use the same snapshot and context")
                if self._entries.get((namespace, parent.key, context)) != parent:
                    raise ValueError("derived computation uses an invalidated parent")
                closure.update((digest(asdict(d)), d) for d in parent.dependencies)
            deps = tuple(closure[k] for k in sorted(closure))
            if any(d.snapshot_id not in {"", namespace} for d in deps):
                raise ValueError("dependency snapshot does not match computation")
            if not deps:
                raise ValueError("shareable computation requires source dependencies")
            record_id = digest([namespace, key, context, content, [asdict(d) for d in deps], list(parents)])
            record = ComputationRecord(record_id, namespace, key, context, content, deps, tuple(parents))
            self._records[record_id] = record
            if _publish:
                previous = self._entries.get((namespace, key, context))
                if previous and previous.computation_id != record_id:
                    self.invalidate_computation(previous.computation_id)
                self._entries[(namespace, key, context)] = record
            return record

    def resolve(self, namespace, key, context, producer):
        """Return (record, reused, waited); errors never become cached results."""
        with self._lock:
            found = self._entries.get((namespace, key, context))
            if found:
                return found, True, False
            epoch = self._epochs.get(namespace, 0)
            pending_key = (namespace, key, context, epoch)
            future = self._pending.get(pending_key)
            owner = future is None
            if owner:
                future = self._pending[pending_key] = Future()
        if not owner:
            return future.result(), True, True
        try:
            content, dependencies = producer()
            with self._lock:
                # Publishing and completing under this lock prevents stale
                # completion from undoing a namespace invalidation.
                record = self.put(namespace, key, content, context=context, dependencies=dependencies,
                                  _publish=self._epochs.get(namespace, 0) == epoch)
                future.set_result(record)
            return record, False, False
        except BaseException as error:
            future.set_exception(error)
            raise
        finally:
            with self._lock:
                self._pending.pop(pending_key, None)

    def register_consumer(self, record, branch_id, via):
        with self._lock:
            self._consumers.setdefault(record.computation_id, set()).add((branch_id, via))

    def invalidate_namespace(self, namespace):
        with self._lock:
            self._epochs[namespace] = self._epochs.get(namespace, 0) + 1
            keys = [k for k in self._entries if k[0] == namespace]
            for key in keys:
                del self._entries[key]
            return len(keys)

    def invalidate_computation(self, computation_id):
        """Evict an entry and all derived descendants; retain historical audit."""
        with self._lock:
            invalid = {computation_id}
            while True:
                expanded = invalid | {r.computation_id for r in self._records.values()
                                      if invalid.intersection(r.parents)}
                if expanded == invalid:
                    break
                invalid = expanded
            keys = [k for k, r in self._entries.items() if r.computation_id in invalid]
            for key in keys:
                del self._entries[key]
            return len(keys)

    def audit(self):
        with self._lock:
            active = {r.computation_id for r in self._entries.values()}
            return [{**asdict(r), "active": rid in active,
                     "consumers": [{"branch_id": b, "via": v}
                                   for b, v in sorted(self._consumers.get(rid, ()))]}
                    for rid, r in sorted(self._records.items())]
