from concurrent.futures import ThreadPoolExecutor
import pytest
from branchlab.query_batcher import QueryBatcher


def request(consumer,value):return dict(consumer=consumer,view=value,arguments={'x':value})


def test_batch_identity_duplicates_close_drain_and_no_new_requests():
    calls=[]
    def evaluate(rs):
        assert len({r['consumer'] for r in rs})==len(rs)
        calls.append(rs);return {r['consumer']:r['view'] for r in rs}
    batcher=QueryBatcher(evaluate,window_s=.05)
    futures=[batcher.submit(request('a',1)),batcher.submit(request('b',2)),batcher.submit(request('a',3))]
    batcher.close()
    assert [f.result() for f in futures]==[1,2,3]
    assert len(calls)==2 and batcher.record()['multi_batches']==1
    with pytest.raises(RuntimeError,match='closed'):batcher.submit(request('z',4))


def test_exception_fanout_worker_survives_and_cancellation():
    def evaluate(rs):
        if any(r['view']=='fail' for r in rs):raise ValueError('deliberate query failure')
        return {r['consumer']:r['view'] for r in rs}
    batcher=QueryBatcher(evaluate,window_s=.05)
    try:
        a=batcher.submit(request('a','fail'));b=batcher.submit(request('b',2))
        for f in (a,b):
            with pytest.raises(ValueError,match='deliberate'):f.result(timeout=3)
        cancelled=batcher.submit(request('cancelled',3));assert cancelled.cancel()
        assert batcher.scan(request('ok',4))==4
        assert batcher.record()['errors']==2
    finally:batcher.close()


def test_missing_result_rejected_before_delivering_any_value():
    batcher=QueryBatcher(lambda rs:{},window_s=0)
    try:
        with pytest.raises(RuntimeError,match='membership'):batcher.scan(request('a',1))
    finally:batcher.close()
