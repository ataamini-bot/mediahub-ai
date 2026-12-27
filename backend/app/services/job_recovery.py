"""Conservative recovery: broker inventory plus shared-volume execution fencing."""
import base64
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import logging
import os
from uuid import UUID
from pathlib import Path

import redis
from sqlalchemy import select

from app.services.source_capacity import storage

logger = logging.getLogger(__name__)
MAX_MESSAGES = 2000
SHARDS = 256
STALE_DOWNLOAD = timedelta(minutes=30)
QUEUES = tuple(q + suffix for q in ("downloads", "music", "celery")
               for suffix in ("", *(f"\x06\x16{i}" for i in range(1,10))))
# Atomic, bounded inventory across Redis priority queues and unacked deliveries.
INVENTORY = """
local total = redis.call('HLEN', KEYS[#KEYS])
for i=1,#KEYS-1 do total=total+redis.call('LLEN',KEYS[i]) end
if total>tonumber(ARGV[1]) then return {0} end
local out={1}
for i=1,#KEYS-1 do
  for _,v in ipairs(redis.call('LRANGE',KEYS[i],0,-1)) do out[#out+1]=v end
end
for _,v in ipairs(redis.call('HVALS',KEYS[#KEYS])) do out[#out+1]=v end
return out
"""


def broker_inventory():
    """None means unknown; never blindly republish when inventory is incomplete."""
    try:
        with storage() as client:
            rows = client.eval(INVENTORY, len(QUEUES)+1, *QUEUES, "unacked", MAX_MESSAGES)
        if not rows or rows[0] != 1:
            return None
        found = {"download": set(), "music": set()}
        for raw in rows[1:]:
            msg = json.loads(raw)
            if isinstance(msg,list):  # Kombu unacked envelope
                msg=msg[0]
            task=(msg.get("headers") or {}).get("task")
            kind={"mediahub.download":"download","media_tools.run":"music"}.get(task)
            if kind:
                body=msg["body"]
                if (msg.get("properties") or {}).get("body_encoding")=="base64":
                    body=base64.b64decode(body, validate=True)
                args=json.loads(body)[0]
                found[kind].add(str(args[0]))
        return found
    except (redis.RedisError,OSError,ValueError,TypeError,KeyError,IndexError,AttributeError):
        return None


def _lock_path(kind, identity):
    root=Path(os.getenv("DOWNLOAD_DIR","/app/downloads")).resolve()
    directory=root / ".recovery-locks"
    directory.mkdir(mode=0o700,parents=True,exist_ok=True)
    if directory.is_symlink():
        raise OSError("Unsafe recovery lock directory")
    # Fixed number of files, never unlink a lock inode. Hash collisions only
    # defer recovery, never exclude another normal execution.
    identity = str(UUID(str(identity))) if kind == "music" else str(int(identity))
    shard=int.from_bytes(hashlib.sha256(f"{kind}:{identity}".encode()).digest()[:2],"big")%SHARDS
    return directory / f"{shard:03d}.lock"


@contextmanager
def execution_lock(kind, identity, *, recovery=False):
    """Shared during execution; recovery requires nonblocking exclusive access."""
    fd=None
    acquired=False
    try:
        try:
            fd=os.open(_lock_path(kind,identity),os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB if recovery else fcntl.LOCK_SH)
            acquired=True
        except OSError:
            # Unknown lock state must not permit recovery or unguarded execution.
            pass
        yield acquired
    finally:
        if fd is not None:
            os.close(fd)


def recover_processing_downloads(session, *, now=None, limit=50):
    """Release clearly abandoned processing rows, never replay upstream work."""
    from app.models.download_job import DownloadJob, DownloadJobStatus as Status
    now=now or datetime.now(timezone.utc)
    rows=session.scalars(select(DownloadJob).where(DownloadJob.status==Status.PROCESSING,
        DownloadJob.updated_at < now-STALE_DOWNLOAD).order_by(DownloadJob.updated_at)
        .limit(limit).with_for_update(skip_locked=True)).all()
    changed=0
    for row in rows:
        with execution_lock("download",row.id,recovery=True) as acquired:
            if not acquired:
                continue
            row.status=Status.FAILED
            row.error_message="worker_interrupted"
            row.speed=row.eta=None
            session.flush()
            changed+=1
    return changed


def _stats_key():
    return "mediahub:recovery:v1:" + datetime.now(timezone.utc).date().isoformat()


def record(scope):
    try:
        with storage() as client:
            with client.pipeline() as pipe:
                pipe.hincrby(_stats_key(),scope,1)
                pipe.expire(_stats_key(),259200)
                pipe.execute()
    except (redis.RedisError,OSError):
        pass


def stats():
    try:
        with storage() as client:
            return {k:int(v) for k,v in client.hgetall(_stats_key()).items()}
    except (redis.RedisError,OSError,ValueError):
        return {"available":False}
