"""Versioned speculative candidates and a frozen evaluation/decision DAG."""
from copy import deepcopy
from branchlab.branch_workspace import digest
from branchlab.repair_model import RepairPlan
from branchlab.repair_query import evidence

class RepairSession:
    def __init__(self,index,version,cursor):
        self.index=index;self.version=version;self.cursor=cursor
        self.states={};self.active={};self.nodes={};self.generation=0;self.frozen=False

    def _mutable(self):
        if self.frozen:raise ValueError('comparison is frozen; start a new session revision')

    def propose(self,plan,parent=None):
        self._mutable();RepairPlan.parse(plan.record());self.index.task.validate(plan,self.index)
        if plan.name in self.active:raise ValueError('use refine for an existing candidate')
        revision=1+max((s['revision'] for s in self.states.values() if s['name']==plan.name),default=-1)
        node=f'{plan.name}@{revision}'
        self.states[node]=dict(name=plan.name,revision=revision,parent=parent,plan=plan.record(),status='active',metrics=None,query_node=None)
        self.active[plan.name]=node;self.generation+=1;return node

    def refine(self,name,plan):
        self._mutable()
        if plan.name!=name or name not in self.active:raise ValueError('invalid refinement')
        old=self.active.pop(name);self.states[old]['status']='superseded'
        try:return self.propose(plan,old)
        except Exception:
            self.states[old]['status']='active';self.active[name]=old;raise

    def prune(self,name):
        self._mutable();node=self.active.pop(name);self.states[node]['status']='pruned';self.generation+=1

    def record_evaluation(self,name,metrics):
        self._mutable();state=self.states[self.active[name]];plan=RepairPlan.parse(state['plan'])
        for node in evidence(plan,self.index.task,self.cursor):self.nodes[node['node']]=node
        query='evaluation_'+self.active[name]
        parents=tuple(n['node'] for n in evidence(plan,self.index.task,self.cursor) if n['branch']==name)
        self.nodes[query]=dict(node=query,branch=name,revision=state['revision'],parents=parents,
                               metrics=dict(metrics),result_digest=digest(metrics),version=self.version)
        state['metrics']=dict(metrics);state['query_node']=query

    def evaluate(self,name):
        plan=RepairPlan.parse(self.states[self.active[name]]['plan']);value=self.index.evaluate(plan)
        self.record_evaluation(name,value);return value

    def active_plans(self):
        return [RepairPlan.parse(self.states[node]['plan']) for node in self.active.values()]

    def freeze(self,contract):
        self._mutable()
        if not self.active:raise ValueError('no active candidates')
        if any(self.states[node]['metrics'] is None for node in self.active.values()):raise ValueError('candidate not evaluated at this revision')
        values={n:self.states[node]['metrics'] for n,node in self.active.items()}
        selected=contract.select(values);decision='decision_'+str(self.generation)
        self.nodes[decision]=dict(node=decision,parents=[self.states[node]['query_node'] for node in self.active.values()],
                                  membership=dict(self.active),selected=selected,contract=contract.record(),version=self.version)
        self.frozen=True
        return deepcopy(dict(version=self.version,cursor=self.cursor,generation=self.generation,active=dict(self.active),states=self.states,
                    evidence=self.nodes,decision=decision,selected=selected))
