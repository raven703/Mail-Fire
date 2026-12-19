"""Small deterministic tests without Django, services or model artifacts."""
import random
import unittest

from records.ueba_engine import default_detectors, forest_signals, path_adjustment, robust_bound, statistical_signals, vector


class UebaEngineTests(unittest.TestCase):
    def test_vectors_ignore_incoming_and_forest_degenerate_samples(self):
        row = {"outgoing": 10, "external_contacts": 2, "new_external_known": True}
        self.assertEqual(vector(row), vector({**row, "incoming_spam": 1000, "incoming": 1000}))
        self.assertEqual(forest_signals(row, [row] * 30)[1]["status"], "insufficient_variation")
        self.assertEqual(forest_signals({**row, "peer_overflow": True}, [row] * 30)[0], [])

    def test_cold_start_manual_and_combined(self):
        config = default_detectors()
        sample = {"outgoing": 500}
        self.assertEqual(statistical_signals(sample, [], config)[0], [])
        config["outgoing"].update(mode="manual", threshold=100)
        self.assertEqual(statistical_signals(sample, [], config)[0][0]["detector"], "outgoing")
        config["outgoing"]["mode"] = "combined"
        self.assertEqual(statistical_signals(sample, [], config)[0][0]["details"]["reference"], "manual")

    def test_legitimate_repeated_bulk_activity_and_single_spike(self):
        repeated = [{"outgoing": 10}] * 20 + [{"outgoing": 1000}] * 4
        self.assertGreaterEqual(robust_bound(repeated, "outgoing", "medium")["threshold"], 1000)
        single = [{"outgoing": 10}] * 30 + [{"outgoing": 1000}]
        self.assertLess(robust_bound(single, "outgoing", "medium")["threshold"], 1000)
        self.assertEqual(statistical_signals({"outgoing": 10, "incoming_spam": 10000}, single, default_detectors())[0], [])

    def test_forest_deterministic_cpu_and_cold_start(self):
        rng = random.Random(1)
        reference = []
        for i in range(90):
            bulk = i % 2
            ext = (2 if bulk else 3) + rng.randrange(3)
            reference.append({"outgoing": (1000 if bulk else 15) + rng.randrange(-5, 6),
                "external_outgoing": ext, "external_contacts": ext,
                "new_external": 1 + rng.randrange(2), "new_external_known": True,
                "attachment_bytes": (100000 if bulk else 5000000) + rng.randrange(1000),
                "off_hours": rng.randrange(3), "dlp": 0})
        normal = reference[5]
        extreme = {**normal, "outgoing": 3000, "external_outgoing": 1200, "external_contacts": 1000,
                   "new_external": 800, "attachment_bytes": 60000000, "off_hours": 150, "dlp": 10}
        self.assertEqual(path_adjustment(2), 1.0)
        self.assertEqual(forest_signals(extreme, reference[:5])[0], [])
        normal_result = forest_signals(normal, reference)
        anomaly_result = forest_signals(extreme, reference)
        self.assertEqual(normal_result[1]["status"], "ready")
        self.assertGreater(anomaly_result[1]["raw_score"], normal_result[1]["raw_score"])
        self.assertEqual(anomaly_result, forest_signals(extreme, reference))
