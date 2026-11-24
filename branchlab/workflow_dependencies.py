"""Conservative column-projection guards for registered deterministic SQL.

Not an arbitrary SQL dependency parser. All referenced known columns are kept
for every referenced table; stars retain every column. Schema always matches.
The complete projected multiset retains row multiplicity and range phantoms.
"""
from branchlab.branch_workspace import dependencies, tokens, digest
import re


def capture(db, refs, statements, manifest=None, cache=None):
    # Cache lifetime is exactly one protected capture batch. Never retain it
    # across a writer, snapshot refresh or publish attempt.
    cache={} if cache is None else cache
    def schema_for(ref):
        key=('schema',ref)
        if key not in cache:
            cache[key]=db.execute('SELECT attname,format_type(atttypid,atttypmod) FROM pg_attribute WHERE attrelid=%s::regclass AND attnum>0 AND NOT attisdropped ORDER BY attnum',(ref,)).fetchall()
        return cache[key]
    if manifest is None:
        manifest={}
        for sql in statements:
            words={v.lower() for v in tokens(re.sub(r'\bcount\s*\(\s*\*\s*\)', 'count(1)', sql, flags=re.I))}
            for table in dependencies(sql):
                cols=[r[0] for r in schema_for(refs[table])]
                # A bare star retains all values; count(*) needs multiplicity.
                used=cols if '*' in words else [c for c in cols if c.lower() in words]
                manifest[table]=sorted(set(manifest.get(table,[]))|set(used))
    values={}
    for table,cols in manifest.items():
        ref=refs[table]
        schema=schema_for(ref)
        projection=','.join('"'+c.replace('"','""')+'"' for c in cols) or '1 AS row_present'
        key=('projection',ref,tuple(cols))
        if key not in cache:
            # Exact sorted multiset serialisation with SHA256, computed inside
            # PG rather than transferring and reserialising every row in Python.
            fingerprint=db.execute(f"SELECT encode(sha256(convert_to(coalesce(string_agg(v::text,E'\\n' ORDER BY v::text),''),'UTF8')),'hex') FROM (SELECT to_jsonb(q) v FROM (SELECT {projection} FROM {ref}) q) r").fetchone()[0]
            cache[key]=digest([schema,fingerprint])
        values[table]=cache[key]
    return dict(manifest=manifest,values=values)


def metric_guards(db,refs,histories,queries):
    """Guard each metric together with its candidate's complete write program."""
    cache={}
    return {name:{metric:dict(query=query,guard=capture(db,refs,list(histories[name])+[query],cache=cache))
                  for metric,query in mapping.items()} for name,mapping in queries.items()}
