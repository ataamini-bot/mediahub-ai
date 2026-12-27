"""Monitoring tests: no network or Telegram messages."""
from types import SimpleNamespace
from unittest.mock import Mock, AsyncMock
from contextlib import nullcontext
import os

import pytest

from app.monitoring import capacity_report as c, resources as r, health_monitor as h
from app.services.operations import MONITOR_DEFAULTS, CAPACITY_MONITOR_KEYS, validate_operation
from app.api import operations


def thresholds():
    return {k:v[0] for k,v in MONITOR_DEFAULTS.items()}


def sample(active=0, cooldown=0):
    return {"observed_at":"2026-01-01T00:00:00+00:00", "window_minutes":60,
            "music":{"active":active,"limit":40,"pending":active,"oldest_wait_seconds":0,
                     "submitted":3,"completed":2,"failed":1,"error_samples":3,"error_percent":33.3},
            "downloads":{"active":0,"pending":0,"oldest_wait_seconds":0,"submitted":2,"completed":2,
                         "failed":0,"error_samples":2,"error_percent":0},
            "shared_active":active,"shared_limit":200,"broker":{"music":active,"downloads":0,"celery":0},
            "cache_utc_today":{"entries":1,"recognition_attempt":3,"identity_hit":4},
            "music_errors":{"music_not_found":1},"shazam_cooldown_seconds":cooldown}


ROUTES={"enabled":True,"chat_id":-100123,"topics":{"monitoring":10}}


def test_queue_reads_all_priority_buckets(monkeypatch):
    keys=[]
    pipe=SimpleNamespace(llen=lambda k: keys.append(k),execute=lambda: list(range(30)))
    monkeypatch.setattr(r,"redis_client",lambda: nullcontext(SimpleNamespace(pipeline=lambda **kw: nullcontext(pipe))))
    assert r.queue_depths()=={"downloads":45,"music":145,"celery":245}
    assert "music\x06\x169" in keys and "downloads\x06\x165" in keys and len(keys)==30


@pytest.mark.parametrize("names,expected",[
    (["downloads@host","tools@host"],True), (["downloads@host"],False), (["tools@host"],False),([],False),
])
def test_both_pools_must_respond(monkeypatch,names,expected):
    monkeypatch.setattr(h.celery_app.control,"ping",lambda **kw:[{name:{"ok":"pong"}} for name in names])
    assert h._check_worker() is expected


def test_capacity_rules_and_report():
    cfg=thresholds()
    s=sample(32,60)
    status=c.checks(s,cfg)
    assert status["music_queue"][0] and status["shazam"][0]
    assert not status["music_errors"][0]  # minimum sample count
    s["music"]["error_samples"]=10
    assert c.checks(s,cfg)["music_errors"][0]
    assert "32/40" in c.format_report({"worker":True},{"ram":{"value":75}},s)
    assert "اطلاعات ظرفیت در دسترس نیست" in c.format_report({}, {}, None)


@pytest.mark.parametrize("key",sorted(CAPACITY_MONITOR_KEYS))
def test_settings_validation(key):
    default,minimum,maximum=MONITOR_DEFAULTS[key[8:]]
    assert validate_operation(key,default)==default
    with pytest.raises(ValueError):
        validate_operation(key,minimum-1)
    with pytest.raises(ValueError):
        validate_operation(key,maximum+1)
    with pytest.raises(ValueError):
        validate_operation(key,True)


def test_periodic_report_persistent_and_consolidated_alerts(monkeypatch,tmp_path):
    clock=[100000.]
    monkeypatch.setattr(c.time,"time",lambda:clock[0])
    monkeypatch.setattr(c.time,"monotonic",lambda:clock[0])
    src=[sample(32)]
    monkeypatch.setattr(c,"collect_capacity",lambda _:src[0])
    send=Mock(return_value=True)
    monkeypatch.setattr(c,"send_admin_notification",send)
    path=tmp_path/"capacity.json"
    cfg=thresholds()
    reporter=c.CapacityReporter(path)
    def tick(obj=reporter,routes=ROUTES):
        return obj.tick({}, {},cfg,routes,redis_healthy=True,postgres_healthy=True)
    tick()
    assert send.call_count==1 and send.call_args.kwargs["silent"]
    clock[0]+=60
    tick()
    assert send.call_count==2 and not send.call_args.kwargs["silent"]
    clock[0]+=60
    tick()
    assert send.call_count==2
    new=c.CapacityReporter(path)
    tick(new)
    clock[0]+=60
    tick(new)
    assert send.call_count==2
    src[0]=sample(0)
    clock[0]+=60; tick(new)
    clock[0]+=60; tick(new)
    assert send.call_count==3 and "بازیابی" in send.call_args.args[1]
    clock[0]+=3600; tick(new)
    assert send.call_count==4 and send.call_args.kwargs["silent"]
    assert send.call_args.kwargs["routes_override"]==ROUTES


