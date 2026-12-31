"""Offline capacity model. No network, DB, Telegram, media, or production queue access.

Models a finite admission queue, shared recognition pacing, a worker pool and
cache. Results are hypothetical, not load-test evidence or SLA guarantees.
"""
import argparse
import heapq
import json
import math
import random

DAY = 86400.0


def arrivals(requests, peak_fraction=0.0, peak_hours=2):
    if not peak_fraction:
        return (i * DAY / requests for i in range(requests))
    peak_count = round(requests * peak_fraction)
    regular_count = requests - peak_count
    peak_duration = peak_hours * 3600
    return iter([i * peak_duration / max(1, peak_count) for i in range(peak_count)] +
                [peak_duration + i * (DAY-peak_duration) / max(1, regular_count)
                 for i in range(regular_count)])


def simulate(*, requests=50000, workers=1, queue_limit=40, interval_ms=5000,
             cache_hit=0.7, calls_per_miss=1, miss_local_seconds=10.0,
             call_seconds=1.0, hit_seconds=0.25, peak_fraction=0.0,
             peak_hours=2, seed=7):
    if requests < 1 or workers < 1 or queue_limit < workers or interval_ms < 1 or calls_per_miss < 1:
        raise ValueError("positive requests, workers, interval and calls; queue >= workers required")
    if requests > 1000000 or workers > 128 or calls_per_miss > 20:
        raise ValueError("simulation input too large")
    if not 0 <= cache_hit <= 1 or not 0 <= peak_fraction <= 1 or not 0 < peak_hours < 24:
        raise ValueError("invalid fractions or peak duration")
    if any(not math.isfinite(x) or x < 0 for x in (miss_local_seconds, call_seconds, hit_seconds)):
        raise ValueError("invalid service times")
    rng = random.Random(seed)
    ready = [0.0] * workers
    active = []
    next_call = 0.0
    admitted = rejected = paced_out = successes = finished_by_day = 0
    cache_hits = calls = peak_active = 0
    waits = []
    latencies = []
    interval = interval_ms / 1000
    for arrival in arrivals(requests, peak_fraction, peak_hours):
        hit = rng.random() < cache_hit
        while active and active[0] <= arrival:
            heapq.heappop(active)
        if len(active) >= queue_limit:
            rejected += 1
            continue
        admitted += 1
        start = max(heapq.heappop(ready), arrival)
        waits.append(start-arrival)
        finish = start
        ok = True
        if hit:
            cache_hits += 1
            finish += hit_seconds
        else:
            # One request's calls are booked in order. This simplified shared
            # scheduler is intentionally not an emulator of Redis/Celery.
            for _ in range(calls_per_miss):
                call_at = max(finish, next_call)
                if call_at-finish >= 15:
                    finish += 15
                    paced_out += 1
                    ok = False
                    break
                next_call = call_at + interval
                calls += 1
                finish = call_at + call_seconds
            if ok:
                finish += miss_local_seconds
        heapq.heappush(ready, finish)
        heapq.heappush(active, finish)
        peak_active = max(peak_active, len(active))
        if ok:
            successes += 1
            if finish <= DAY:
                finished_by_day += 1
            latencies.append(finish-arrival)
    def p95(values):
        return round(sorted(values)[math.ceil(len(values)*.95)-1], 2) if values else None
    theoretical_calls = math.ceil(DAY / interval)
    return {
        "requests": requests, "workers": workers, "queue_limit": queue_limit,
        "recognition_interval_ms": interval_ms,
        "assumed_cache_hit_percent": round(cache_hit*100, 2),
        "calls_per_miss": calls_per_miss, "peak_fraction": peak_fraction,
        "peak_hours": peak_hours if peak_fraction else None,
        "admitted": admitted, "queue_rejected": rejected, "pacing_timeout": paced_out,
        "simulated_success": successes, "simulated_success_by_day_end": finished_by_day,
        "simulated_success_percent": round(successes*100/requests, 2),
        "admitted_cache_hits": cache_hits, "simulated_provider_calls": calls,
        "peak_active": peak_active, "queue_wait_p95_seconds": p95(waits),
        "success_latency_p95_seconds": p95(latencies),
        "provider_calls_per_day_theoretical": theoretical_calls,
        "minimum_cache_hit_percent_for_provider_budget": round(
            100*max(0, 1-theoretical_calls/(requests*calls_per_miss)), 2),
        "scope": "offline hypothetical recognition only; no external provider or Telegram calls",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", type=int, default=50000)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--queue-limit", type=int, default=40)
    parser.add_argument("--interval-ms", type=int, default=5000)
    parser.add_argument("--cache-hit", type=float, default=.7)
    parser.add_argument("--calls-per-miss", type=int, default=1)
    parser.add_argument("--miss-local-seconds", type=float, default=10)
    parser.add_argument("--call-seconds", type=float, default=1)
    parser.add_argument("--hit-seconds", type=float, default=.25)
    parser.add_argument("--peak-fraction", type=float, default=0)
    parser.add_argument("--peak-hours", type=float, default=2)
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()
    print(json.dumps(simulate(**vars(args)), indent=2))


if __name__ == "__main__":
    main()
