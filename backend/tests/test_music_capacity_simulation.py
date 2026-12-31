import unittest
from app.services.music_capacity_simulation import simulate


class SimulationTests(unittest.TestCase):
    def test_accounting(self):
        r = simulate(requests=50000, workers=1, cache_hit=.7)
        self.assertEqual(r["admitted"]+r["queue_rejected"], r["requests"])
        self.assertEqual(r["simulated_success"]+r["pacing_timeout"], r["admitted"])
        self.assertLessEqual(r["peak_active"], r["queue_limit"])
        self.assertEqual(r["provider_calls_per_day_theoretical"], 17280)
        self.assertEqual(r["minimum_cache_hit_percent_for_provider_budget"], 65.44)

    def test_all_cache(self):
        r = simulate(requests=50000, cache_hit=1)
        self.assertEqual(r["simulated_success"],50000)
        self.assertEqual(r["simulated_provider_calls"],0)
        self.assertEqual(r["queue_rejected"],0)

    def test_two_calls_requires_more_cache(self):
        r = simulate(requests=50000, calls_per_miss=2)
        self.assertEqual(r["minimum_cache_hit_percent_for_provider_budget"],82.72)

    def test_peak_and_queue(self):
        r = simulate(requests=50000, peak_fraction=.25, cache_hit=0)
        self.assertGreater(r["queue_rejected"],0)
        self.assertLessEqual(r["peak_active"],40)

    def test_reproducibility(self):
        self.assertEqual(simulate(requests=1000),simulate(requests=1000))

    def test_invalid_inputs(self):
        with self.assertRaises(ValueError):
            simulate(workers=2,queue_limit=1)
        with self.assertRaises(ValueError):
            simulate(cache_hit=1.1)

if __name__ == "__main__":
    unittest.main()
