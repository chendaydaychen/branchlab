"""Independent full-read, strict-version OCC. No graph or plan metadata."""
from psycopg import sql

from branchlab.exact_json import loads
from ..workloads import Stop, ms, now
from .traditional import Traditional, base_sql, normalize, observe


class OCC(Traditional):
    def read_changed(self, read, rows):
        return rows != read["rows"]

    def frames(self):
        # Exactly one fresh statement after all locks. Empty frames are explicit.
        queries = [sql.SQL("SELECT {} AS rel,coalesce(jsonb_agg(to_jsonb(f)-'producer'),'[]')::text,"
                           "count(*),pg_current_snapshot()::text FROM ({}) f").format(
                               sql.Literal(r.name), base_sql(r, identity)) for r, identity in self.identities.items()]
        frames = {}
        for name, payload, count, snapshot in self.db.execute(sql.SQL(" UNION ALL ").join(queries)):
            if count > 10000 or len(payload.encode()) > 64 * 1024**2:
                raise Stop("CAPACITY")
            frames[name] = payload
            self.trace["locked_snapshot"] = snapshot
        self.trace["frame_bytes"] = sum(len(x.encode()) for x in frames.values())
        return frames

    def certify(self):
        by_name = {r.name: r for r in self.identities}
        if len(by_name) != len(self.identities):
            raise Stop("UNSUPPORTED", "ambiguous relation names")
        frames = self.frames()
        prior = {name: [] for name in frames}
        destinations = set()
        for w in self.writes:
            key = (w["relation"], w["key"])
            if key in destinations:
                raise Stop("WRITE_BLOCKED")
            destinations.add(key)
        for name, payload in frames.items():
            rel = by_name[name]
            if rel.write:
                for row in loads(payload):
                    key = tuple(row["val"][k] for k in self.identities[rel].pk)
                    if (name, key) in destinations:
                        raise Stop("WRITE_BLOCKED")
        ordinal = 0
        for read in self.trace["reads"]:
            name = read["relation"]
            rel = by_name[name]
            if read["prior"] != prior[name]:
                raise Stop("INVALID_PREFIX")
            rows, _, _ = observe(self.db, rel, self.identities[rel], read["parameters"],
                                 prior[name], frames[name])
            # Exact PG JSONB text includes numeric scale. The tuple sequence also
            # contains every nonmember, real version, own identity and match bit.
            if self.read_changed(read, rows):
                self.trace["conflict_event"] = read["event"]
                raise Stop("READ_CONFLICT")
            if "values" in read["parameters"]:
                w = self.writes[ordinal]
                raw, key = normalize(self.db, rel, self.identities[rel], read["parameters"]["values"])
                if (ordinal, read["event"], name, raw, key) != (
                        w["ordinal"], w["event"], w["relation"], w["raw"], w["key"]):
                    raise Stop("INVALID_INTENT")
                prior[name].append(dict(val=loads(raw), producer=w["intent"]))
                ordinal += 1
        if ordinal != len(self.writes):
            raise Stop("INVALID_INTENT")
        return by_name

    def finish(self):
        self.trace.update(final_attempts=1, validation_attempts=1)
        self.lock()
        start = now()
        try:
            if self.calls.fault == "validation":
                raise Stop("VALIDATION_FAILED")
            validated = self.certify()
        finally:
            self.trace["validation_ms"] = ms(start)
        for w in self.writes:
            self.publish(validated[w["relation"]], w["raw"])
        return self.commit()


class PredicateOCC(OCC):
    """Experimental fixed-basket ledger contract under the same OCC commit locks."""

    def certify(self):
        if not self.task.valid_reservation(self.db, self.values):
            raise Stop("READ_CONFLICT")
        # All inserts use disjoint per-agent primary keys; PostgreSQL enforces uniqueness.
        return {r.name: r for r in self.identities}
