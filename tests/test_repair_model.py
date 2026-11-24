import unittest
from branchlab.repair_model import RepairPlan,RepairTask,Merge

class RepairModelTests(unittest.TestCase):
    def test_round_trip(self):
        p=RepairPlan('a',(Merge(1,2),));self.assertEqual(RepairPlan.parse(p.record()),p)
    def test_overlapping_repair_rejected(self):
        with self.assertRaises(ValueError):RepairPlan.parse(RepairPlan('a',(Merge(1,2),Merge(2,3))).record())
    def test_executable_text_rejected(self):
        with self.assertRaises(ValueError):RepairPlan.parse(dict(name='a',merges=[dict(keep='1; DROP TABLE customer',remove=2,preserve=True)]))
    def test_task_unknown_fields(self):
        with self.assertRaises(ValueError):RepairTask(1,1,('e',),(1,2),(('e','arbitrary_sql','x'),),())
    def test_task_scope_validation(self):
        with self.assertRaises(ValueError):RepairTask(0,1,('e',),(1,2),(),())
    def test_confirmed_anchors_cannot_change_through_input_aliases(self):
        orders=[[10,'e']];info=[['e','c_email','x']]
        task=RepairTask(1,1,['e'],[1,2],info,orders)
        record=task.record();orders[0][1]='other';info[0][2]='changed'
        self.assertEqual(RepairTask.parse(record),task)
        self.assertEqual(task.required_orders,((10,'e'),))
        self.assertEqual(task.required_info,(('e','c_email','x'),))

if __name__=='__main__':unittest.main()
