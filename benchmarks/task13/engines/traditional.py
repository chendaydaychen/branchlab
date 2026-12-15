"""Shared typed SQL and physical commit boundary. No extension calls."""
from decimal import Decimal
from dataclasses import dataclass
from uuid import uuid4

import psycopg
from psycopg import sql

from branchlab.exact_json import dumps, loads
from ..workloads import Stop, ms, now


@dataclass(frozen=True)
class Identity:
    oid: int
    filenode: int
    pk: tuple
    columns: tuple


def describe(db, rel):
    row = db.execute("""
        SELECT c.oid,pg_relation_filenode(c.oid),
          ARRAY(SELECT a.attname FROM unnest(i.indkey) WITH ORDINALITY k(num,pos)
                JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum=k.num WHERE pos<=i.indnkeyatts ORDER BY pos),
          (SELECT jsonb_agg(jsonb_build_array(attname,atttypid::int,atttypmod,attnotnull,attcollation::int)
                         ORDER BY attnum)::text FROM pg_attribute WHERE attrelid=c.oid AND attnum>0 AND NOT attisdropped)
        FROM pg_class c JOIN pg_index i ON i.indrelid=c.oid AND i.indisprimary
        JOIN pg_class ix ON ix.oid=i.indexrelid JOIN pg_am am ON am.oid=ix.relam
        WHERE c.oid=to_regclass(%s) AND c.relkind='r' AND c.relpersistence='p'
          AND NOT (c.relrowsecurity OR c.relispartition OR c.relhasrules)
          AND i.indisvalid AND i.indisready AND i.indimmediate AND am.amname='btree'
          AND NOT EXISTS(SELECT FROM pg_inherits WHERE c.oid IN (inhparent,inhrelid))
          AND NOT EXISTS(SELECT FROM pg_trigger WHERE tgrelid=c.oid AND NOT tgisinternal)
          AND NOT EXISTS(SELECT FROM unnest(i.indclass) op JOIN pg_opclass o ON op=o.oid
                         WHERE NOT o.opcdefault OR o.opcnamespace<>'pg_catalog'::regnamespace)
          AND NOT EXISTS(SELECT FROM pg_index WHERE indrelid=c.oid AND
              (indexprs IS NOT NULL OR indpred IS NOT NULL OR indisexclusion OR indisunique AND NOT indisprimary))
          AND NOT EXISTS(SELECT FROM pg_constraint WHERE conrelid=c.oid AND contype<>'p' OR confrelid=c.oid)
          AND NOT EXISTS(SELECT FROM pg_attribute a LEFT JOIN pg_collation co ON co.oid=a.attcollation
              WHERE attrelid=c.oid AND attnum>0 AND NOT attisdropped AND
              (atthasdef OR attgenerated<>'' OR attidentity<>'' OR NOT co.collisdeterministic
               OR atttypid NOT IN (20,21,23,1700,16,25,1043)))
          AND has_table_privilege(c.oid,'SELECT') AND (NOT %s OR has_table_privilege(c.oid,'INSERT'))
    """, (rel.label, rel.write)).fetchone()
    if not row:
        raise Stop("UNSUPPORTED", "relation, type, key, or permissions unsupported")
    return Identity(row[0], row[1], tuple(row[2]), tuple(map(tuple, loads(row[3]))))


def validate_types(identity, row):
    if set(row) != {c[0] for c in identity.columns}:
        raise Stop("INVALID_ROW", "exact column set required")
    for name, oid, _, required, _ in identity.columns:
        value = row[name]
        allowed = (int, Decimal) if oid in (20, 21, 23, 1700) else (bool,) if oid == 16 else (str,)
        if value is None and not required:
            continue
        if type(value) not in allowed or isinstance(value, Decimal) and not value.is_finite():
            raise Stop("INVALID_ROW", "incorrect type, null or nonfinite value")


def normalize(db, rel, identity, row):
    validate_types(identity, row)
    raw = db.execute(sql.SQL("SELECT to_jsonb(x)::text FROM jsonb_populate_record(NULL::{},%s::jsonb) x")
                     .format(rel.ident), (dumps(row),)).fetchone()[0]
    typed = loads(raw)
    validate_types(identity, typed)
    return raw, tuple(typed[k] for k in identity.pk)


TOKEN = sql.SQL("pg_relation_filenode(tableoid)::text||':'||xmin::text||':'||ctid::text")


def base_sql(rel, identity):
    where = sql.SQL("")
    if rel.point_key is not None:
        where = sql.SQL(" WHERE t.{}={}").format(sql.Identifier(identity.pk[0]), sql.Literal(rel.point_key))
    return sql.SQL("SELECT to_jsonb(t) val, {} token, NULL::text producer FROM ONLY {} t{} LIMIT 10001").format(
        TOKEN, rel.ident, where)


