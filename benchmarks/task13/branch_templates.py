"""Bounded templates for the deterministic branch-nonnegative-v1 provider."""
from contextlib import contextmanager
from copy import deepcopy
from threading import Lock
from time import perf_counter


class WorkflowTemplates:
    """One slot per experiment cohort. Publish only after capture and adoption."""

    def __init__(self):
        self._lock = Lock()
        self._published = None

    @contextmanager
    def acquire(self, key, trace):
        start = perf_counter()
        with self._lock:
            trace["template_wait_ms"] = (perf_counter()-start)*1000
            if self._published is None or self._published[0] != key:
                trace["template_source"] = "cold"
                plans = {f: {} for f in ("pruning", "svn", "reuse")}
                yield plans
                if all(plans.values()):
                    self._published = (key, deepcopy(plans))
                return
            trace["template_source"] = "shared"
            published = self._published[1]
        # Published snapshots are replaced as a unit. Copying a snapshot
        # outside the lock lets independent readers bind concurrently.
        yield deepcopy(published)


def skeleton(family, item):
    """No previous job's row keys, node IDs or edge IDs survive publication."""
    rule = deepcopy(item)
    if family == "pruning":
        del rule["source_sql_id"], rule["target_llm_id"]
    else:
        del rule["bindings"][0]["source_sql_id"]
        if family == "svn":
            del rule["protected_result"], rule["bindings"][0]["row_id"]
        else:
            del rule["protected_result_id"], rule["covered_input_edge_ids"]
    return rule


def reuse_template(family, provider, trace, templates=None):
    # Initial plans are keyed by event, never by backend-specific node IDs.
    # Each model consumes a single-row qN (twice) and returns its id.
    if templates is None:
        templates = {}

    def bind(view):
        ids = view["handles"]["nodes"]
        nodes = {node["event"]: node for node in view["nodes"]}
        names = [n for n in view["needed"] if n.startswith("m")]
        array = "contracts" if family == "reuse" else "rules"
        scope = view["protocol"]["scope"]
        if (view["family"] != family or scope != "independent_branch_v1" or
                not names or len(set(names)) != len(names)):
            return provider(view)
        bindings = {}
        for name in names:
            source = "q" + name[1:]
            node = nodes[source]
            if (len(node["result"]) != 1 or set(node["result"][0]) != {"id", "n", "note"}
                    or len(node["logical"]) != 1):
                return provider(view)
            row = node["result"][0]
            bindings[name] = (ids[source], ids[name], node["logical"][0]["table_id"], row["id"])

        if not templates:
            original = provider(view)
            items = original["plan"][array]
            # A provider may reorder its rules. Index by actual target and
            # verify each source before publishing any part of the family.
            target_field = {"pruning": "target_llm_id", "svn": "protected_result",
                            "reuse": "protected_result_id"}[family]
            by_target = {item[target_field]: item for item in items}
            if len(items) != len(names) or len(by_target) != len(names):
                return original
            pending = {}
            for name, (src, dst, table, _) in bindings.items():
                item = by_target.get(dst)
                if item is None or (family != "pruning" and len(item["bindings"]) != 1):
                    return original
                binding = item if family == "pruning" else item["bindings"][0]
                if binding["source_sql_id"] != src or binding["table_id"] != table:
                    return original
                pending[name] = (table, skeleton(family, item))
            templates.update(pending)
            return original

        rules = []
        for name, (src, dst, table, key) in bindings.items():
            if name not in templates or templates[name][0] != table:
                return provider(view)
            rule = deepcopy(templates[name][1])
            if family == "pruning":
                rule.update(source_sql_id=src, target_llm_id=dst)
            elif family == "svn":
                rule["protected_result"] = dst
                rule["bindings"][0].update(source_sql_id=src, row_id={"id": key})
            else:
                rule["protected_result_id"] = dst
                rule["bindings"][0]["source_sql_id"] = src
                rule["covered_input_edge_ids"] = [e["id"] for e in view["handles"]["edges"]
                                                 if e["dst"] == dst and e["type"] in ("DATA_FLOW", "OUTPUT")]
            rules.append(rule)
        trace.setdefault("template_hits", []).append(dict(family=family, names=names))
        return dict(scope=scope, groups=view["needed"], plan={"version": 1, array: rules})

    return bind
