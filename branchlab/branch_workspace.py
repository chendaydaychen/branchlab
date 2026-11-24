"""SQL-capable immutable table branches for trusted, registered SQL workloads.

Table-granular copy-on-write is deliberately general and conservative. Queries
share only when their complete immutable input relation identities match. This
is not a claim of arbitrary SQL subplan extraction or row-granular CoW.
"""
from __future__ import annotations
from dataclasses import dataclass, field
import hashlib
import json
import re
import time

TABLES = ('region','nation','supplier','warehouse','district','customer','history',
          'item','stock','orders','new_order','order_line')


def canonical(value):
    return json.dumps(value, sort_keys=True, default=str, ensure_ascii=False,
                      separators=(',', ':'))


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def identifier(value):
    if not re.fullmatch(r'[a-z][a-z0-9_]*', value):
        raise ValueError('unregistered identifier')
    return value


def tokens(sql):
    # Keep literals, comments and quoted identifiers opaque. Registered upstream
    # SQL uses unqualified table names; reject qualified external references.
    pattern = r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|--[^\n]*|/\*[\s\S]*?\*/|[A-Za-z_][A-Za-z_0-9]*|[^A-Za-z_]"
    return re.findall(pattern, sql)


def dependencies(sql):
    return tuple(sorted({t.lower() for t in tokens(sql) if t.lower() in TABLES}))


def qualify(sql, refs):
    # Qualifying all table-name tokens preserves aliases in these registered
    # templates (aliases are distinct). This is NOT a user SQL parser.
    return ''.join(refs.get(t.lower(),t) for t in tokens(sql))


def write_target(sql):
    m = re.match(r'\s*(?:ALTER\s+TABLE|UPDATE|INSERT\s+INTO|DELETE\s+FROM)\s+(\w+)', sql, re.I)
    if not m or m[1].lower() not in TABLES:
        raise ValueError('statement outside registered workload write grammar')
    return m[1].lower()


@dataclass
class Branch:
    name: str
    refs: dict
    history: tuple = ()
    parent: str | None = None
    sealed: bool = True
    evidence: list = field(default_factory=list)


