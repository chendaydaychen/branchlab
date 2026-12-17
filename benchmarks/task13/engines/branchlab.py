"""Only this adapter invokes the BranchLab extension."""
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from branchlab.exact_json import dumps, loads
from branchlab.final_commit import commit_once, commit_physical, repair_to_commit
from branchlab.graph_generations import LogicalTransaction
from branchlab.physical_graph import PhysicalGraph
from examples.graph_generations import candidate_contract
from examples.pruning_rules import example_model as pruning
from examples.semantic_nodes import example_model as guards

from ..workloads import Calls, TASK, Stop, choose, now, ms


def branch_plans(view, *, nonnegative):
    from examples.semantic_plans import independent
    requested = view["needed"]
    result = independent(dict(view, needed=[target for target in requested if target.startswith("m")]))
    if nonnegative and view["family"] == "svn":
        rules = result["plan"]["rules"]
        rules[:] = [r for r in rules if r["predicate"]["op"] == "ge"]
        for rule in rules:
            rule["predicate"]["args"][1]["const"]["value"] = "0"
    return dict(result, groups=requested)


class BranchLab:
    def __init__(self, db, task, calls, trace, *, semantic, remaining, activated, components=None,
                 diagnose=False, previous_choices=None, **_):
        self.db, self.task, self.calls, self.trace = db, task, calls, trace
        self.semantic, self.remaining, self.activated = semantic, remaining, activated
        self.graph = self.tx = None
        self.events = {}
        self.auto_repair = semantic and getattr(task, "auto_repair", False)
        self.model_inputs = {}
        self.guard_roots = {}
        self.diagnose = diagnose
        self.execution = getattr(task, "execution", "baseline")
        self.recorded_choices = {}
        self.previous_choices = previous_choices or {}
        self.replay = None
        self.parallel_retry = self.execution == "parallel" and bool(self.previous_choices)
        if self.execution in ("exact", "adaptive", "parallel"):
            if not (semantic and calls.provider is choose and getattr(task, "nonnegative", False)
                    and task.point_results and task.workflow and not task.connected
                    and not task.shared_budget and not task.separate_results):
                raise ValueError("choice replay requires the independent nonnegative selector")
            self.replay = "adaptive" if self.execution == "parallel" else self.execution
            self.execution = "restart"
        self.choice_contract = None
        if self.execution == "contract" and semantic:
            self.choice_contract = task.can_reuse
            self.execution = "restart"
        self.restart_only = self.execution == "restart" and semantic
        if self.execution in ("prepared", "restart"):
            self.execution = "compact"
        self.compact_initial = semantic and (self.execution == "compact" or
                                             getattr(task, "compact_open", False))
        self.batch_branch = self.execution in ("batched", "compact") and semantic
        self.lazy = self.execution in ("lazy", "reuse", "batched", "compact") and semantic
        if self.execution in ("cached", "cold", "warm", "lazy", "reuse", "batched", "compact"):
            self.execution = "fast"
        self.components = frozenset(("C1", "C2", "C3") if semantic else ()) if components is None else components
        # With one decision there are no independent model calls to salvage.
        # Try semantic certification first. On invalidation rebuild the whole
        # decision and use strict physical certification on the fresh attempt.
        if semantic and getattr(task, "single_decision", False):
            self.components = frozenset(("C1", "C2"))
            if trace["attempt"] > 1:
                self.lazy = self.restart_only = True

    def begin(self):
        graph_id = uuid4().hex
        if self.compact_initial:
            graph = PhysicalGraph(self.db, graph_id, create=False)
            relations = self.task.relations
            requests = [dict(relation=r.label, **({"point_key": r.point_key} if r.point_key is not None else {}))
                        for r in relations]
            names = graph.call_exact("open_staged_graph", relations=requests)["relations"]
            self.graph = graph
            self.trace["graph"] = graph_id
            self.relation_names = dict(zip(relations, names, strict=True))
            return
        self.graph = PhysicalGraph(self.db, graph_id, staged=True)
        self.trace["graph"] = graph_id
        self.relation_names = {}
        for r in self.task.relations:
            name = r.label
            if getattr(self.task, "validated", False):
                # The semantic view compares request fields exactly, including
                # the qualified spelling used by native replay.
                name = self.db.execute(
                    "SELECT format('%%I.%%I', %s::text, %s::text)", (r.schema, r.name)
                ).fetchone()[0]
            self.relation_names[r] = name
            if r.point_key is None:
                self.graph.register(name)
            else:
                self.graph.call_exact("register_point", relation=name, point_key=r.point_key)

    def _read_branch(self, index, source, predicates):
        q, m = f"q{index}", f"m{index}"
        self.calls.check()
        before = now()
        observed = self.graph.call_exact("read_model_input", model_event=m,
            read=dict(event=q, relation=self.relation_names[source], filter={},
                      predicates=predicates, controls=[], bindings=[]))
        self.trace.setdefault("input_windows", []).append([before, now()])
        self.events[q] = observed["node"]
        return observed

    def _record_branch(self, index, dest, job_id, observed, model):
        m, w, own = f"m{index}", f"w{index}", f"own{index}"
        self.calls.check()
        result = self.graph.record_branch(observed, m, model, "select first",
            write=dict(event=w, relation=self.relation_names[dest], values={"job_id": job_id}),
            own=dict(event=own, relation=self.relation_names[dest], filter={"job_id": job_id},
                     predicates=[], controls=[], bindings=[]),
            key="id", column="item_id")
        self.events.update({m: result["model"]["node"], w: result["write"]["node"], own: result["own"]["node"]})

    def independent_branch(self, index, source, dest, job_id, predicates):
        if not dest.write:
            raise Stop("UNDECLARED_WRITE")
        observed = self._read_branch(index, source, predicates)
        event = f"m{index}"
        def model(context):
            if not self.replay:
                return self.calls.model(event, context)
            return self._select(event, source, observed, context, self.calls)
        self._record_branch(index, dest, job_id, observed, model)

    def retry_independent_branches(self, branches, job_id, predicates):
        """Overlap pure model callbacks. The graph and database stay on this thread."""
        pending = []
        with ThreadPoolExecutor(max_workers=2) as pool:
            try:
                for index, source, dest in branches:
                    if not dest.write:
                        raise Stop("UNDECLARED_WRITE")
                    observed = self._read_branch(index, source, predicates)
                    event = f"m{index}"
                    view = dict(context="select first", controls=[], inputs=[
                        dict(node=observed["node"], value=observed["value"]) for _ in range(2)])
                    trace = dict(calls=[])
                    calls = Calls(trace, self.calls.deadline, self.calls.delay["model"],
                                  fault=self.calls.fault, provider=self.calls.provider)
                    future = pool.submit(self._select, event, source, observed, view, calls)
                    pending.append((index, dest, observed, trace, future))
                for index, dest, observed, _, future in pending:
                    output = future.result()
                    self._record_branch(index, dest, job_id, observed, lambda _: output)
            finally:
                # The executor joins before the parent consumes the callback traces.
                pool.shutdown(wait=True, cancel_futures=True)
                for _, _, _, trace, _ in pending:
                    self.trace["calls"].extend(trace["calls"])
                    self.trace.setdefault("choice_decisions", []).extend(trace.get("choice_decisions", []))

    def _select(self, event, source, observed, context, calls):
        """Reuse a pure choice only after reading the new graph's actual input."""
        calls.check()
        start = now()
        rows = observed["value"]
        old = self.previous_choices.get(event)
        decision = "initial" if old is None else "recompute"
        output = None
        if not rows:
            raise Stop("NO_SOLUTION")
        # Both policies rebuild all SQL evidence. Compare the observed cost of
        # this model with the per-choice check, not the cost of a full graph.
        encoded = dumps(rows)
        if old and old["source"] == source:
            if old["model_ms"] <= old["check_ms"]:
                decision = "cheap_restart"
            elif encoded == old["rows"]:
                decision = "exact"
                output = old["output"]
            elif (self.replay == "adaptive" and len(rows) == 1 and rows[0]["n"] >= 0
                  and rows[0]["id"] == old["output"]["id"]):
                decision = "guard"
                output = old["output"]
        check_ms = ms(start)
        if output is None:
            output = calls.model(event, context)
            model_ms = calls.trace["calls"][-1]["ms"]
        else:
            model_ms = old["model_ms"]
        self.recorded_choices[event] = dict(source=source, output=dict(output), rows=encoded,
                                             model_ms=model_ms, check_ms=check_ms,
                                             graph=self.graph.transaction_id, node=observed["node"])
        calls.trace.setdefault("choice_decisions", []).append(dict(
            event=event, decision=decision, check_ms=check_ms, model_ms=model_ms,
            prior_check_ms=old["check_ms"] if old else None, selected_id=output["id"],
            source_graph=old["graph"] if old else None, source_node=old["node"] if old else None,
            observed_node=observed["node"], row_count=len(rows)))
        return output

    def read(self, event, relation, *, filter=None, predicates=(), controls=(), bindings=()):
        self.calls.check()
        guard = getattr(self.task, "set_guards", {}).get(event) if self.semantic else None
        self.events[event] = self.graph.call_exact("read", event=event, relation=self.relation_names[relation],
            **({"set_guard": guard} if guard else {}),
            filter=filter or {}, predicates=predicates, controls=controls, bindings=bindings,
            **({"ordering_controls": True} if controls else {}))["node"]
        if self.auto_repair and isinstance(guard, dict) and guard.get("consumer"):
            self.guard_roots[self.events[event]] = guard["consumer"]
        return self.events[event]

    def invoke(self, event, context, *, inputs=(), controls=()):
        def decide(view):
            if not self.choice_contract:
                return self.calls.model(event, view)
            self.calls.check()
            old = self.previous_choices.get(event)
            start = now()
            valid = old and self.choice_contract(event, view, old["output"])
            check_ms = ms(start)
            if valid and old["model_ms"] > check_ms:
                output, model_ms = old["output"], old["model_ms"]
                decision = "guard"
            else:
                output = self.calls.model(event, view)
                model_ms = self.trace["calls"][-1]["ms"]
                decision = "initial" if not old else "recompute" if not valid else "cheap_restart"
            self.recorded_choices[event] = dict(output=dict(output), model_ms=model_ms,
                                                 graph=self.graph.transaction_id)
            self.trace.setdefault("choice_decisions", []).append(dict(
                event=event, decision=decision, model_ms=model_ms, check_ms=check_ms,
                source_graph=old["graph"] if old else None))
            return output

        self.events[event] = self.graph.invoke_llm(event, decide, context, inputs=inputs, controls=controls)
        if self.auto_repair:
            self.model_inputs[self.events[event]] = tuple(inputs)
        return self.events[event]

    def restart_on_refresh(self, result):
        """Estimate lost work on a rolled-back first certification, never authorize writes."""
        cert = result.get("final_read_certificate") or {}
        changed = {r["sql_id"] for r in cert.get("per_sql", ())
                   if r.get("query_result_equal") is False}
        changed.difference_update(cert.get("covered_sql", ()))
        # A shared read may have independently protected consumers. Only seed
        # propagation for a single guarded consumer with no alternate input.
        affected = set()
        for read in changed.intersection(self.guard_roots):
            target = self.events.get(self.guard_roots[read])
            if self.model_inputs.get(target) == (read,):
                affected.add(target)
        # Insertion order is topological. Multiple inputs or reuse contracts
        # may absorb an upstream change, so leave those to native repair.
        for node, parents in self.model_inputs.items():
            if len(parents) == 1 and parents[0] in affected:
                affected.add(node)
        restart = (bool(affected) and len(affected) == len(self.model_inputs)
                   and not self.trace["initial_plan"]["reuse"]["contracts"]
                   and not self.trace["initial_plan"]["svn"]["rules"]
                   and self.remaining > 1)
        self.trace["routing"] = dict(models=len(self.model_inputs), affected=len(affected),
                                     action="restart" if restart else "repair")
        return restart

    def insert(self, event, relation, values, *, bindings=(), controls=()):
        if not relation.write:
            raise Stop("UNDECLARED_WRITE")
        self.events[event] = self.graph.call_exact("stage_insert", event=event, relation=self.relation_names[relation],
            **({"append_only": True} if self.semantic and getattr(self.task, "append_only", False) else {}),
            values=values, bindings=bindings, controls=controls,
            **({"ordering_controls": True} if controls else {}))["node"]
        return self.events[event]

    def freeze(self, *, sealed=False):
        g = self.graph
        if not sealed:
            g.seal()
        if self.semantic and hasattr(self.task, "targets"):
            return self.freeze_branches()
        opts = {}
        workflow = getattr(self.task, "semantic_workflow", None)
        description = workflow.description if workflow else TASK
        read_events = workflow.read_events if workflow else ("Q1", "Q2")
        providers = workflow.providers if workflow else (("C1", "pruning", pruning), ("C2", "svn", guards),
                                                         ("C3", "reuse", candidate_contract))
        for component, name, provider in providers:
            if component in self.components:
                opts[name] = self.calls.plan(name, provider)
        if opts:
            opts["plan_origin"] = "stub"
        g.init_effective_sets()
        rules = dict(version=1, rules=[])
        contracts = dict(version=1, contracts=[])
        if "pruning" in opts:
            rules = loads(opts["pruning"](dict(g.call_exact("get_pruning_context"), task=description)))
        g.call_exact("apply_pruning_plan", plan=rules)
        internal = [self.events[k] for k in read_events] if "C1" in self.components else []
        g.build_core_graph(internal)
        if self.diagnose:
            self.trace["effective_reads"] = g.effective_read_set()
        svn = dict(version=1, rules=[])
        if "svn" in opts:
            context = dict(g.call_exact("get_semantic_context"), task=description)
            svn = loads(opts["svn"](context))
        g.call_exact("install_semantic_nodes", plan=svn)
        g.build_semantic_graph()
        if "reuse" in opts:
            if "svn" not in opts:
                context = dict(g.call_exact("get_semantic_context"), task=description)
            edges = [e for name in ("L1", "L2") for e in g.call_exact("incoming", node=self.events[name])]
            contracts = opts["reuse"](dict(context, input_edges=edges))
        g.call_exact("install_reuse_plan", plan=contracts)
        self.trace["initial_plan"] = dict(internal=internal, pruning=rules, svn=svn, reuse=contracts)
        self.tx = LogicalTransaction.adopt(g, task=description, max_repairs=max(1, self.remaining))
        self.trace["transaction_id"] = self.tx.id
        return opts

    def freeze_branches(self):
        templates = getattr(self.task, "templates", None)
        if (templates is not None and self.execution == "fast" and self.task.nonnegative
                and self.task.point_results and not (self.task.connected or self.task.shared_budget
                                                      or self.task.separate_results)):
            key = ("branch-nonnegative-v1", "select first", self.task.workflow, self.task.schema,
                   self.task.targets, self.db.info.dbname, self.db.info.user)
            with templates.acquire(key, self.trace) as plans:
                self.calls.check()
                return self._capture_branches(plans)
        return self._capture_branches()

    def _capture_branches(self, plans=None):
        from branchlab.semantic_plans import capture_initial_plans, protocol
        from functools import partial
        names = ("pruning", "svn", "reuse")
        nonnegative = getattr(self.task, "nonnegative", False)

        generate = partial(branch_plans, nonnegative=nonnegative)
        opts = {name: self.calls.plan(name, generate) for name in names}
        if self.execution == "fast" and nonnegative and not (self.task.connected or self.task.shared_budget):
            from ..branch_templates import reuse_template
            opts = {name: reuse_template(name, provider, self.trace, plans[name] if plans else None)
                    for name, provider in opts.items()}
        opts.update(plan_protocol={name: protocol("branch-nonnegative-v1" if nonnegative else "branch-select-v1",
                                   independent=not (self.task.connected or self.task.shared_budget))
                                   for name in names}, plan_origin="stub")
        task = dict(select="first visible option", ordered=self.task.connected, shared_budget=self.task.shared_budget)
        self.trace["initial_plan"] = capture_initial_plans(self.graph, task=task, internal_sql_ids=[
            self.events[f"q{i}"] for i in range(self.task.targets)], **opts)
        self.tx = LogicalTransaction.adopt(self.graph, task=task, max_repairs=max(1, self.remaining))
        self.trace["transaction_id"] = self.tx.id
        return opts

    def finish(self):
        probes = []
        if self.lazy:
            start = now()
            self.graph.seal()
            self.trace["seal_ms"] = ms(start)
            self.calls.check()
            start = now()
            physical = commit_physical(self.graph)
            probes.append(physical)
            self.trace["physical_ms"] = ms(start)
            self.trace["physical_status"] = physical["status"]
            if physical["status"] != "REFRESH_REQUIRED" or self.restart_only:
                if "transaction_id" in physical:
                    self.trace["transaction_id"] = physical["transaction_id"]
                    self.tx = LogicalTransaction(self.db, physical["transaction_id"])
                self.trace.update(initial_plan_ms=0, rounds=[], validation_attempts=0)
                return self._record_final(physical["status"], probes, start)
        start = now()
        opts = self.freeze(sealed=self.lazy)
        self.trace["initial_plan_ms"] = ms(start)
        self.calls.check()
        start = now()
        if self.components & {"C3", "repair"}:
            def after_finish(_):
                self.calls.check()
                if self.remaining == 0:
                    raise Stop("REPAIR_LIMIT")

            fast = self.execution == "fast" or getattr(getattr(self.task, "semantic_workflow", None),
                                                       "batch_repair", False)
            outcome = repair_to_commit(self.tx, self.calls.model, mode="semantic_commit",
                restart_on_refresh=self.restart_on_refresh if self.auto_repair else None,
                certify_first=self.execution not in ("baseline", "post_activation"),
                certify_after_activation=self.execution == "post_activation", batch_steps=fast,
                observation_mode="incremental", sql_replay="frame" if fast else "full", graph_materialization="batch",
                plan_update="validated" if getattr(self.task, "validated", False) else "full",
                after_finish=after_finish, after_activate=self.activated,
                before_final=lambda _: self.calls.check(), **opts)
            rounds = [r for p in outcome["preparations"] for r in p["rounds"]]
            finals = outcome["final_attempts"]
            self.trace["rounds"] = [dict(status=r.get("observation", {}).get("status"),
                rr_ms=r.get("rr_through_finish_ms"), api=r["api_calls"], actual=r["graph_materialization"],
                plans=r["plan_update_stats"], decisions=[(s["event"], s["decision"])
                for s in r.get("finish", {}).get("steps", [])]) for r in rounds]
            if self.diagnose:
                for summary, round_result in zip(self.trace["rounds"], rounds):
                    summary.update(observation=round_result.get("observation"),
                                   model_calls=round_result["model_calls"],
                                   plan_calls=round_result["plan_calls"], total_ms=round_result.get("total_ms"))
            self.trace["local_repairs"] = sum("finish" in r for r in rounds)
            self.trace["validation_attempts"] = len(rounds)
            self.trace["reason"] = next((p.get("error") for p in outcome["preparations"] if p.get("error")), None)
            status = outcome["status"]
        else:
            finals = [commit_once(self.tx, mode="semantic_commit" if self.components else "strict_version")]
            status = finals[0]["status"]
        return self._record_final(status, probes + finals, start)

    def _record_final(self, status, finals, start):
        self.trace.update(finish_ms=ms(start), final_attempts=len(finals),
                          certificates=[dict(status=f["status"], timings=f.get("timings"),
                                             physical_commit_ms=f.get("physical_commit_ms")) for f in finals])
        if finals:
            if self.diagnose:
                for item, final in zip(self.trace["certificates"], finals):
                    item["evidence"] = final.get("final_read_certificate", final.get("certificate"))
            final = finals[-1]
            self.trace.update(sqlstate=final.get("sqlstate"), commit_ms=final.get("physical_commit_ms"),
                              receipt=final.get("digest"), publication=final.get("publication"))
            self.trace["reason"] = final.get("error") or self.trace.get("reason")
        return self.trace.get("callback_error", status)

    def cancel(self):
        if self.tx:
            self.tx.call("cancel_transaction", expected_generation=self.tx.get()["generation"])
        elif self.graph:
            self.graph.release()