def observe(db, rel, identity, params, prior=(), frame=None):
    """PG evaluates both initial and reconstructed logical ranges, including private rows."""
    ops = {"eq": "=", "le": "<=", "lt": "<", "ge": ">=", "gt": ">"}
    columns = {c[0] for c in identity.columns}
    conditions = [sql.SQL("val @> %s::jsonb")]
    args = [dumps(params["filter"])]
    for p in params["predicates"]:
        if p["op"] not in ops or p["column"] not in columns or type(p["value"]) not in (int, Decimal):
            raise Stop("INVALID_PREDICATE")
        conditions.append(sql.SQL("(jsonb_typeof(val->%s::text)='number' AND val->%s::text {} %s::jsonb)")
                          .format(sql.SQL(ops[p["op"]])))
        args.extend([p["column"], p["column"], dumps(p["value"])])
    source = base_sql(rel, identity) if frame is None else sql.SQL(
        "SELECT val,token,NULL::text producer FROM jsonb_to_recordset(%s::jsonb) x(val jsonb,token text)")
    query = sql.SQL("""
        WITH ext AS ({}), visible AS (
            SELECT * FROM ext UNION ALL SELECT val,NULL,producer
            FROM jsonb_to_recordset(%s::jsonb) x(val jsonb,producer text))
        SELECT (SELECT jsonb_object_agg(k,val->k) FROM unnest(%s::text[]) k)::text AS pk,
               val::text,token,producer,{} FROM visible
        ORDER BY (SELECT jsonb_object_agg(k,val->k) FROM unnest(%s::text[]) k)
    """).format(source, sql.SQL(" AND ").join(conditions))
    pk = list(identity.pk)
    values = ([] if frame is None else [frame]) + [dumps(prior), pk, *args, pk]
    rows = db.execute(query, values).fetchall()
    if len(rows) > 10000:
        raise Stop("CAPACITY", "visible rows exceed 10000")
    seen, result = set(), []
    for key, raw, token, producer, match in rows:
        row = loads(raw)
        validate_types(identity, row)
        k = tuple(row[c] for c in identity.pk)
        if k in seen:
            raise Stop("WRITE_BLOCKED", "own/external key collision")
        seen.add(k)
        if match:
            result.append(row)
    return rows, seen, result


