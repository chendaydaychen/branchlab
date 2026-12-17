"""Own the short final transaction and preserve ambiguous commit outcomes."""
from time import perf_counter

import psycopg

from branchlab.graph_generations import LogicalTransaction, repair_until_observed_valid


def commit_physical(graph, *, lock_timeout_ms=3000, statement_timeout_ms=15000):
    """Try strict G0 publication. Only REFRESH_REQUIRED permits semantic fallback."""
    return _commit(graph, "strict_version", 0, lock_timeout_ms, statement_timeout_ms, physical=True)


def commit_once(transaction, mode="strict_version", *, expected_generation=None,
                lock_timeout_ms=3000, statement_timeout_ms=15000):
    return _commit(transaction, mode, expected_generation, lock_timeout_ms, statement_timeout_ms)


def _commit(transaction, mode, expected_generation, lock_timeout_ms, statement_timeout_ms, physical=False):
    db = transaction.db
    if not db.autocommit or db.info.transaction_status.name != "IDLE":
        raise ValueError("commit_once requires an idle autocommit connection")
    committing = False
    pending = None
    started = perf_counter()
    try:
        generation = transaction.get()["generation"] if expected_generation is None else expected_generation
        db.execute("BEGIN ISOLATION LEVEL READ COMMITTED READ WRITE")
        for key, value in (("lock_timeout", lock_timeout_ms),
                           ("statement_timeout", statement_timeout_ms),
                           ("idle_in_transaction_session_timeout", statement_timeout_ms)):
            if type(value) is not int or value < 1:
                raise ValueError("commit timeouts must be positive milliseconds")
            db.execute("SELECT set_config(%s,%s,true)", (key, f"{value}ms"))
        db.execute("SET LOCAL synchronous_commit=on")
        if physical:
            pending = transaction.call_exact("try_commit_physical")
        else:
            pending = transaction.call("try_commit_transaction", expected_generation=generation, mode=mode)
        if pending["status"] != "PUBLISHED_PENDING_COMMIT":
            db.execute("ROLLBACK")
            return dict(pending, physical_commit_ms=0, client_total_ms=(perf_counter()-started)*1000)
        if physical:
            transaction = LogicalTransaction(db, pending["transaction_id"])
        committing = True
        before_commit = perf_counter()
        db.execute("COMMIT")
        commit_ms = (perf_counter()-before_commit)*1000
    except psycopg.Error as error:
        if not db.closed and db.info.transaction_status.name in ("INTRANS", "INERROR"):
            try:
                db.execute("ROLLBACK")
            except psycopg.Error:
                pass
        uncertain = committing and (not error.sqlstate or error.sqlstate.startswith("08") or db.closed)
        status = ("COMMIT_OUTCOME_UNKNOWN" if uncertain else "RETRYABLE_DB_ERROR"
                  if error.sqlstate in ("55P03", "40P01", "40001", "57014") else "DB_ERROR")
        return dict(status=status, sqlstate=error.sqlstate, error=str(error),
                    **({"transaction_id": pending["transaction_id"]} if physical and committing else {}),
                    attempt_id=pending.get("attempt_id") if pending else None,
                    client_total_ms=(perf_counter()-started)*1000)
    except BaseException:
        if not db.closed and db.info.transaction_status.name in ("INTRANS", "INERROR"):
            db.execute("ROLLBACK")
        raise
    try:
        receipt = transaction.call("get_commit_receipt")
    except psycopg.Error as error:
        return dict(status="COMMIT_CONFIRMED_RECEIPT_UNAVAILABLE", error=str(error),
                    **({"transaction_id": pending["transaction_id"]} if physical else {}),
                    attempt_id=pending["attempt_id"], physical_commit_ms=commit_ms)
    return dict(receipt, physical_commit_ms=commit_ms, client_total_ms=(perf_counter()-started)*1000)


def repair_to_commit(transaction, model, *, mode="strict_version", prepare=True, before_final=None,
                     certify_first=False, certify_after_activation=False, restart_on_refresh=None, **options):
    """Optionally try locked semantic certification before spending a repair round.

    Only a rolled-back REFRESH_REQUIRED permits repair. After each activation
    try the new generation directly. If ordinary observation sees no damage
    despite a refusal, retain the strict refresh path for physical drift.
    certify_after_activation starts with observation and replaces the second
    observation after activation with the same locked final certification.
    """
    direct_certification = certify_first or certify_after_activation
    if direct_certification and (not prepare or mode != "semantic_commit"):
        raise ValueError("direct certification requires managed semantic_commit")
    state = transaction.get()
    observations = []
    final_attempts = []
    limit = state["max_repairs"] + 2
    if prepare and not certify_first and state["status"] != "COMMITTED":
        first = repair_until_observed_valid(transaction, model, _one_activation=certify_after_activation, **options)
        observations.append(first)
        if first["status"] not in ("NO_REPAIR_NEEDED", "ACTIVATED"):
            return dict(status=first["status"], preparations=observations, final_attempts=final_attempts)
    for i in range(limit):
        if before_final and state["status"] != "COMMITTED":
            before_final(i)
        result = commit_once(transaction, mode)
        final_attempts.append(result)
        if result["status"] != "REFRESH_REQUIRED" or not prepare:
            return dict(status=result["status"], result=result, preparations=observations, final_attempts=final_attempts)
        # The external runner can discard the initial generation after rollback.
        # Never apply its initial dependency map to a repaired generation.
        if i == 0 and certify_first and restart_on_refresh and restart_on_refresh(result):
            return dict(status="REFRESH_REQUIRED", result=result, preparations=observations,
                        final_attempts=final_attempts)
        if i+1 == limit:
            break
        if direct_certification:
            repair = repair_until_observed_valid(transaction, model, _one_activation=True, **options)
            observations.append(repair)
            if repair["status"] == "ACTIVATED":
                continue
            if repair["status"] != "NO_REPAIR_NEEDED":
                return dict(status=repair["status"], preparations=observations, final_attempts=final_attempts)
        refresh = repair_until_observed_valid(transaction, model, refresh=True, **options)
        observations.append(refresh)
        if refresh["status"] != "NO_REFRESH_NEEDED":
            return dict(status=refresh["status"], preparations=observations, final_attempts=final_attempts)
    return dict(status="FINAL_ATTEMPT_LIMIT", preparations=observations, final_attempts=final_attempts)
