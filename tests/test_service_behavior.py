import unittest

from service.domain import policy

from . import test_policy


class DispenserPointInTime(unittest.TestCase):
    setUp = test_policy.ServicePolicy.setUp
    bootstrap = test_policy.ServicePolicy.bootstrap

    def test_future_sensor_data_does_not_leak_into_earlier_scores(self):
        self.bootstrap()
        observation = {"event": "future", "kind": "capacity", "subject": "bottle-north",
                       "time": 126, "value": 2200, "details": {"key": "main", "contract": 2, "station": 1}}
        self.app.dispatch("record-signal", observation)
        query = {"key": "main", "slot": "bottle-north", "time": 125}
        older, _ = self.app.dispatch("explain-slot-capacity", query)
        current, _ = self.app.dispatch("explain-slot-capacity", query | {"time": 126})
        self.assertEqual(older["capacity_ml"], 400)
        self.assertEqual(current["capacity_ml"], 2200)

    def test_legacy_reader_discounts_unknown_units(self):
        self.bootstrap()
        config = self.config["policy"] | {"contract": 1}
        self.app.dispatch("stage-policy", self.config | {"policy": config})
        self.app.dispatch("publish-policy", {"key": "main", "revision": 2, "generation": 1, "reason": "reader rollback"})
        self.app.dispatch("record-signal", {"event": "ml", "kind": "capacity", "subject": "bottle-north",
                          "time": 115, "value": 3125, "details": {"key": "main", "contract": 2, "station": 1}})
        result, _ = self.app.dispatch("explain-slot-capacity", {"key": "main", "slot": "bottle-north", "time": 125})
        self.assertEqual((result["capacity_ml"], result["source"]), (400, "incompatible"))

    def test_requested_minimum_cannot_exceed_intended_pickup(self):
        with self.assertRaises(ValueError):
            policy.requested({"quantity_ml": 50, "product": 1, "minimum_ml": 60})
