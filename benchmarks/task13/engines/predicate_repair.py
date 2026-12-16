"""MV3C-style predicate repair for deterministic staged benchmark workflows."""
from .occ import OCC
from ..workloads import Stop


def members(rows):
    # Include the external version as well as key and exact value. Private
    # producer UUIDs change on replay, so identify those rows by key and value.
    return [(key, raw, token) for key, raw, token, _, match in rows if match]


class PredicateRepair(OCC):
    def __init__(self, *args, remaining, **kwargs):
        super().__init__(*args, **kwargs)
        self.remaining = remaining
        self.previous = {}
        self.history = {}
        self.invalid = set()

    def read_changed(self, read, rows):
        # OCC.certify checks the unique insert key separately under lock.
        return "values" not in read["parameters"] and members(read["rows"]) != members(rows)

    def remember(self, event, signature, parents):
        if event in self.history:
            raise Stop("INVALID_ACCESS")
        self.history[event] = signature
        if self.previous.get(event) != signature or self.invalid.intersection(parents):
            self.invalid.add(event)

    def read(self, event, relation, **kwargs):
        result = super().read(event, relation, **kwargs)
        read = self.trace["reads"][-1]
        parents = [b["node"] for b in read["bindings"]] + list(read["controls"])
        parents.extend(w["event"] for w in self.writes if w["relation"] == relation.name)
        self.remember(event, ("read", relation, read["parameters"], members(read["rows"])), parents)
        return result

    def insert(self, event, relation, values, *, bindings=(), controls=()):
        result = super().insert(event, relation, values, bindings=bindings, controls=controls)
        parents = [b["node"] for b in bindings] + list(controls)
        self.remember(event, ("insert", relation, self.writes[-1]["raw"]), parents)
        return result

    def invoke(self, event, context, *, inputs=(), controls=()):
        self.remember(event, ("model", context, tuple(inputs), tuple(controls)), [*inputs, *controls])
        if event in self.invalid:
            return super().invoke(event, context, inputs=inputs, controls=controls)
        self.calls.check()
        self.values[event] = self.old_values[event]
        self.trace["predicate_repairs"][-1]["retained"].append(event)
        return event

    def finish(self):
        repairs = self.trace.setdefault("predicate_repairs", [])
        while True:
            try:
                status = super().finish()
                self.trace.update(final_attempts=len(repairs)+1, validation_attempts=len(repairs)+1)
                return status
            except Stop as exc:
                if exc.status != "READ_CONFLICT":
                    raise
            self.cancel()
            if len(repairs) >= self.remaining:
                raise Stop("REPAIR_LIMIT")
            repairs.append(dict(conflict=self.trace.pop("conflict_event"), retained=[]))
            self.trace["local_repairs"] = len(repairs)
            self.previous, self.old_values = self.history, self.values
            self.history, self.values, self.invalid = {}, {}, set()
            self.writes.clear()
            self.trace.update(reads=[], intents=[])
            # Rebuild SQL evidence and staged writes outside the lock. Dirty
            # ancestors invalidate descendants even if the new output matches.
            self.task.execute(self, lambda event: None)
