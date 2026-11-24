import unittest
from copy import deepcopy
from branchlab.repair_model import RepairTask
from branchlab.repair_query import dependency_projection, RepairIndex


class ProjectionTests(unittest.TestCase):
    def index(self):
        task=RepairTask(1,1,('e',),(1,2),(('e','c_email','x'),),((10,'e'),))
        return RepairIndex({1:dict(c_id=1,c_entity='e',c_email=None,c_phone='p'),
                            2:dict(c_id=2,c_entity='e',c_email='x',c_phone='p')},{10:1,20:2},task)
    def test_notes_and_unused_fields_do_not_conflict(self):
        a=self.index();b=deepcopy(a)
        b.customers[1]['c_data']='note'
        self.assertEqual(dependency_projection(a),dependency_projection(b))
        for x in (a,b):x.customers[3]=dict(c_id=3,c_entity='other',c_email='x',c_phone='p')
        b.customers[3]['c_email']='other'
        self.assertEqual(dependency_projection(a),dependency_projection(b))

    def test_membership_and_association_conflict(self):
        a=self.index();b=deepcopy(a)
        b.orders[30]=2
        self.assertNotEqual(dependency_projection(a),dependency_projection(b))
        b=deepcopy(a);b.orders[10]=2
        self.assertNotEqual(dependency_projection(a),dependency_projection(b))

    def test_required_scalar_conflicts(self):
        a=self.index();b=deepcopy(a);b.customers[1]['c_phone']='new'
        self.assertNotEqual(dependency_projection(a),dependency_projection(b))

if __name__=='__main__':unittest.main()
