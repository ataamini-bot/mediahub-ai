from collections import namedtuple
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.handlers import conversion
from app.utils import disk_guard as guard
from app.utils.download_notice import source_notice

GIB = 1024**3
Usage = namedtuple("Usage", "total used free")


@pytest.mark.asyncio
async def test_upload_rejected_before_getfile(monkeypatch,tmp_path):
    monkeypatch.setattr(guard.shutil,"disk_usage",lambda _:Usage(30*GIB,28*GIB,2*GIB))
    bot=SimpleNamespace(get_file=AsyncMock())
    path=tmp_path/"upload"
    with pytest.raises(guard.DiskPressure):
        await conversion._download_telegram_file(bot,"synthetic",path,expected_size=1024)
    bot.get_file.assert_not_awaited()
    assert not path.exists()


def test_chunk_guard_stops_copy(monkeypatch,tmp_path):
    src=tmp_path/"src"; dst=tmp_path/"dst"
    src.write_bytes(b"x"*1024)
    monkeypatch.setattr(conversion,"require_space",Mock(side_effect=[None,guard.DiskPressure()]))
    with pytest.raises(guard.DiskPressure):
        conversion._copy_local_file(src,dst)
    assert src.read_bytes()==b"x"*1024 and dst.stat().st_size==0


def test_public_notice_bilingual():
    assert "temporarily busy" in source_notice(guard.DiskPressure(),"en")
    assert "ظرفیت سرور" in source_notice(guard.CODE,"fa")


@pytest.mark.asyncio
async def test_cover_blocks_before_network(monkeypatch, tmp_path):
    from app import main
    monkeypatch.setattr(main,"DOWNLOAD_DIR",tmp_path)
    monkeypatch.setattr(guard.shutil,"disk_usage",lambda _:Usage(30*GIB,28*GIB,2*GIB))
    monkeypatch.setattr(main.aiohttp,"ClientSession",Mock(side_effect=AssertionError("Must not fetch")))
    with pytest.raises(guard.DiskPressure):
        await main._download_cover_file("https://example.invalid/cover","synthetic")