class Traditional:
    defer_point_insert = False
    locked_execution = False

    def __init__(self, db, task, calls, trace, *, logical_id, **_):
        self.db, self.task, self.calls, self.trace = db, task, calls, trace
        self.logical_id = logical_id
        self.identities, self.values, self.writes = {}, {}, []
        self.acquired = None
        self.receipts = sql.Identifier(task.schema, "receipts")

    def begin(self):
        if not self.db.autocommit or self.db.info.transaction_status.name != "IDLE":
            raise Stop("INVALID_CONNECTION")
        if not 1 <= len(self.task.relations) <= 128:
            raise Stop("CAPACITY")
        self.identities = {r: describe(self.db, r) for r in self.task.relations}
        for relation, identity in self.identities.items():
            if relation.point_key is not None and (
                not relation.write or type(relation.point_key) is not int
                or not -(2**31) <= relation.point_key < 2**31 or len(identity.pk) != 1
                or (identity.pk[0], 23) not in [(c[0], c[1]) for c in identity.columns]
            ):
                raise Stop("UNSUPPORTED", "point registration requires a single int4 primary key")
        if len({i.oid for i in self.identities.values()}) != len(self.task.relations):
            raise Stop("UNSUPPORTED", "declare each relation once with strongest mode")
        self.trace["relations"] = {r.name: vars(i) for r, i in self.identities.items()}
        if self.locked_execution:
            self.lock()

    def lock(self):
        self.calls.check()
        db = self.db
        db.execute("BEGIN ISOLATION LEVEL READ COMMITTED READ WRITE")
        db.execute("SET LOCAL synchronous_commit=on")
        self.trace["locks"] = []
        first = now()
        for rel, identity in sorted(self.identities.items(), key=lambda pair: pair[1].oid):
            mode = "SHARE ROW EXCLUSIVE" if rel.write else "SHARE"
            if self.defer_point_insert and rel.point_key is not None:
                # Insert-only destination. Keep the schema stable and let the
                # unique index arbitrate concurrent inserts at publication.
                mode = "ACCESS SHARE"
            self.trace["locks"].append((identity.oid, mode))
            try:
                db.execute(sql.SQL("LOCK TABLE ONLY {} IN {} MODE").format(rel.ident, sql.SQL(mode)))
            finally:
                self.trace["lock_wait_ms"] = ms(first)
        self.acquired = now()
        for rel, original in self.identities.items():
            if describe(db, rel) != original:
                raise Stop("SCHEMA_CHANGED")

    def invoke(self, event, context, *, inputs=(), controls=()):
        def refs(nodes):
            return [dict(node=n, value=self.values[n]) for n in nodes]
        self.values[event] = self.calls.model(event, dict(context=context, inputs=refs(inputs), controls=refs(controls)))
        return event

    def resolve(self, values, bindings):
        result = dict(values)
        for b in bindings:
            if b["column"] in result:
                raise Stop("INVALID_BINDING")
            result[b["column"]] = self.values[b["node"]][b["key"]]
        return result

    def capture(self, event, rel, params, controls, bindings):
        self.calls.check()
        if rel not in self.identities or event in self.values:
            raise Stop("INVALID_ACCESS")
        if rel.point_key is not None:
            request = params.get("values", params["filter"])
            if request.get(self.identities[rel].pk[0]) != rel.point_key:
                raise Stop("INVALID_ACCESS", "operation requires the registered complete point key")
        prior = [dict(val=loads(w["raw"]), producer=w["intent"]) for w in self.writes
                 if w["relation"] == rel.name] if not self.locked_execution else []
        rows, keys, result = observe(self.db, rel, self.identities[rel], params, prior)
        self.trace["reads"].append(dict(event=event, relation=rel.name, parameters=params, controls=controls,
                                        bindings=bindings, prior=prior, rows=rows))
        return keys, result

    def read(self, event, relation, *, filter=None, predicates=(), controls=(), bindings=()):
        if self.defer_point_insert and relation.point_key is not None:
            raise Stop("INVALID_ACCESS", "deferred destination must be insert-only")
        params = dict(filter=self.resolve(filter or {}, bindings), predicates=predicates)
        _, self.values[event] = self.capture(event, relation, params, controls, bindings)
        return event

    def publish(self, rel, raw):
        if self.calls.fault == "insert2" and len(self.trace["publication"]) == 1:
            self.db.execute("SELECT 1/0")
        row, token = self.db.execute(sql.SQL(
            "INSERT INTO {} AS t SELECT * FROM jsonb_populate_record(NULL::{},%s::jsonb) "
            "RETURNING to_jsonb(t)::text,{}").format(rel.ident, rel.ident, TOKEN), (raw,)).fetchone()
        if row != raw:
            raise Stop("WRITE_MISMATCH")
        self.trace["publication"].append(dict(relation=rel.name, row=row, token=token))

    def insert(self, event, relation, values, *, bindings=(), controls=()):
        if relation not in self.identities or not relation.write:
            raise Stop("UNDECLARED_WRITE")
        row = self.resolve(values, bindings)
        keys, _ = self.capture(event, relation, dict(filter={}, predicates=[], values=row), controls, bindings)
        raw, key = normalize(self.db, relation, self.identities[relation], row)
        if relation.point_key is not None and key != (relation.point_key,):
            raise Stop("INVALID_ACCESS", "normalized key differs from the declared point key")
        if key in keys:
            raise Stop("WRITE_BLOCKED")
        self.writes.append(dict(event=event, relation=relation.name, ordinal=len(self.writes),
                                intent=str(uuid4()), raw=raw, key=key))
        self.trace["intents"] = self.writes
        if self.locked_execution:
            self.publish(relation, raw)
        self.values[event] = [loads(raw)]
        return event

    def commit(self):
        self.calls.check()
        payload = dumps(self.trace["publication"])
        self.db.execute(sql.SQL("INSERT INTO {} VALUES(%s,%s,%s::jsonb)").format(self.receipts),
                        (self.logical_id, self.trace["attempt"], payload))
        if self.calls.fault == "receipt":
            self.db.execute("SELECT 1/0")
        start = now()
        try:
            self.db.execute("COMMIT")
        except psycopg.Error as exc:
            if not exc.sqlstate or exc.sqlstate.startswith("08") or self.db.closed:
                raise Stop("COMMIT_OUTCOME_UNKNOWN") from exc
            raise
        self.trace.update(commit_ms=ms(start), lock_hold_ms=ms(self.acquired), committed_ns=now())
        self.acquired = None
        start = now()
        try:
            if self.calls.fault == "lost_ack":
                raise Stop("COMMIT_OUTCOME_UNKNOWN")
            ack = self.db.execute(sql.SQL("SELECT attempt,writes::text FROM {} WHERE logical_id=%s")
                                  .format(self.receipts), (self.logical_id,)).fetchone()
            if not ack or ack[0] != self.trace["attempt"] or loads(ack[1]) != self.trace["publication"]:
                raise Stop("COMMIT_CONFIRMED_RECEIPT_UNAVAILABLE")
            self.trace["receipt"] = self.logical_id
        except psycopg.Error as exc:
            raise Stop("COMMIT_CONFIRMED_RECEIPT_UNAVAILABLE") from exc
        finally:
            self.trace["receipt_ms"] = ms(start)
        return "COMMITTED"

    def cancel(self):
        if not self.db.closed and self.db.info.transaction_status.name != "IDLE":
            self.db.execute("ROLLBACK")
        if self.acquired:
            self.trace["lock_hold_ms"] = ms(self.acquired)
            self.acquired = None