class Workspace:
    def __init__(self, db, schema, root_refs, strategy='cow', reuse=True):
        self.db=db;self.schema=identifier(schema);self.strategy=strategy;self.reuse=reuse
        if strategy not in ('cow','copy'):raise ValueError(strategy)
        self.root=Branch('root',dict(root_refs));self.branches={'root':self.root}
        self.counter=0;self.cache={};self.created=[];self.events=[]
        self.metrics=dict(copied_tables=0,copied_rows=0,physical_queries=0,
                          logical_queries=0,cache_hits=0,query_ms=0,copy_ms=0)
        db.execute(f'CREATE SCHEMA {self.schema}')
        self.foreign_keys={}
        oid_names={db.execute('SELECT %s::regclass::oid',(r,)).fetchone()[0]:t for t,r in root_refs.items()}
        for t,ref in root_refs.items():
            rows=db.execute("""SELECT c.conname, array(SELECT a.attname FROM unnest(c.conkey) WITH ORDINALITY k(num,ord) JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=k.num ORDER BY ord),
                cl.oid,array(SELECT a.attname FROM unnest(c.confkey) WITH ORDINALITY k(num,ord) JOIN pg_attribute a ON a.attrelid=c.confrelid AND a.attnum=k.num ORDER BY ord)
                FROM pg_constraint c JOIN pg_class cl ON cl.oid=c.confrelid WHERE c.conrelid=%s::regclass AND c.contype='f'""",(ref,)).fetchall()
            self.foreign_keys[t]=[(n,cs,oid_names[oid],ocs) for n,cs,oid,ocs in rows]

    def clone(self, source, table):
        self.counter+=1;target=f'{self.schema}.r{self.counter}_{table}'
        start=time.perf_counter()
        self.db.execute(f'CREATE TABLE {target} (LIKE {source} INCLUDING ALL)')
        count=self.db.execute(f'INSERT INTO {target} SELECT * FROM {source}').rowcount
        self.metrics['copy_ms']+=(time.perf_counter()-start)*1000
        self.metrics['copied_tables']+=1;self.metrics['copied_rows']+=count
        self.created.append(target)
        return target

    def fork(self, name, parent='root', statements=()):
        if name in self.branches:raise ValueError('branch already exists')
        p=self.branches[parent]
        if not p.sealed:raise ValueError('unsealed parent')
        statements=tuple(statements);targets={write_target(s) for s in statements}
        refs=dict(p.refs)
        for table in TABLES:
            if self.strategy=='copy' or table in targets:
                refs[table]=self.clone(p.refs[table],table)
        # LIKE INCLUDING ALL intentionally does not inherit foreign keys; bind
        # them explicitly to this branch's own logical relations.
        for table in TABLES:
            if refs[table]!=p.refs[table]:
                for constraint_name,cols,other,othercols in self.foreign_keys[table]:
                    self.db.execute(f'ALTER TABLE {refs[table]} ADD FOREIGN KEY ({",".join(cols)}) REFERENCES {refs[other]} ({",".join(othercols)})')
        b=Branch(name,refs,p.history+statements,parent,False)
        for stmt in statements:self.db.execute(qualify(stmt,refs))
        # Incoming constraints of inherited immutable child tables cannot be
        # rebound physically. Check their logical branch view explicitly.
        for child,fks in self.foreign_keys.items():
            if refs[child]!=p.refs[child]:continue
            for constraint_name,cols,other,othercols in fks:
                if other not in targets:continue
                present=' AND '.join(f'c.{col} IS NOT NULL' for col in cols)
                match=' AND '.join(f'p.{pc}=c.{cc}' for cc,pc in zip(cols,othercols))
                bad=self.db.execute(f'SELECT EXISTS(SELECT 1 FROM {refs[child]} c WHERE {present} AND NOT EXISTS(SELECT 1 FROM {refs[other]} p WHERE {match}))').fetchone()[0]
                if bad:raise ValueError('logical branch foreign key violated: '+constraint_name)
        b.sealed=True;self.branches[name]=b
        return b

    def evaluate_many(self, requests):
        """One SQL request per batch, tagged branch results, sealed identities.

        Identical complete queries over identical relation identities execute
        once, even if requests belong to different branches. A cache hit still
        emits a fresh evidence edge for every consumer.
        """
        pending={};answer={};bindings=[]
        for ordinal,(name,sql) in enumerate(requests):
            b=self.branches[name]
            if not b.sealed:raise ValueError('unsealed branch')
            deps={t:b.refs[t] for t in dependencies(sql)}
            key=digest([sql,deps]);physical=key if self.reuse else f'{key}:{ordinal}'
            self.metrics['logical_queries']+=1
            if self.reuse and key in self.cache:
                answer[ordinal]=self.cache[key];self.metrics['cache_hits']+=1
            else:pending.setdefault(physical,[]).append((ordinal,b,sql,key,deps))
            bindings.append((ordinal,b,key,deps))
        if pending:
            blocks=[]
            for i,items in enumerate(pending.values()):
                _,b,sql,_,_=items[0]
                q=qualify(sql.rstrip().rstrip(';'),b.refs)
                blocks.append(f"SELECT {i} AS slot,coalesce(jsonb_agg(to_jsonb(q)),'[]'::jsonb) AS rows FROM ({q}) q")
            tick=time.perf_counter()
            rows=self.db.execute(' UNION ALL '.join(blocks)).fetchall()
            self.metrics['query_ms']+=(time.perf_counter()-tick)*1000
            fetched=dict(rows)
            for i,items in enumerate(pending.values()):
                value=sorted(fetched[i],key=canonical)
                for ordinal,b,sql,key,deps in items:
                    answer[ordinal]=value
                    if self.reuse:self.cache[key]=value
                self.metrics['physical_queries']+=1
                self.metrics['cache_hits']+=len(items)-1
        for ordinal,b,key,deps in bindings:
            b.evidence.append(dict(query_key=key,dependencies=deps,result_digest=digest(answer[ordinal])))
        return [answer[i] for i in range(len(requests))]

    def independent(self, requests):
        return [sorted(self.db.execute("SELECT coalesce(jsonb_agg(to_jsonb(q)),'[]'::jsonb) FROM ("+
                       qualify(q.rstrip().rstrip(';'),self.branches[n].refs)+") q").fetchone()[0],key=canonical)
                for n,q in requests]

    def close(self):
        self.db.execute(f'DROP SCHEMA {self.schema} CASCADE')
