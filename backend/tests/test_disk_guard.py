"""Simulated disk pressure: never allocate large files or call a provider."""
from collections import namedtuple
import errno
from pathlib import Path
from unittest.mock import Mock, AsyncMock

import pytest

from app.services import disk_guard as guard
from app.services.download_access import DownloadAccessError
from app.models.download_job import DownloadJobStatus as Status

Usage = namedtuple("Usage", "total used free")
GIB = 1024**3


def fake_usage(monkeypatch, free, total=30*GIB):
    monkeypatch.setattr(guard.shutil, "disk_usage", lambda _: Usage(total, total-free, free))


def test_reserve_and_recovery(monkeypatch,tmp_path):
    monkeypatch.delenv("MEDIAHUB_DISK_RESERVE_MIB", raising=False)
    fake_usage(monkeypatch, 4*GIB)
    assert guard.status(tmp_path/"not-yet-created")["reserve_bytes"] == 3*GIB
    guard.require_space(tmp_path, needed=512*guard.MIB)
    with pytest.raises(guard.DiskPressure):
        guard.require_space(tmp_path, needed=GIB)
    fake_usage(monkeypatch, 2*GIB)
    with pytest.raises(DownloadAccessError) as exc:
        guard.require_space(tmp_path)
    assert exc.value.status_code == 503 and exc.value.detail()["code"] == guard.CODE
    fake_usage(monkeypatch, 5*GIB)
    guard.require_space(tmp_path)
    assert guard.status(tmp_path)["accepting"]


def test_minimum_and_bad_setting(monkeypatch,tmp_path):
    fake_usage(monkeypatch, 3*GIB,total=8*GIB)
    monkeypatch.setenv("MEDIAHUB_DISK_RESERVE_MIB","invalid")
    assert guard.status(tmp_path)["reserve_bytes"] == 2*GIB
    monkeypatch.setenv("MEDIAHUB_DISK_RESERVE_MIB","0")
    assert guard.status(tmp_path)["reserve_bytes"] == (8*GIB+9)//10


def test_unreadable_filesystem_fails_closed(monkeypatch,tmp_path):
    monkeypatch.setattr(guard.shutil,"disk_usage",Mock(side_effect=OSError("test")))
    assert guard.status(tmp_path) == {"available":False,"accepting":False}
    with pytest.raises(guard.DiskPressure):
        guard.require_space(tmp_path)


@pytest.mark.parametrize("exc",[OSError(errno.ENOSPC,"test"), OSError(errno.EDQUOT,"test"),
                               RuntimeError("ERROR: media_disk_busy"),RuntimeError("No space left on device")])
def test_local_pressure_is_not_provider_error(exc):
    assert guard.is_pressure(exc)
    assert not guard.is_pressure(RuntimeError("HTTP 429"))


def test_worker_progress_checks_disk_but_cancel_wins(monkeypatch,tmp_path):
    from app.workers.tasks import download
    monkeypatch.setattr(download,"DOWNLOAD_DIR",tmp_path)
    fake_usage(monkeypatch, 2*GIB)
    monkeypatch.setattr(download,"_get_job_status",lambda _:Status.PROCESSING)
    with pytest.raises(guard.DiskPressure):
        download._check_job_control(123)
    monkeypatch.setattr(download,"_get_job_status",lambda _:Status.PAUSED)
    with pytest.raises(download.DownloadPausedError):
        download._check_job_control(123)
    monkeypatch.setattr(download,"_get_job_status",lambda _:Status.CANCELLED)
    with pytest.raises(download.DownloadCancelledError):
        download._check_job_control(123)


def test_capacity_report_disk_status():
    from app.monitoring.capacity_report import format_report
    from tests.test_capacity_monitoring import sample
    s=sample()
    s["disk_guard"]={"available":True,"accepting":False,"free_bytes":2*GIB,"reserve_bytes":3*GIB}
    report=format_report({}, {}, s)
    assert "2048 MiB" in report and "3072 MiB" in report and "متوقف" in report
