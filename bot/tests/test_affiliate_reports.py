import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from aiogram.types import Message

from app.handlers import affiliates
from app.middleware.interface import ui_language
from tests.test_admin_navigation import ui
from tests.test_affiliates import api, ITEM


def performance(**changes):
    totals = {"joins": 2, "converted": 1, "conversion_pct": "50.00", "buyers": 3,
              "approved": 5, "repeat": 4, "first": 1, "renewals": 2, "upgrades": 1,
              "commissioned": 1, "uncommissioned": 4, "pending": 1, "rejected": 2,
              "cancelled": 3, "open_orders": 0}
    for currency in ("irt", "usdt"):
        for key in ("sales", "credit", "renewal", "commission", "after"):
            totals[f"{key}_{currency}"] = "0"
    totals.update(sales_irt="123456", after_irt="123450", commission_irt="6")
    return {"start": None, "end": "2025-01-31", "totals": totals, "name": ITEM["name"], **changes}


def buttons(ui):
    return [b.callback_data for row in ui.answer.await_args.kwargs["reply_markup"].inline_keyboard for b in row]


def test_dashboard_and_custom_dates_are_bound_to_the_selected_partner(ui, api):
    async def exercise():
        await ui.dispatch(callback="affiliate:view:11")
        assert "affiliate:report:11:all" in buttons(ui)
        api.return_value = performance()
        await ui.dispatch(callback="affiliate:report:11:all")
        assert api.await_args.args == ("GET", "/admin/affiliates/11/performance?actor_telegram_id=12345&period=all")
        text = ui.answer.await_args.args[0]
        assert "50%" in text and "123,456" in text and "&lt;sample&gt;" in text
        assert {f"affiliate:report:11:{p}" for p in ("all", "7d", "30d", "today", "custom")} <= set(buttons(ui))
        await ui.dispatch(callback="affiliate:report:11:custom")
        api.reset_mock()
        await ui.dispatch(text="2025-02-01 2025-01-02")
        api.assert_not_awaited()
        api.return_value = performance(start="2025-01-01")
        await ui.dispatch(text="۲۰۲۵/۰۱/۰۱ ۲۰۲۵/۰۱/۳۱")
        assert "period=custom&start=2025-01-01&end=2025-01-31" in api.await_args.args[1]
        assert "affiliate:xlsx:11:2025-01-01:2025-01-31" in buttons(ui)
        assert await ui.state.get_state() is None
    asyncio.run(exercise())


def test_export_uses_verified_admin_and_exact_dates(ui, api, monkeypatch):
    async def exercise():
        session = MagicMock()
        response = SimpleNamespace(status=200, read=AsyncMock(return_value=b"PK-test"))
        session.get.return_value.__aenter__.return_value = response
        factory = MagicMock()
        factory.return_value.__aenter__.return_value = session
        # Do not replace aiohttp for unrelated runtime configuration requests.
        monkeypatch.setattr(affiliates, "aiohttp", SimpleNamespace(
            ClientSession=factory, ClientTimeout=MagicMock(), ClientError=Exception))
        send = AsyncMock()
        monkeypatch.setattr(Message, "answer_document", send)
        action = "affiliate:xlsx:11:2025-01-01:2025-01-31"
        await ui.dispatch(callback=action)
        assert session.get.call_args.args[0].endswith("/admin/affiliates/11/performance")
        assert session.get.call_args.kwargs["params"] == {"output": "xlsx", "actor_telegram_id": "12345",
            "period": "custom", "start": "2025-01-01", "end": "2025-01-31", "language": "fa"}
        assert send.await_args.args[0].filename == "affiliate-11-2025-01-01_2025-01-31.xlsx"
        affiliates.get_admin_context.return_value = {"is_admin": True, "permissions": ["payments.view"]}
        await ui.dispatch(callback=action)
        await ui.dispatch(callback="affiliate:report:11:all")
        api.assert_not_awaited()
        send.assert_awaited_once()
        session.get.assert_called_once()
    asyncio.run(exercise())


def test_empty_cohort_does_not_display_misleading_zero_percent_in_english():
    token = ui_language.set("en")
    try:
        data = performance()
        data["totals"].update(joins=0, converted=0, conversion_pct=None)
        text = affiliates.report_text(data)
        assert "Converted by period end: 0 (—)" in text and "Renewals: 2" in text
    finally:
        ui_language.reset(token)
