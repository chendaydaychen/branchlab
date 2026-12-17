"""Post-freeze mutations against the native final certificate on a disposable DB."""
from uuid import uuid4

from branchlab.final_commit import commit_once, repair_to_commit
from .engines.branchlab import BranchLab
from .shared_capacity import Reservation, connections
from .workloads import Calls, now


def check(db, name, terms, mutation, expected, *, initial=True, extra=False, mode="semantic_commit", rows=1):
    schema = "guard_" + uuid4().hex
    db.execute(f"CREATE SCHEMA {schema}")
    db.execute(f"CREATE TABLE {schema}.claims(id int PRIMARY KEY, units int)")
    db.execute(f"CREATE TABLE {schema}.allocations(id int PRIMARY KEY, supply int)")
    db.execute(f"CREATE TABLE {schema}.payments(id int PRIMARY KEY, cents int)")
    if initial:
        db.execute(f"INSERT INTO {schema}.claims SELECT i,1 FROM generate_series(1,%s) i", (rows,))
    task = Reservation(schema, 1, [4], 100, {1: 1})
    task.enable_set_validation()
    task.set_guards["ledger"]["choices"] = [terms]
    trace = dict(calls=[])
    calls = Calls(trace, now()+30_000_000_000, provider=lambda event, view: {"supply": 1})
    engine = BranchLab(db, task, calls, trace, semantic=True, remaining=1, activated=None)
    engine.begin()
    ledger = engine.read("ledger", task.relations[2])
    choice = engine.invoke("choose", "choose", inputs=[ledger])
    if extra:
        engine.invoke("other", "uncovered", inputs=[ledger])
    engine.insert("reserve", task.relations[0], {"id": 1},
                  bindings=[dict(node=choice, key="supply", column="supply")])
    engine.freeze()
    db.execute(mutation.format(s=schema))
    result = commit_once(engine.tx, mode=mode)
    if result["status"] != expected:
        raise AssertionError((name, result["status"], result.get("error")))
    stored = db.execute(f"SELECT * FROM {schema}.allocations").fetchall()
    if expected == "COMMITTED":
        cert = result.get("certificate") or result["final_read_certificate"]
        if stored != [(1, 1)] or not any(c["reason"] == "first_feasible" for c in cert["set_checks"]):
            raise AssertionError(name)
        if name == "cost":
            return cert["semantic_timings_ms"]["set_ms"], result["client_total_ms"]
    elif name != "collision" and stored:
        raise AssertionError(name)
    print(name, expected)


def shared_repair(db, limits, *, late=False, frame=False, auto=False):
    schema = "shared_" + uuid4().hex
    db.execute(f"CREATE SCHEMA {schema}")
    db.execute(f"CREATE TABLE {schema}.claims(id int PRIMARY KEY, units int)")
    db.execute(f"CREATE TABLE {schema}.allocations(id int PRIMARY KEY, supply int)")
    db.execute(f"CREATE TABLE {schema}.payments(id int PRIMARY KEY, cents int)")
    task = Reservation(schema, 1, [4], 100, {1: 1})
    task.enable_set_validation()
    task.set_guards["ledger"] = [
        dict(consumer=event, output="supply",
             choices=[[dict(agg="sum", where={}, column="units", op="le", limit=limit)]])
        for event, limit in limits.items()]
    invoked = []
    task.auto_repair = auto

    def decide(event, view):
        invoked.append(event)
        used = sum(row["units"] for row in view["inputs"][0]["value"])
        return {"supply": int(used <= limits[event])}

    trace = dict(calls=[], attempt=1)
    engine = BranchLab(db, task, Calls(trace, now()+30_000_000_000, provider=decide), trace,
                       semantic=True, remaining=3, activated=None)
    engine.begin()
    ledger = engine.read("ledger", task.relations[2])
    for i, event in enumerate(limits, 1):
        choice = engine.invoke(event, event, inputs=[ledger])
        engine.insert(f"write{i}", task.relations[0], {"id": i},
                      bindings=[dict(node=choice, key="supply", column="supply")])
    opts = engine.freeze()
    invoked.clear()
    db.execute(f"INSERT INTO {schema}.claims VALUES(1,2)")

    def before_final(attempt):
        if late and attempt == 1:
            db.execute(f"UPDATE {schema}.claims SET units=5")

    outcome = repair_to_commit(engine.tx, decide, mode="semantic_commit", certify_first=True,
                               restart_on_refresh=engine.restart_on_refresh if auto else None,
                               observation_mode="incremental", before_final=before_final,
                               sql_replay="frame" if frame else "full", **opts)
    expected = [event for event, limit in limits.items() if limit < 2]
    if auto and expected and trace["routing"]["action"] != "repair":
        raise AssertionError(trace["routing"])
    if late:
        expected.extend(event for event, limit in limits.items() if 2 <= limit < 5)
    stored = db.execute(f"SELECT supply FROM {schema}.allocations ORDER BY id").fetchall()
    results = [(int(limit >= (5 if late else 2)),) for limit in limits.values()]
    if outcome["status"] != "COMMITTED" or invoked != expected or stored != results:
        raise AssertionError((outcome["status"], invoked, expected, stored, results))
    if not expected:
        receipt = outcome["result"]
        cert = receipt.get("certificate") or receipt["final_read_certificate"]
        targets = {c["target"] for c in cert["set_checks"] if c["reason"] == "first_feasible"}
        if len(targets) != len(limits) or outcome["preparations"]:
            raise AssertionError("all valid consumers must certify directly")
    print("shared", limits, "late", late, "frame", frame, "recomputed", invoked, "stored", stored)


