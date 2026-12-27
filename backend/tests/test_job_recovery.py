"""Local Redis/DB and OS locks only. No providers or Telegram delivery."""
from datetime import datetime, timedelta, timezone
import json
import os
from uuid import uuid4
from unittest.mock import Mock

import pytest

from app.services import job_recovery as recovery
from app.services import download_capacity as capacity
from app.models.download_job import DownloadJob, DownloadJobStatus as Status
from app.db.session import AsyncSessionLocal
from tests.test_download_capacity import traffic, request


def test_execution_lock_is_not_recoverable_until_released(tmp_path,monkeypatch):
    monkeypatch.setenv("DOWNLOAD_DIR",str(tmp_path))
    with recovery.execution_lock("download",123) as running:
        assert running
        with recovery.execution_lock("download",123,recovery=True) as found:
            assert not found
    with recovery.execution_lock("download",123,recovery=True) as found:
        assert found
    uid=uuid4()
    with recovery.execution_lock("music",uid.hex) as running:
        assert running
        with recovery.execution_lock("music",str(uid),recovery=True) as found:
            assert not found


@pytest.mark.skipif(os.getenv("RUN_REDIS_INTEGRATION")!="1",reason="isolated Redis needed")
def test_real_celery_messages_and_unacked_are_detected(monkeypatch):
    from app.workers.tasks.download import download_task
    from app.workers.tasks.media_tools import run_tool
    # Fresh isolated Redis; tasks are never consumed.
    uid=uuid4()
    download_task.apply_async(args=[987654321],priority=5)
    run_tool.apply_async(args=[str(uid)])
    try:
        found=recovery.broker_inventory()
        assert "987654321" in found["download"] and str(uid) in found["music"]
        with recovery.storage() as client:
            key="downloads\x06\x165"
            value=client.lpop(key)
            assert value
            client.hset("unacked","synthetic",json.dumps([json.loads(value),"downloads","downloads"]))
        found=recovery.broker_inventory()
        assert "987654321" in found["download"]
        monkeypatch.setattr(recovery,"MAX_MESSAGES",0)
        assert recovery.broker_inventory() is None
    finally:
        with recovery.storage() as client:
            client.delete(*recovery.QUEUES,"unacked")


@pytest.mark.asyncio
async def test_stale_pending_is_not_republished_if_present_in_broker(traffic,monkeypatch):
    job=await request(traffic,0)
    async with AsyncSessionLocal() as db:
        row=await db.get(DownloadJob,job.id)
        row.enqueued_at=datetime.now(timezone.utc)-timedelta(minutes=5)
        await db.commit()
    monkeypatch.setattr(recovery,"broker_inventory",lambda:{"download":{str(job.id)},"music":set()})
    before=traffic.queued.call_count
    await capacity.recover_pending_downloads()
    assert traffic.queued.call_count==before
    async with AsyncSessionLocal() as db:
        row=await db.get(DownloadJob,job.id)
        assert row.status==Status.PENDING
        row.enqueued_at=datetime.now(timezone.utc)-timedelta(minutes=5)
        await db.commit()
    monkeypatch.setattr(recovery,"broker_inventory",lambda:None)
    await capacity.recover_pending_downloads()
    assert traffic.queued.call_count==before


@pytest.mark.asyncio
async def test_stale_processing_released_only_after_execution_ends(traffic,monkeypatch,tmp_path):
    monkeypatch.setenv("DOWNLOAD_DIR",str(tmp_path))
    job=await request(traffic,0)
    now=datetime.now(timezone.utc)
    async with AsyncSessionLocal() as db:
        row=await db.get(DownloadJob,job.id)
        row.status=Status.PROCESSING
        row.updated_at=now-timedelta(hours=1)
        await db.commit()
    with recovery.execution_lock("download",job.id) as acquired:
        assert acquired
        async with AsyncSessionLocal() as db:
            await db.run_sync(lambda s: recovery.recover_processing_downloads(s,now=now))
            await db.commit()
            row=await db.get(DownloadJob,job.id)
            assert row.status==Status.PROCESSING
    async with AsyncSessionLocal() as db:
        await db.run_sync(lambda s: recovery.recover_processing_downloads(s,now=now))
        await db.commit()
        row=await db.get(DownloadJob,job.id)
        assert row.status==Status.FAILED and row.error_message=="worker_interrupted"
        assert not row.delivered_at
    assert traffic.queued.call_count==1


