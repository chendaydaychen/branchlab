"""Native staged lifecycle timings; every mutation sample rolls back fresh work."""
import argparse
import json
import os
import platform
import time
from uuid import uuid4

import psycopg

from branchlab.physical_graph import PhysicalGraph
from benchmarks.effective_data_sets import sample


def freeze(g):
    g.seal(); g.init_effective_sets(); g.build_core_graph()
    g.install_semantic_nodes(dict(version=1,rules=[])); g.build_semantic_graph()
    g.db.commit()


def storage(admin, graph):
    return admin.execute("""SELECT jsonb_build_object(
        'graph_live_intents',count(*),'graph_live_tuple_bytes',coalesce(sum(pg_column_size(w)),0),
        'heap_allocated_bytes',pg_relation_size('branchlab_g0.private_write_set'),
        'index_allocated_bytes',pg_indexes_size('branchlab_g0.private_write_set'),
        'total_allocated_bytes',pg_total_relation_size('branchlab_g0.private_write_set'),
        'relation_estimated_dead_tuples',(SELECT n_dead_tup FROM pg_stat_all_tables WHERE relid='branchlab_g0.private_write_set'::regclass))
        FROM branchlab_g0.private_write_set w WHERE graph=%s""", (graph,)).fetchone()[0]


def run_case(db, admin, external, intents, repetitions):
    schema='pws_bench_'+uuid4().hex
    table=schema+'.t'
    graphs=[]
    start=time.perf_counter()
    db.execute(f'CREATE SCHEMA {schema}')
    db.execute(f'CREATE TABLE {table}(id int PRIMARY KEY,n numeric,t text)')
    db.execute(f"INSERT INTO {table} SELECT v,v,'external' FROM generate_series(1,{external}) v")
    try:
        def graph():
            g=PhysicalGraph(db,uuid4().hex,staged=True); graphs.append(g); g.register(table); return g
        empty=graph(); own=graph()
        result=dict(external_rows=external,intents=intents,metrics={})
        metrics=result['metrics']
        result['storage_before']=storage(admin,own.transaction_id)
        values=dict(id=10001,n=3,t='private')
        metrics['first_stage_insert'],_=sample(db,lambda:own.stage_insert('first',table,values),repetitions,rollback=True)
        assert own.private_write_set()['intent_count']==0 and not own.snapshot()['nodes']
        for i in range(intents): own.stage_insert(f'w{i}',table,dict(values,id=10001+i))
        metrics['read_without_own'],_=sample(db,lambda:empty.read('read_sample',table),repetitions,rollback=True)
        metrics['read_with_own'],_=sample(db,lambda:own.read('read_sample',table),repetitions,rollback=True)
        metrics['get_private_write_set'],_=sample(db,own.private_write_set,repetitions)
        empty.read('q',table); own.read('q',table)
        result['setup_and_sampling_ms']=(time.perf_counter()-start)*1000
        result['counts']=dict(external_rows=external,visible_rows_with_own=external+intents,
                              intent_count=own.private_write_set()['intent_count'],
                              write_data_nodes=sum(e['type']=='WRITE' for e in own.snapshot()['edges']))
        freeze(empty); freeze(own)
        result['storage_after']=storage(admin,own.transaction_id)
        def rr(g,propagate):
            db.execute('BEGIN ISOLATION LEVEL REPEATABLE READ')
            try: return g.propagate_invalidations() if propagate else g.validate_conflicts()
            finally: db.execute('ROLLBACK')
        for name,g in (('without_own',empty),('with_own',own)):
            for op in ('validate','propagate'):
                metrics[op+'_'+name],r=sample(db,lambda:rr(g,op=='propagate'),repetitions)
        with psycopg.connect(os.environ['BRANCHLAB_G0_DSN'],autocommit=True) as other:
            if external:
                other.execute(f'UPDATE {table} SET n=n+1 WHERE id=1')
                metrics['propagate_external_update'],r=sample(db,lambda:rr(own,True),repetitions)
                assert r['invalid_node_ids']
            other.execute(f"INSERT INTO {table} VALUES(10001,99,'collision')")
            metrics['propagate_key_collision'],r=sample(db,lambda:rr(own,True),repetitions)
            assert r['validation_report']['stats']['private_key_collision_count']==1
        result['collision_observation']=r['validation_report']['private_write_observations'][0]
        assert own.private_write_set()['intent_count']==intents
        assert db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]==external+1
        return result
    finally:
        for g in graphs: g.release()
        db.execute(f'DROP SCHEMA {schema} CASCADE')


def run(db,admin,repetitions):
    result=dict(environment=dict(postgresql=db.execute('SELECT version()').fetchone()[0],
                extension=db.execute("SELECT extversion FROM pg_extension WHERE extname='branchlab_g0'").fetchone()[0],
                platform=platform.platform(),role=db.execute('SELECT session_user').fetchone()[0]),
                method='1 warmup + fresh samples; read/stage samples rollback; validation fresh RR; client timings include SPI/transport/JSON; no real INSERT performance comparison',
                storage_scope='graph live tuples exact; allocated heap/index relation-wide includes other graphs and dead rollback tuples; dead tuple estimate asynchronous; no VACUUM FULL',
                scope_reduction='Selected (0,1),(0,10),(100,1),(100,10),(1000,1); no 100-intent case: conservative pre-reads create quadratic own READ provenance; lightweight coverage is not a scaling proof',
                cases=[])
    for n,k in ((0,1),(0,10),(100,1),(100,10),(1000,1)):
        result['cases'].append(run_case(db,admin,n,k,repetitions))
        print(f'completed external={n} intents={k}',flush=True)
    return result


if __name__=='__main__':
    p=argparse.ArgumentParser(); p.add_argument('--repetitions',type=int,default=5); p.add_argument('--output',required=True)
    args=p.parse_args()
    with psycopg.connect(os.environ['BRANCHLAB_G0_DSN'],autocommit=True) as db, psycopg.connect(os.environ['BRANCHLAB_G0_ADMIN_DSN'],autocommit=True) as admin:
        result=run(db,admin,args.repetitions)
    with open(args.output,'w',encoding='utf8') as f: json.dump(result,f,ensure_ascii=False,indent=2)
