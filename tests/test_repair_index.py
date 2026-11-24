import unittest
from branchlab.repair_model import RepairTask,RepairPlan,Merge
from branchlab.repair_query import RepairIndex
from branchlab.repair_session import RepairSession
from branchlab.workflow_contracts import Contract

class RepairIndexTests(unittest.TestCase):
    def index(self):
        task=RepairTask(1,1,('e',),(1,2),(('e','c_email','x'),('e','c_phone','p')),((10,'e'),(20,'e')))
        rows={1:dict(c_id=1,c_entity='e',c_email=None,c_phone='p'),2:dict(c_id=2,c_entity='e',c_email='x',c_phone='p')}
        return RepairIndex(rows,{10:1,20:2},task)
    def contract(self):
        return Contract('customer_repair',(('missing_info','eq',0),('duplicates','eq',0)),'retained_customers','max')
    def test_sparse_field_merge(self):
        x=self.index();m=x.evaluate(RepairPlan('a',(Merge(1,2),)))
        self.assertEqual(m['missing_info'],0);self.assertEqual(m['duplicates'],0)
        self.assertEqual(m['retained_orders'],2);self.assertEqual(x.customers[1]['c_email'],None)
    def test_bpchar_padding_matches_sql_text_semantics(self):
        x=self.index();x.customers[1]['c_phone']='p   '
        canonical=RepairIndex(x.customers,x.orders,x.task)
        self.assertEqual(canonical.evaluate(RepairPlan('a',(Merge(1,2),)))['missing_info'],0)
    def test_new_order_patch_and_orphan_detection(self):
        x=self.index();self.assertEqual(x.base_metrics()['retained_orders'],2)
        dirty,_=x.patch([dict(table='orders',old=None,new=dict(o_id=30,o_w_id=1,o_d_id=1,o_c_id=2),columns=['o_id','o_c_id'])])
        self.assertEqual(dirty,{'invalid_links','lost_orders','retained_orders'})
        self.assertEqual(x.evaluate(RepairPlan('a',(Merge(1,2),)))['retained_orders'],3)
        x.patch([dict(table='orders',old=None,new=dict(o_id=40,o_w_id=1,o_d_id=1,o_c_id=999),columns=['o_id','o_c_id'])])
        self.assertEqual(x.base_metrics()['invalid_links'],1)
    def test_shared_statistics_cannot_be_mutated_by_consumer(self):
        x=self.index();first=x.base_metrics();first['retained_orders']=999
        self.assertEqual(x.base_metrics()['retained_orders'],2)
    def test_noop_and_outside_scope(self):
        x=self.index();before=x.record()
        row=dict(c_id=1,c_w_id=1,c_d_id=1,c_entity='e',c_email=None,c_phone='p')
        dirty,stats=x.patch([dict(table='customer',old=row,new=dict(row,c_data='note'),columns=['c_data'])])
        self.assertFalse(dirty);self.assertEqual(x.record(),before);self.assertEqual(stats['ignored_events'],1)
    def test_information_loss_and_deleted_orders(self):
        x=self.index();self.assertEqual(x.evaluate(RepairPlan('a',(Merge(1,2,False),)))['missing_info'],1)
        x.patch([dict(table='orders',old=dict(o_id=10,o_w_id=1,o_d_id=1,o_c_id=1),new=None,columns=['o_id'])])
        self.assertEqual(x.base_metrics()['lost_orders'],1)
    def test_session_refine_prune_freeze(self):
        x=self.index();session=RepairSession(x,0,0)
        session.propose(RepairPlan('a',(Merge(1,2,False),)));session.evaluate('a')
        session.refine('a',RepairPlan('a',(Merge(1,2),)))
        with self.assertRaises(ValueError):session.freeze(self.contract())
        session.evaluate('a');session.propose(RepairPlan('b',(Merge(2,1),)));session.evaluate('b');session.prune('b')
        frozen=session.freeze(self.contract());self.assertEqual(frozen['selected'],'a')
        self.assertEqual(len(frozen['states']),3)
        with self.assertRaises(ValueError):session.prune('a')
        frozen['states'].clear();self.assertEqual(len(session.states),3)

if __name__=='__main__':unittest.main()
