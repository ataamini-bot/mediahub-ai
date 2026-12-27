"""Resource-aware Celery download pool. Never revoke work already in progress."""
import json
import logging
import os
from pathlib import Path
import tempfile
import time

from celery.worker.autoscale import Autoscaler
from app.services.disk_guard import status as disk_status
from app.workers.launcher import available_memory_mib

LOW_MIB = 512
GROW_MIB = 896
STABLE_SECONDS = 10
PROBE_SECONDS = 5
SNAPSHOT_SECONDS = 15
logger = logging.getLogger(__name__)


def snapshot_path():
    return Path(os.getenv("DOWNLOAD_DIR", "/app/downloads")) / ".mediahub-download-autoscale.json"


def read_snapshot():
    try:
        row = json.loads(snapshot_path().read_text())
        age = time.time() - float(row["observed_at"])
        if 0 <= age < 90:
            return row
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {"available": False}


def save_snapshot(row):
    # Shared media volume, not a Redis request in the consumer event loop.
    path = snapshot_path()
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".autoscale-", delete=False) as out:
            temporary = Path(out.name)
            json.dump(row, out)
        temporary.replace(path)
    except OSError:
        pass
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def resource_sample():
    memory = available_memory_mib()
    disk = disk_status()["accepting"]
    try:
        cores = len(os.sched_getaffinity(0))
        load = os.getloadavg()[0] / max(1, cores)
    except (OSError, AttributeError):
        load = None
    return memory, disk, load


class DownloadAutoscaler(Autoscaler):
    """Only the download pool uses --autoscale. Broker prefetch stays bounded.

    Grow one slot at a time after a stable resource sample; shrink one idle
    child when RAM is low. A busy pool may temporarily remain above target.
    The existing Celery/billiard task claims and queue policy are unchanged.
    """
    def __init__(self, *args, **kwargs):
        kwargs["keepalive"] = 10
        super().__init__(*args, **kwargs)
        self._sampled_at = None
        self._healthy_since = None
        self._last_grow = None
        self._last_shrink = None
        self._last_snapshot = None
        self._sample = (0, False, None)
        self.reason = "starting"

    def _resources(self, now):
        if self._sampled_at is None or now-self._sampled_at >= PROBE_SECONDS:
            self._sample = resource_sample()
            self._sampled_at = now
            memory, disk, load = self._sample
            if memory >= GROW_MIB and disk and (load is not None and load < 1):
                if self._healthy_since is None:
                    self._healthy_since = now
            else:
                self._healthy_since = None
        return self._sample

    def _maybe_scale(self, req=None):
        now = time.monotonic()
        memory, disk, load = self._resources(now)
        current = self.processes
        demand = min(self.max_concurrency, max(self.min_concurrency, self.qty))
        changed = False
        if memory < LOW_MIB:
            self.reason = "low_memory"
            if current > self.min_concurrency and (self._last_shrink is None or now-self._last_shrink >= PROBE_SECONDS):
                self._last_shrink = now
                try:
                    self.pool.shrink(1)  # billiard only selects inactive children
                    changed = True
                except ValueError:
                    self.reason = "low_memory_busy"
        elif not disk:
            self.reason = "disk_pressure"
        elif demand < current:
            self.reason = "idle"
            # Standard Celery idle scaling, with its grace period.
            previous = self.processes
            self.scale_down(current-demand)
            changed = previous != self.processes
        elif demand > current:
            if load is None or load >= 1:
                self.reason = "cpu_load"
            elif memory < GROW_MIB:
                self.reason = "memory_headroom"
            elif self._healthy_since is None or now-self._healthy_since < STABLE_SECONDS:
                self.reason = "stabilizing"
            elif self._last_grow is None or now-self._last_grow >= STABLE_SECONDS:
                self.scale_up(1)
                self._last_grow = now
                self.reason = "grown"
                changed = True
            else:
                self.reason = "growth_cooldown"
        else:
            self.reason = "at_demand"
        if changed or self._last_snapshot is None or now-self._last_snapshot >= SNAPSHOT_SECONDS:
            self._last_snapshot = now
            save_snapshot({"available": True, "observed_at": time.time(),
                           "current": self.processes, "maximum": self.max_concurrency,
                           "minimum": self.min_concurrency, "demand": demand,
                           "available_memory_mib": memory, "load_per_core": None if load is None else round(load, 2),
                           "reason": self.reason})
        return changed