@pytest.mark.asyncio
async def test_music_wait_does_not_expire_recent_processing(traffic,monkeypatch,tmp_path):
    from app.models.media_tool import MediaToolRequest
    from app.services.media_tools import sweep_tools
    monkeypatch.setenv("DOWNLOAD_DIR",str(tmp_path))
    now=datetime.now(timezone.utc)
    recent,old,active=uuid4(),uuid4(),uuid4()
    async with AsyncSessionLocal() as db:
        for i,started in [(recent,now-timedelta(minutes=1)),(old,now-timedelta(minutes=20)),(active,now-timedelta(minutes=20))]:
            db.add(MediaToolRequest(id=i,user_id=traffic.users[0].id,kind="music",status="processing",
                created_at=now-timedelta(minutes=30),started_at=started,options={}))
        await db.commit()
    with recovery.execution_lock("music",str(active)) as acquired:
        assert acquired
        async with AsyncSessionLocal() as db:
            await db.run_sync(lambda s:sweep_tools(s,now=now))
            await db.commit()
            assert (await db.get(MediaToolRequest,recent)).status=="processing"
            assert (await db.get(MediaToolRequest,active)).status=="processing"
            assert (await db.get(MediaToolRequest,old)).status=="uncertain"


def _hold_worker_lock(connection):
    with recovery.execution_lock("download",7654321) as acquired:
        connection.send(acquired)
        connection.recv()


def test_killed_worker_releases_os_lock(tmp_path,monkeypatch):
    import multiprocessing
    monkeypatch.setenv("DOWNLOAD_DIR",str(tmp_path))
    ctx=multiprocessing.get_context("fork")
    parent,child=ctx.Pipe()
    worker=ctx.Process(target=_hold_worker_lock,args=(child,))
    worker.start()
    try:
        assert parent.poll(5) and parent.recv()
        with recovery.execution_lock("download",7654321,recovery=True) as acquired:
            assert not acquired
        worker.kill()
        worker.join(timeout=5)
        assert not worker.is_alive()
        with recovery.execution_lock("download",7654321,recovery=True) as acquired:
            assert acquired
    finally:
        if worker.is_alive():
            worker.kill()
            worker.join()
        parent.close(); child.close()


@pytest.mark.asyncio
async def test_replayed_music_submission_does_not_publish_again(monkeypatch):
    from app.api import media_tools as api
    from app.services import media_tools
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    row=SimpleNamespace(status="pending")
    monkeypatch.setattr(api,"enforce_media_rate",AsyncMock())
    monkeypatch.setattr(api,"submit",AsyncMock(return_value=(row,False)))
    monkeypatch.setattr(api,"present",lambda _:{"status":"pending"})
    publish=Mock()
    monkeypatch.setattr(media_tools,"publish_tool",publish)
    result=await api.start(api.ToolSubmit(request_id=uuid4(),telegram_id=42,kind="music"),db=None)
    assert result=={"status":"pending"}
    publish.assert_not_called()


def test_recovery_report_includes_aggregate_only():
    from app.monitoring.capacity_report import format_report
    from tests.test_capacity_monitoring import sample
    row=sample()
    row["recovery_utc_today"]={"downloads_republished":3,"music_republished":4}
    row["interrupted_downloads"]=2
    text=format_report({}, {}, row)
    assert "دانلود 3 | موزیک 4" in text and "۶۰ دقیقه): 2" in text
