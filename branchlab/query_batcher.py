"""Bounded task-local microbatches over immutable query views.

No write is scheduled here. A single worker drains requests even during close;
each caller receives its own result or the batch exception. Repeated consumer
IDs are separated so evidence retains unambiguous consumer/view bindings.
"""
from collections import deque
from concurrent.futures import Future
import threading
import time


class QueryBatcher:
    def __init__(self,evaluate,*,window_s=.001,max_size=48):
        if window_s<0 or max_size<1:raise ValueError('invalid batch limits')
        self.evaluate=evaluate;self.window_s=window_s;self.max_size=max_size
        self._pending=deque();self._cv=threading.Condition();self._closed=False
        self._metrics=dict(requests=0,batches=0,multi_batches=0,max_batch=0,wait_ms=0.,errors=0)
        self._worker=threading.Thread(target=self._run,name='branchlab-query-batcher',daemon=True)
        self._worker.start()

    def submit(self,request):
        future=Future()
        # Freeze the small request container; view objects are immutable snapshots.
        request={**request,'arguments':dict(request['arguments'])}
        with self._cv:
            if self._closed:raise RuntimeError('query batcher is closed')
            self._pending.append((request,future,time.perf_counter()))
            self._metrics['requests']+=1;self._cv.notify_all()
        return future

    def scan(self,request):return self.submit(request).result()

    def _run(self):
        while True:
            with self._cv:
                self._cv.wait_for(lambda:self._pending or self._closed)
                if not self._pending:return
                deadline=self._pending[0][2]+self.window_s
                while not self._closed and len(self._pending)<self.max_size:
                    remaining=deadline-time.perf_counter()
                    if remaining<=0:break
                    self._cv.wait(remaining)
                batch=[];consumers=set()
                while self._pending and len(batch)<self.max_size:
                    item=self._pending[0]
                    if item[0]['consumer'] in consumers:break
                    self._pending.popleft()
                    if not item[1].set_running_or_notify_cancel():continue
                    batch.append(item);consumers.add(item[0]['consumer'])
                if not batch:continue
                now=time.perf_counter();n=len(batch)
                self._metrics['batches']+=1;self._metrics['multi_batches']+=int(n>1)
                self._metrics['max_batch']=max(self._metrics['max_batch'],n)
                self._metrics['wait_ms']+=sum(now-item[2] for item in batch)*1000
            try:
                results=self.evaluate([item[0] for item in batch])
                # Validate membership before releasing any result to a caller.
                if set(results)!=consumers:raise RuntimeError('batch result membership mismatch')
            except BaseException as error:
                with self._cv:self._metrics['errors']+=n
                for _,future,_ in batch:future.set_exception(error)
            else:
                for request,future,_ in batch:future.set_result(results[request['consumer']])

    def record(self):
        with self._cv:return dict(self._metrics)

    def close(self):
        with self._cv:self._closed=True;self._cv.notify_all()
        self._worker.join(30)
        if self._worker.is_alive():raise RuntimeError('query batcher did not drain')
