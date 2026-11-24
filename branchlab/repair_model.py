"""Trusted, bounded customer-merge IR; model output never supplies SQL."""
from dataclasses import dataclass,asdict
from branchlab.branch_workspace import digest

FIELDS=('c_email','c_phone')
METRICS=('invalid_links','duplicates','missing_info','lost_orders','retained_customers','retained_orders')

@dataclass(frozen=True)
class Merge:
    keep:int
    remove:int
    preserve:bool=True

@dataclass(frozen=True)
class RepairPlan:
    name:str
    merges:tuple

    def record(self):return dict(name=self.name,merges=[dict(keep=m.keep,remove=m.remove,preserve=m.preserve) for m in self.merges])

    @classmethod
    def parse(cls,p):
        if set(p)!={'name','merges'} or not isinstance(p['name'],str):raise ValueError('invalid plan')
        merges=[];used=set()
        for m in p['merges']:
            if set(m)!={'keep','remove','preserve'} or type(m['keep']) is not int or type(m['remove']) is not int or type(m['preserve']) is not bool:raise ValueError('invalid merge')
            if m['keep']==m['remove'] or {m['keep'],m['remove']}&used:raise ValueError('overlapping merge')
            used.update((m['keep'],m['remove']));merges.append(Merge(**m))
        if not merges:raise ValueError('empty repair')
        return cls(p['name'],tuple(merges))

@dataclass(frozen=True)
class RepairTask:
    warehouse:int
    district:int
    entities:tuple
    members:tuple
    required_info:tuple
    required_orders:tuple

    def __post_init__(self):
        for field in ('entities','members'):object.__setattr__(self,field,tuple(getattr(self,field)))
        for field in ('required_info','required_orders'):object.__setattr__(self,field,tuple(tuple(x) for x in getattr(self,field)))
        if type(self.warehouse) is not int or type(self.district) is not int or min(self.warehouse,self.district)<1:raise ValueError('invalid confirmed scope')
        if not self.entities or len(set(self.entities))!=len(self.entities) or any(not isinstance(e,str) or not e for e in self.entities):raise ValueError('invalid entities')
        if not self.members or any(type(i) is not int or i<1 for i in self.members) or len(set(self.members))!=len(self.members):raise ValueError('invalid member set')
        if any(len(x)!=3 or x[0] not in self.entities or x[1] not in FIELDS or not isinstance(x[2],str) or not x[2] for x in self.required_info):raise ValueError('invalid information anchor')
        if any(len(x)!=2 or type(x[0]) is not int or x[0]<1 or not isinstance(x[1],str) for x in self.required_orders):raise ValueError('invalid order anchor')

    def record(self):
        # Every nested anchor is an immutable tuple of scalar values. Avoid
        # dataclasses.asdict's recursive deepcopy for each binding/receipt.
        return dict(warehouse=self.warehouse,district=self.district,entities=self.entities,
                    members=self.members,required_info=self.required_info,required_orders=self.required_orders)

    @classmethod
    def parse(cls,p):
        return cls(p['warehouse'],p['district'],tuple(p['entities']),tuple(p['members']),
                   tuple(tuple(x) for x in p['required_info']),tuple(tuple(x) for x in p['required_orders']))

    def validate(self,plan,index):
        RepairPlan.parse(plan.record())
        for m in plan.merges:
            if not {m.keep,m.remove}<=set(self.members):raise ValueError('repair exceeds confirmed member set')
            a=index.customers.get(m.keep);b=index.customers.get(m.remove)
            if a is None or b is None or a['c_entity']!=b['c_entity'] or a['c_entity'] not in self.entities:raise ValueError('merge identity changed; replan required')


def compile_plan(task,plan,index):
    """Re-expand order keys only within the confirmed merge intent.

    A new order can be included without authorising a new customer deletion.
    Customer predicates and scalar parameters are bounded by the trusted IR.
    """
    task.validate(plan,index);w=int(task.warehouse);d=int(task.district);sql=[];moved=[]
    preserved=[m for m in plan.merges if m.preserve]
    if preserved:
        mapping=','.join(f'({int(m.keep)},{int(m.remove)})' for m in preserved)
        sets=','.join(f'{f}=coalesce(nullif(k.{f},\'\'),nullif(r.{f},\'\'))' for f in FIELDS)
        sql.append(f'UPDATE customer k SET {sets} FROM customer r,(VALUES {mapping}) m(keep,remove) WHERE k.c_w_id={w} AND k.c_d_id={d} AND k.c_id=m.keep AND r.c_w_id={w} AND r.c_d_id={d} AND r.c_id=m.remove')
    for m in plan.merges:
        moved.extend(sorted(index.by_customer.get(m.remove,set())))
    if moved:
        mapping=','.join(f'({int(m.remove)},{int(m.keep)})' for m in plan.merges)
        keys=','.join(str(int(i)) for i in sorted(moved))
        sql.append(f'UPDATE orders o SET o_c_id=m.keep FROM (VALUES {mapping}) m(remove,keep) WHERE o.o_w_id={w} AND o.o_d_id={d} AND o.o_id IN ({keys}) AND o.o_c_id=m.remove')
    removed=','.join(str(int(m.remove)) for m in plan.merges)
    sql.append(f'DELETE FROM customer WHERE c_w_id={w} AND c_d_id={d} AND c_id IN ({removed})')
    return sql,dict(order_keys=sorted(moved),intent=digest(plan.record()),program=digest(sql))
