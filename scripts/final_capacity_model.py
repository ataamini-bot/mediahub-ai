#!/usr/bin/env python3
"""Offline discrete-event estimates, NOT measured worker/provider throughput.

Each arrival is an independent initial request; 50% of successful music
recognitions generate one additional delivery job in the download pool.
No external I/O, no production data, no actual media transfer.
"""
import argparse
import heapq
import json
from collections import Counter


def simulate(total, hours, music_workers, download_workers, *, music_share=50,
             hit_pct=80, hit_seconds=19.75, miss_seconds=20.85,
             download_seconds=30, followup_pct=50, music_limit=40,
             shared_limit=200, spacing=5):
    if not (total >= 1 and hours > 0 and music_workers >= 1 and download_workers >= 1
            and 0 <= music_share <= 100 and 0 <= hit_pct <= 100 and 0 <= followup_pct <= 100):
        raise ValueError("Invalid scenario")
    # Deterministic evenly spaced arrivals; independent permutations for cache
    # and follow-up patterns. The chosen cache ratio is an assumption only.
    end_window = hours * 3600
    events = []
    music_index = 0
    for i in range(total):
        music = (i*37 % 100) < music_share
        kind = "music" if music else "download"
        number = music_index if music else -1
        music_index += int(music)
        heapq.heappush(events, (i*end_window/total, 1, i, kind, False, number, ""))
    workers = {"music": [0.0]*music_workers, "download": [0.0]*download_workers}
    active, peak, outcome, initial = Counter(), Counter(), Counter(), Counter()
    origin, latencies = {}, []
    provider_next = 0.0
    calls = followups = last = 0
    while events:
        now, phase, i, kind, follow, n, result = heapq.heappop(events)
        last = max(last, now)
        if phase == 1:  # an arrival; a completion at the same time frees capacity first
            if follow:
                followups += 1
            else:
                origin[i] = now
                initial[kind] += 1
            if sum(active.values()) >= shared_limit or (kind == "music" and active[kind] >= music_limit):
                outcome["followup_queue_reject" if follow else kind+"_queue_reject"] += 1
                continue
            start = max(now, workers[kind][0])
            result = "completed"
            if kind == "music" and start-now >= 900:
                # The pending-request deadline is 15 min. It occupies an active
                # queue slot until then, but never consumes a worker.
                end = now+900
                result = "music_queue_expired"
            else:
                heapq.heappop(workers[kind])
                if kind == "music":
                    if (n*73 % 100) < hit_pct:
                        duration = hit_seconds
                    else:
                        first = start+8.5
                        provider = max(first, provider_next)
                        if provider-first >= 15:
                            duration = 23.5
                            result = "pacing_reject"
                        else:
                            calls += 1
                            provider_next = provider+spacing
                            duration = miss_seconds+provider-first
                else:
                    duration = download_seconds
                end = start+duration
                heapq.heappush(workers[kind], end)
            active[kind] += 1
            peak[kind] = max(peak[kind], active[kind])
            peak["combined"] = max(peak["combined"], sum(active.values()))
            heapq.heappush(events, (end, 0, i, kind, follow, n, result))
        else:
            active[kind] -= 1
            if result != "completed":
                outcome[result] += 1
            elif kind == "music" and (n*67 % 100) < followup_pct:
                heapq.heappush(events, (now, 1, i, "download", True, n, ""))
            else:
                outcome["completed"] += 1
                latencies.append(now-origin[i])
    assert sum(outcome.values()) == total
    latencies.sort()
    return dict(arrivals=total,hours=hours,initial=dict(initial),music_workers=music_workers,
                download_workers=download_workers,assumed_cache_pct=hit_pct,
                assumed_hit_s=hit_seconds,assumed_miss_s=miss_seconds,
                assumed_download_s=download_seconds,assumed_followup_pct=followup_pct,
                followup_jobs=followups,provider_calls=calls,outcome=dict(outcome),peak=dict(peak),
                p95_s=round(latencies[int(.95*(len(latencies)-1))],2) if latencies else None,
                end_after_window_s=round(max(0,last-end_window),2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--total",type=int,default=50000)
    args = parser.parse_args()
    for hours in (24,8):
        for share in (50,100):
            for m,d in ((1,1),(1,2),(4,4),(8,8),(16,12),(24,16)):
                for hit in (0,80):
                    print(json.dumps(simulate(args.total,hours,m,d,music_share=share,hit_pct=hit)),flush=True)


if __name__ == "__main__":
    main()
