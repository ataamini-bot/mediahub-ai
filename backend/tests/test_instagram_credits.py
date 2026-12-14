"""Exercise the billing contract without credentials, network or Telegram."""
import asyncio
from unittest.mock import AsyncMock, MagicMock, Mock

from fastapi import HTTPException
import httpx
import pytest

from app.api import instagram_backup as api
from app.services import instagram_credits as credits, admin_notifications, source_capacity
from app.services.admin_access import AdminAccessDenied


def read(monkeypatch, response):
    calls = []
    def handle(request):
        calls.append(request)
        assert request.method == "GET" and str(request.url) == credits.CREDITS_URL
        assert request.headers["authorization"] == "Bearer synthetic-secret"
        if isinstance(response, Exception):
            raise response
        return response

    client = httpx.Client
    def factory(**kwargs):
        assert not kwargs["trust_env"] and not kwargs["follow_redirects"]
        return client(transport=httpx.MockTransport(handle), **kwargs)
    monkeypatch.setattr(credits.httpx, "Client", factory)
    result = credits.read_balance("synthetic-secret")
    assert len(calls) == 1 and "synthetic-secret" not in repr(result)
    return result


@pytest.mark.parametrize("response,status", [
    (httpx.Response(200, json={"is_enabled": False}), "disabled"),
    (httpx.Response(401), "permission"),
    (httpx.Response(403), "permission"),
    (httpx.Response(302, headers={"Location": "https://example.invalid"}), "unavailable"),
    (httpx.Response(200, content=b"{" + b"x"*5000), "unavailable"),
    (httpx.Response(429), "unavailable"),
    (httpx.ReadTimeout("synthetic-secret"), "unavailable"),
    (httpx.Response(200, json={"is_enabled": True, "left_credits": 5100}), "unavailable"),
    (httpx.Response(200, json={"is_enabled": True, "included_credits": 5000,
                             "used_credits": 200, "left_credits": 5000}), "unavailable"),
    (httpx.Response(200, json={"is_enabled": True, "included_credits": 5000,
                             "used_credits": 4999, "left_credits": True}), "unavailable"),
])
def test_billing_errors_cannot_authorize_spending(monkeypatch, response, status):
    assert read(monkeypatch, response) == credits.Balance(status)


def test_real_shape_and_rounded_credit_response(monkeypatch):
    result = read(monkeypatch, httpx.Response(200, json={
        "is_enabled": True, "included_credits": 5000, "used_credits": 3, "left_credits": 4997}))
    assert result.left == 4997 and result.available(4100) == 4100


def test_balance_route_rechecks_admin_before_contact(monkeypatch):
    probe = Mock()
    monkeypatch.setattr(api.AdminAccessService, "require_permission", AsyncMock(side_effect=AdminAccessDenied()))
    monkeypatch.setattr(credits, "read_balance", probe)
    with pytest.raises(HTTPException) as error:
        asyncio.run(api.balances(12, AsyncMock()))
    assert error.value.status_code == 403
    probe.assert_not_called()


def test_alert_only_goes_to_monitoring_without_secrets_or_unknown_redis_values(monkeypatch):
    store = MagicMock()
    pipe = store.return_value.__enter__.return_value.pipeline.return_value.__enter__.return_value
    pipe.execute.return_value = ["low", "permission", "synthetic-secret", None, None]
    send = Mock()
    monkeypatch.setattr(source_capacity, "storage", store)
    monkeypatch.setattr(admin_notifications, "send_admin_notification", send)
    routes = {"enabled": True, "chat_id": -10012, "topics": {}}
    credits.flush_alerts(routes)
    send.assert_not_called()
    store.assert_not_called()
    routes["topics"]["monitoring"] = 42
    credits.flush_alerts(routes)
    topic, message = send.call_args.args
    assert topic == "monitoring" and "synthetic-secret" not in message and "حساب 2" in message
    assert send.call_args.kwargs["routes_override"] == routes
    assert send.call_args.kwargs["dedup_seconds"] > 0


def test_cache_suppresses_denials_but_never_grants_a_trigger(monkeypatch):
    store = MagicMock()
    cache = store.return_value.__enter__.return_value
    cache.get.side_effect = [None, "stop", "9999", None]
    probe = Mock(side_effect=[credits.Balance("ok", 4, 5000),
                              credits.Balance("ok", 100, 5000),
                              credits.Balance("permission")])
    monkeypatch.setattr(source_capacity, "storage", store)
    monkeypatch.setattr(credits, "read_balance", probe)
    assert credits.preflight("synthetic-secret").left == 4
    assert cache.set.call_args.kwargs["ex"] == 300
    assert credits.preflight("synthetic-secret").left <= credits.RESERVE
    assert probe.call_count == 1
    assert credits.preflight("synthetic-secret").left == 100
    assert credits.preflight("synthetic-secret").left is None
    assert cache.set.call_args.kwargs["ex"] == 30
    assert "synthetic-secret" not in str(cache.mock_calls)
