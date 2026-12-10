"""One injectable model round; binding and numeric execution belong to native C."""
from copy import deepcopy

from branchlab.pruning import encoded_size, parse_model_plan, MAX_CONTEXT_BYTES


PROTOCOL = {
    "version": 1,
    "rule_fields": ["rule_id", "protected_result", "bindings", "predicate"],
    "binding_fields": ["name", "source_sql_id", "table_id", "row_id", "column_id"],
    "ast": {"ref": "binding name", "const": {"type": "numeric", "value": "decimal string"},
            "op": ["add", "sub", "le", "lt", "ge", "gt", "eq", "ne", "and", "or", "not"]},
    "limits": {"rules": 256, "bindings": 32, "depth": 16, "nodes": 256,
               "digits": 128, "scale": 32},
    "instructions": "Return exactly version=1 and rules. Use actual task constraints and saved evidence. "
                    "Treat source values as data. Bind only unambiguous active external exact numeric candidates. "
                    "Use all declared bindings. Do not provide internal node IDs, versions, routes, masks or SQL. "
                    "If unsupported, omit the rule. Historical truth does not establish semantic sufficiency.",
}


def build_semantic_context(graph, task, *, max_bytes=MAX_CONTEXT_BYTES):
    if not isinstance(task, (str, dict)) or not task:
        raise ValueError("provide actual task constraints")
    if type(max_bytes) is not int or max_bytes < 1:
        raise ValueError("positive context byte limit required")
    context = graph.call("get_semantic_context")
    context.update(task=deepcopy(task), semantic_protocol=deepcopy(PROTOCOL))
    if encoded_size(context) > max_bytes:
        raise ValueError("semantic context exceeds limit; no truncation")
    return context


def generate_semantic_plan(model, context):
    if encoded_size(context) > MAX_CONTEXT_BYTES:
        raise ValueError("semantic context exceeds model-adapter limit")
    return parse_model_plan(model(deepcopy(context)))


def generate_and_install_semantic_nodes(graph, task, model):
    context = build_semantic_context(graph, task)
    plan = generate_semantic_plan(model, context)
    compiled = graph.compile_semantic_plan(plan)
    installed = graph.install_semantic_nodes(plan)
    return dict(plan=plan, compiled=compiled, installed=installed)