def main():
    total = dict(agg="sum", where={}, column="units", op="le", limit=3)
    count = dict(agg="count", where={}, op="le", limit=2)
    insert = "INSERT INTO {s}.claims VALUES(2,2)"
    update = "UPDATE {s}.claims SET units=2"
    delete = "DELETE FROM {s}.claims"
    retry = "REFRESH_REQUIRED"
    with connections(True) as (db, _, _):
        check(db, "empty", [total], insert, "COMMITTED", initial=False)
        check(db, "threshold", [total, count, dict(total, agg="min", op="ge", limit=1),
              dict(total, agg="max", limit=2), dict(agg="exists", where={}),
              dict(agg="not_exists", where={"id": 3})], insert, "COMMITTED")
        check(db, "update", [total], update, "COMMITTED")
        # A stable row and a changed row share the source. Distinct filters
        # must retain independent counts when the update moves between groups.
        move = "UPDATE {s}.claims SET units=2 WHERE id=1"
        check(db, "filtered_move", [dict(count, where={"units": 1}, op="ge", limit=1),
              dict(total, where={"units": 2}, limit=2)], move, "COMMITTED", rows=2)
        check(db, "filtered_overflow", [dict(total, where={"units": 2}, limit=1)],
              move, retry, rows=2)
        check(db, "stable_plus_delta", [dict(total, limit=2)], move, retry, rows=2)
        check(db, "delete", [total], delete, "COMMITTED")
        check(db, "overflow", [total], "UPDATE {s}.claims SET units=4", retry)
        check(db, "null", [total], "UPDATE {s}.claims SET units=NULL", retry)
        check(db, "missing", [dict(total, column="missing")], insert, retry)
        check(db, "wrong_history", [dict(total, op="ge", limit=2)], insert, retry)
        check(db, "empty_min", [dict(total, agg="min")], delete, retry)
        check(db, "count_change", [dict(count, limit=1)], insert, retry)
        check(db, "lost", [dict(agg="exists", where={})], delete, retry)
        check(db, "phantom", [dict(agg="not_exists", where={"id": 2})], insert, retry)
        check(db, "shared", [total], insert, retry, extra=True)
        check(db, "strict", [total], insert, retry, mode="strict_version")
        check(db, "collision", [total], "INSERT INTO {s}.allocations VALUES(1,9)", "WRITE_BLOCKED")
        shared_repair(db, {"a": 3, "b": 2})
        shared_repair(db, {"a": 3, "b": 1})
        shared_repair(db, {"a": 1, "b": 3}, frame=True)
        shared_repair(db, {"a": 1, "b": 0})
        shared_repair(db, {"a": 3, "b": 1}, late=True)
        shared_repair(db, {"a": 3, "b": 1}, auto=True)
        shared_repair(db, {"a": 1, "b": 3}, auto=True, late=True)


if __name__ == "__main__":
    main()
