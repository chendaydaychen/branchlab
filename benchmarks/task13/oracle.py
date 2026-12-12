"""Controlled schedules and independent serial-point checks on durable rows."""
from threading import Event, Thread
from time import sleep

import psycopg
from psycopg import sql

from .workloads import now, ms

# Fixed statements. Only server-quoted identifiers are interpolated.
CHANGES = {
    "SIGNAL": "UPDATE {} SET n=2",
    "V": "UPDATE {} SET price=price WHERE id='A'",
    "P": "UPDATE {} SET brand='new' WHERE id='A'",
    "G": "UPDATE {} SET price=9000 WHERE id='A'",
    "F": "UPDATE {} SET price=12000 WHERE id='A'",
    "D": "UPDATE {} SET weight=35 WHERE id='A'",
    "J": "UPDATE {} SET price=9000,memory=64,weight=35 WHERE id='A'",
    "R": "INSERT INTO {} VALUES ('0',7000,128,10,'new')",
    "DELETE": "DELETE FROM {} WHERE id='A'",
    "MOVE": "UPDATE {} SET id='C' WHERE id='A'",
    "U": "INSERT INTO {} VALUES ('off',25000,32,12,'off')",
    "W": "INSERT INTO {} VALUES (%s,'external','external')",
    "M2": "UPDATE {} SET weight=35 WHERE id='B'",
    "NONE": "UPDATE {} SET price=15000",
}


def configure(db):
    if not db.autocommit or db.info.transaction_status.name != "IDLE":
        raise ValueError("dedicated idle autocommit connection required")
    for k, v in (("lock_timeout", "3s"), ("statement_timeout", "15s"),
                 ("idle_in_transaction_session_timeout", "15s"), ("synchronous_commit", "on")):
        db.execute("SELECT set_config(%s,%s,false)", (k, v))


def witness(db, order):
    if hasattr(order, "targets"):
        return [db.execute(sql.SQL("SELECT id FROM {} ORDER BY id").format(r.ident)).fetchall()
                for r in order.relations[1:] if not r.write]
    servers, carriers, _ = order.relations
    return dict(servers=db.execute(sql.SQL("SELECT id,price,memory,weight FROM {} WHERE price<=10000 "
                                            "AND memory>=64 ORDER BY id").format(servers.ident)).fetchall(),
                carriers=db.execute(sql.SQL("SELECT id,max_weight FROM {} ORDER BY id").format(carriers.ident)).fetchall())


def check(db, order, sample, before):
    if hasattr(order, "targets"):
        rows = [db.execute(sql.SQL("TABLE {}").format(r.ident)).fetchall()
                for r in order.relations if r.write]
        sample.update(actual_business_rows=rows, witness=before,
                      writer_commit_order="agent_first" if sample["engine"] == "T-2PL" else "writer_first")
        if sample["outcome"] != "COMMITTED":
            return not any(rows)
        return all(len(output) == 1 and output[0] in source for source, output in zip(before, rows))
    rows = db.execute(sql.SQL("SELECT id,server_id,logistics_id FROM {} WHERE id=%s").format(order.relations[-1].ident),
                      (order.order_id,)).fetchall()
    sample["actual_business_rows"] = rows
    prior = sample["engine"] == "T-2PL" and any(w.get("blocked") for w in sample["writers"])
    evidence = before if prior else witness(db, order)
    sample["witness"] = evidence
    sample["writer_commit_order"] = "agent_first" if prior else ("writer_first" if sample["writers"] else None)
    if sample["outcome"] != "COMMITTED":
        if sample["outcome"].startswith("COMMIT_"):
            return None
        external = any(w["change"] == "W" and w["status"] == "COMMITTED" for w in sample["writers"])
        return rows == ([(order.order_id, "external", "external")] if external else [])
    if len(rows) != 1:
        return False
    key, choice, carrier = rows[0]
    return key == order.order_id and any(
        sid == choice and price <= 10000 and memory >= 64 and cap >= weight and cid == carrier
        for sid, price, memory, weight in evidence["servers"] for cid, cap in evidence["carriers"])


def waiting(db, pid, blocker):
    return db.execute("SELECT %s=ANY(pg_blocking_pids(%s)) AND EXISTS "
                      "(SELECT 1 FROM pg_locks WHERE pid=%s AND NOT granted)", (blocker, pid, pid)).fetchone()[0]


class Schedule:
    def __init__(self, agent, writer, order, scenario, engine, sample):
        self.agent, self.writer, self.order = agent, writer, order
        self.scenario, self.locked, self.sample = scenario, engine == "T-2PL", sample
        self.thread = None
        self.first = None

    def notify(self, event, attempt):
        n = len(self.sample["writers"])
        if self.scenario in ("N", "Z"):
            return
        if not n and event == ("Q4" if self.scenario == "W" else "Q1"):
            self.request("F" if self.scenario == "M" else self.scenario)
        elif (self.scenario == "M" and n == 1 and not self.locked and
              (event == "activated" or event == "Q1" and attempt == 2)):
            self.request("M2")

    def request(self, change):
        start = now()
        if self.first is None:
            self.first = start
        record = dict(change=change, request_ns=start, blocked=False, status="STARTED")
        self.sample["writers"].append(record)
        entered = Event()
        pid = self.writer.info.backend_pid
        self.thread = Thread(target=self._write, args=(change, record, entered))
        self.thread.start()
        if self.locked:
            if not entered.wait(3):
                raise RuntimeError("writer did not enter")
            while self.thread.is_alive() and ms(start) < 2800:
                if waiting(self.agent, pid, self.agent.info.backend_pid):
                    record.update(blocked=True, waiting_ns=now(), pid=pid, blocker=self.agent.info.backend_pid)
                    break
                sleep(.001)
            if not record["blocked"]:
                raise RuntimeError("missing actual lock wait")
        else:
            self.join()
            if record["status"] != "COMMITTED":
                raise RuntimeError("writer did not commit")
        self.sample["schedule_wait_ms"] += ms(start)

    def _write(self, change, record, entered):
        db = self.writer
        rel = self.order.relations[-1 if change == "W" else 0]
        try:
            with db.transaction():
                db.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                record["lock_requested_ns"] = now()
                entered.set()
                db.execute(sql.SQL("LOCK TABLE {} IN ROW EXCLUSIVE MODE").format(rel.ident))
                record["acquired_ns"] = now()
                record["rows"] = db.execute(sql.SQL(CHANGES[change] + " RETURNING *").format(rel.ident),
                                            (self.order.order_id,) if change == "W" else None).fetchall()
                if self.scenario == "M" and self.locked:
                    record["second"] = db.execute(sql.SQL(CHANGES["M2"] + " RETURNING *").format(rel.ident)).fetchall()
            record.update(status="COMMITTED", commit_ns=now())
        except psycopg.Error as exc:
            record.update(status="DB_ERROR", sqlstate=exc.sqlstate, error=str(exc))
        finally:
            record["latency_ms"] = ms(record["request_ns"])
            entered.set()

    def join(self):
        if self.thread:
            self.thread.join(18)
            if self.thread.is_alive():
                raise RuntimeError("writer still running")
            self.thread = None