def test_missing_topic_and_pg_outage(monkeypatch,tmp_path):
    collect=Mock(return_value=sample(cooldown=60))
    send=Mock(return_value=True)
    monkeypatch.setattr(c,"collect_capacity",collect)
    monkeypatch.setattr(c,"send_admin_notification",send)
    reporter=c.CapacityReporter(tmp_path/"state")
    cfg=thresholds()
    assert reporter.tick({}, {},cfg,{"enabled":True,"chat_id":-1,"topics":{}},
                         redis_healthy=True,postgres_healthy=False) is None
    collect.assert_not_called()
    reporter.tick({}, {},cfg,{"enabled":True,"chat_id":-1,"topics":{}},
                  redis_healthy=True,postgres_healthy=True)
    send.assert_not_called()


@pytest.mark.asyncio
async def test_virtual_capacity_settings_visible_without_write(monkeypatch):
    class Redis:
        @classmethod
        def from_url(cls,*args,**kwargs): return cls()
        async def __aenter__(self): return self
        async def __aexit__(self,*args): return None
        async def get(self,*args): return None
    monkeypatch.setattr(operations,"Redis",Redis)
    monkeypatch.setattr(operations,"actor",AsyncMock(return_value=SimpleNamespace(is_superadmin=True,permissions=set())))
    monkeypatch.setattr(operations,"notification_routes",AsyncMock(return_value=ROUTES))
    monkeypatch.setattr(operations,"ApplicationSettingsService",lambda db:SimpleNamespace(list_settings=AsyncMock(return_value=[])))
    result=await operations.operations(1,object())
    assert {row["key"] for row in result["settings"]}==CAPACITY_MONITOR_KEYS
    assert all(row["version"]==0 for row in result["settings"])


@pytest.mark.skipif(os.getenv("RUN_CAPACITY_MONITOR_INTEGRATION")!="1",reason="Disposable DB and Redis only")
def test_real_capacity_snapshot():
    from app.core.config import settings
    assert settings.app_env=="test" and ":55493/" in settings.database_url and ":56493/" in settings.redis_url
    capacity=c.collect_capacity(thresholds())
    assert capacity["music"]["submitted"]>=25000 and capacity["downloads"]["submitted"]>=25000
    assert capacity["shared_active"]==0 and set(capacity["broker"])=={"music","downloads","celery"}
    assert capacity["music"]["limit"]==40


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_CAPACITY_MONITOR_INTEGRATION")!="1",reason="Disposable DB only")
async def test_real_virtual_setting_create_version_and_audit():
    from sqlalchemy import select
    from app.core.config import settings
    from app.db.session import AsyncSessionLocal, engine
    from app.models.app_setting import ApplicationSetting
    from app.models.user import User
    from app.services.application_settings import ApplicationSettingsService, SettingConflict
    assert settings.app_env=="test" and ":55493/" in settings.database_url
    async with AsyncSessionLocal() as db:
        try:
            user=await db.scalar(select(User).limit(1))
            assert user is not None
            key="monitor.capacity_report_minutes"
            assert await db.scalar(select(ApplicationSetting).where(ApplicationSetting.key==key)) is None
            svc=ApplicationSettingsService(db)
            row=await svc.set_value(key=key,category="monitoring",value=0,is_sensitive=False,
                actor_user_id=user.id,actor_telegram_id=user.telegram_id,expected_version=0)
            assert row.version==1 and row.value_json==0
            with pytest.raises(SettingConflict):
                await svc.set_value(key=key,category="monitoring",value=60,is_sensitive=False,
                    actor_user_id=user.id,actor_telegram_id=user.telegram_id,expected_version=0)
        finally:
            await db.rollback()
    await engine.dispose()


def test_provider_outage_visible_and_separate_from_rate_limit():
    s = sample()
    s["provider_outage_seconds"] = {"shazamio": 60, "audd": 0}
    checks = c.checks(s, thresholds())
    assert checks["recognition_outage"][0]
    assert not checks["shazam"][0] and not checks["shared_queue"][0]
    assert "shazamio: 60" in c.format_report({}, {}, s)
    s["provider_outage_seconds"]["shazamio"] = 0
    assert not c.checks(s, thresholds())["recognition_outage"][0]
