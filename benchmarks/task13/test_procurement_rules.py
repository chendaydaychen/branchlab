"""Regression cases for the evidence boundary, independent of the model gateway."""
import json
import unittest

from .procurement_rules import GeneratedRules


class RuleTests(unittest.TestCase):
    def setUp(self):
        self.rules = GeneratedRules()
        self.server = dict(server="A", keep=["memory", "price"],
                           conditions=[["price", "le", 10000], ["memory", "ge", 64]])
        self.carrier = dict(logistics="X", keep=["weight"], conditions=[["weight", "le", "max_weight"]])
        self.rules.record("L1", self.server)
        self.rules.record("L2", self.carrier)
        self.assertEqual(len(self.rules.active), 2)

    def test_bad_evidence_drops_previous_plan(self):
        for invalid in (
            dict(conditions=[["price", "le", 12000], ["memory", "ge", 64]]),
            dict(conditions=[["price", "le", 10000]]),
            dict(conditions=[["price", "le", 10000]] * 2),
            dict(keep=["brand", "price"]),
            dict(keep=None),
            dict(sql="untrusted"),
        ):
            with self.subTest(invalid=invalid):
                self.rules.record("L1", self.server)
                self.assertEqual(self.rules.record("L1", dict(self.server, **invalid)), {"server": "A"})
                self.assertFalse(self.rules.history[-1]["accepted"])
                self.assertEqual(json.loads(self.rules.prune({}))["rules"], [])
                self.assertEqual(self.rules.reuse({})["contracts"], [])

    def test_stale_capacity_is_not_a_cross_table_guard(self):
        self.rules.record("L2", dict(self.carrier, conditions=[["weight", "le", 30]]))
        self.assertNotIn("L2", self.rules.active)
        self.assertEqual(json.loads(self.rules.guards({"execution": {
            "sql": [], "llm": [], "writes": [{"actual_rows": [{}]}]}}))["rules"], [])
