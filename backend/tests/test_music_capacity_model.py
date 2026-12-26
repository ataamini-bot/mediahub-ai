from pathlib import Path
import runpy


def test_50000_request_model_respects_queue_and_rate_limit():
    script = Path(__file__).resolve().parents[2] / "scripts" / "music_capacity_test.py"
    simulate = runpy.run_path(str(script))["simulate"]
    for workers in (1, 16, 24):
        for hit in (0, 80):
            result = simulate(50000, workers, 24, hit, 19.75)
            assert result["completed_after_drain"] + result["queue_rejected"] + result["pacing_rejected"] == 50000
            assert result["peak_active"] <= 40
            assert result["mock_provider_calls"] <= 17300  # a few queued requests finish beyond 24h
    assert simulate(50000, 16, 24, 80, 19.75)["completed_after_drain"] == 50000
    assert simulate(50000, 16, 8, 80, 19.75)["completed_after_drain"] < 50000
