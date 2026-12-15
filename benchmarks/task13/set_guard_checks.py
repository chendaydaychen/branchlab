"""Post-freeze mutations against the native final certificate on a disposable DB."""
from uuid import uuid4

from branchlab.final_commit import commit_once
from .engines.branchlab import BranchLab
from .shared_capacity import Reservation, connections
from .workloads import Calls, now


def check(db, name, terms, mutation, expected, *, initial=True, extra=False, mode="semantic_commit"):
    schema = "guard_" + uuid4().hex
    db.execute(f"CREATE SCHEMA {schema}")
    db.execute(f"CREATE TABLE {schema}.claims(id int PRIMARY KEY, units int)")
    db.execute(f"CREATE TABLE {schema}.allocations(id int PRIMARY KEY, supply int)")
    db.execute(f"CREATE TABLE {schema}.payments(id int PRIMARY KEY, cents int)")
    if initial:
        db.execute(f"INSERT INTO {schema}.claims VALUES(1,1)")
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
    elif name != "collision" and stored:
        raise AssertionError(name)
    print(name, expected)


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


if __name__ == "__main__":
    main()
