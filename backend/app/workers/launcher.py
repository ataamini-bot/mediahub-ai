"""Reserve one pool for short tasks/recognition while downloads are busy."""
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


def available_memory_mib():
    """Use the smaller of host available memory and cgroup headroom."""
    try:
        host = next(int(line.split()[1]) // 1024 for line in Path("/proc/meminfo").read_text().splitlines()
                    if line.startswith("MemAvailable:"))
    except (OSError, ValueError, StopIteration):
        return 0
    for limit_path, usage_path in (("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory.current"),
                                  ("/sys/fs/cgroup/memory/memory.limit_in_bytes", "/sys/fs/cgroup/memory/memory.usage_in_bytes")):
        try:
            limit = Path(limit_path).read_text().strip()
            if limit != "max":
                usage = int(Path(usage_path).read_text().strip())
                host = min(host, max(0, (int(limit)-usage) // 1024**2))
        except (OSError, ValueError):
            continue
    return host


def guarded_music_processes(requested, available_mib, download_processes=2):
    # Keep one existing tools process; reserve 768 MiB for other services and
    # budget 384 MiB for each additional music child, plus 256 MiB per
    # download child that will be started by this launcher. Not a hard limit.
    reserve = 768 + 256 * download_processes
    return min(max(1, int(requested)), 1 + max(0, (available_mib - reserve) // 384))


def commands(download_processes, music_processes=1):
    base = [sys.executable, "-m", "celery", "-A", "app.workers.celery_app", "worker",
            "--loglevel=INFO", "--prefetch-multiplier=1"]
    return [base + ["--queues=downloads", f"--concurrency={download_processes}", f"--autoscale={download_processes},1", "--hostname=downloads@%h"],
            base + ["--queues=music,celery", f"--concurrency={music_processes}", "--max-memory-per-child=524288", "--hostname=tools@%h"]]


def main():
    from app.services.source_capacity import configuration
    config = configuration()
    count = config["downloads.worker_processes"]
    requested = config["downloads.music_worker_processes"]
    music_count = guarded_music_processes(requested, available_memory_mib(), count)
    logging.getLogger(__name__).warning("Music workers: requested=%s effective=%s", requested, music_count)
    children = []
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True
        for child in children:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGTERM)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        for command in commands(count, music_count):
            children.append(subprocess.Popen(command, start_new_session=True))
        while not stopping and all(child.poll() is None for child in children):
            time.sleep(0.5)
    finally:
        stop()
        deadline = time.monotonic() + 45
        for child in children:
            try:
                child.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait()
    return 0 if stopping and all(child.returncode == 0 for child in children) else 1


if __name__ == "__main__":
    raise SystemExit(main())
