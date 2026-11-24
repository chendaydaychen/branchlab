"""Cooperative predicate locks plus PostgreSQL tuple locks, held to commit.

All membership/authorization writers must use mutation_guard. Existing-row
updates are also protected by native tuple locks. This is a workload adapter,
not a general predicate-lock compiler or a semantic controller.
"""
def predicate_lock(db,scope,exclusive=False):
    fn='pg_advisory_xact_lock' if exclusive else 'pg_advisory_xact_lock_shared'
    db.execute(f'SELECT {fn}(731340,hashtext(%s))',(scope,))

def setup(db):
    db.execute('''CREATE FUNCTION proto.lock_dispatch_rows(s text,w bigint[]) RETURNS void
      LANGUAGE plpgsql AS $$ DECLARE r record; BEGIN
        FOR r IN SELECT key FROM proto.facts WHERE scope=s ORDER BY key LOOP
          IF r.key=ANY(w) THEN
            PERFORM key FROM proto.facts WHERE scope=s AND key=r.key FOR UPDATE;
          ELSE
            PERFORM key FROM proto.facts WHERE scope=s AND key=r.key FOR SHARE;
          END IF;
        END LOOP;
        PERFORM item FROM proto.dims WHERE scope=s ORDER BY item FOR SHARE;
      END $$''')

def snapshot_guard(db,scope,write_keys):
    predicate_lock(db,scope)
    # Acquire locks in global key order. Preclaim X on the union of possible
    # candidate writes, S elsewhere: no lock-upgrade deadlock penalty.
    # A server function avoids a client round trip per tuple.
    db.execute('SELECT proto.lock_dispatch_rows(%s,%s::bigint[])',(scope,sorted(set(write_keys)))).fetchone()
    from .transaction_protocol import read_guard
    return read_guard(db,scope)

def mutation_guard(db,scope,key=None,*,membership=False,authorization=False):
    predicate_lock(db,scope,exclusive=membership or authorization)
    if key is not None:
        db.execute('SELECT key FROM proto.facts WHERE scope=%s AND key=%s FOR UPDATE',(scope,key)).fetchall()
    from .transaction_protocol import read_guard
    # Serialize the brief write/epoch phase only after the target tuple lock.
    # This also makes before/after epochs an exact publication audit order.
    return read_guard(db,scope,True)
