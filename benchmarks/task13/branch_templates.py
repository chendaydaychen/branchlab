"""Transaction-local templates only for the deterministic branch-nonnegative-v1 provider."""
from copy import deepcopy


def reuse_template(family, provider, trace):
    # Initial plans are keyed by event, never by backend-specific node IDs.
    # Each model consumes a single-row qN (twice) and returns its id.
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
            if len(items) == len(names):
                for name, item in zip(names, items):
                    templates[name] = (bindings[name][2], deepcopy(item))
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
