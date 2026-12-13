from datetime import date, datetime, timezone
from decimal import Decimal
from io import BytesIO
from xml.etree import ElementTree
from zipfile import ZipFile

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import update

from app.api.affiliates import router
from app.core.config import settings
from app.db.session import AsyncSessionLocal
from app.models.affiliate import Referral
from app.models.payment import Payment, PaymentStatus
from app.services.affiliate_report import performance, report_dates
from app.services.affiliates import AffiliateService
from app.services.payment import PaymentService
from app.services.payment_orders import PaymentOrderService
from tests.test_affiliates import campaign, setup_partner
from tests.test_coupons import records, create, funds, pay, start, submit
from tests.test_credit import quote


def client():
    app = FastAPI()
    app.include_router(router)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                             headers={"X-Internal-API-Key": settings.bot_backend_api_key})


@pytest.mark.asyncio
async def test_all_sales_survive_cap_without_cross_partner_leakage(campaign):
    r = campaign
    a = await setup_partner(r, buyers=(1, 2))
    b = await setup_partner(r, buyers=(3,), telegram_id=r.base+1)
    await funds(r, 1, "300")
    await funds(r, 2, "10")
    await funds(r, 3, "100")
    await create(r)
    await pay(r, await start(r))
    await pay(r, await quote(r))
    await pay(r, await quote(r, 2), 2)
    await pay(r, await quote(r, 3), 3)
    async with client() as api:
        async def stats(partner):
            res = await api.get(f"/admin/affiliates/{partner['id']}/performance",
                                params={"actor_telegram_id": r.admin.telegram_id})
            assert res.status_code == 200
            return res.json()["totals"]
        data = await stats(a)
        assert data["joins"] == data["buyers"] == data["first"] == 2
        assert data["approved"] == 3
        assert data["repeat"] == data["renewals"] == 1
        assert data["commissioned"] == 2 and data["uncommissioned"] == 1
        assert Decimal(data["sales_irt"]) == Decimal(data["credit_irt"]) == 180
        assert Decimal(data["commission_irt"]) == 10 and Decimal(data["after_irt"]) == 170
        assert Decimal(data["renewal_irt"]) == 100
        assert Decimal(data["sales_usdt"]) == Decimal("1.2345")
        assert Decimal(data["commission_usdt"]) == Decimal("0.1543")
        assert (await stats(b))["approved"] == 1


@pytest.mark.asyncio
async def test_rejected_receipts_pending_and_cancelled_or_open_orders_do_not_overlap(campaign):
    r = campaign
    a = await setup_partner(r, buyers=(1, 2))
    await create(r)
    order = await start(r, method="manual")
    async with AsyncSessionLocal() as db:
        await PaymentOrderService(db).cancel(order.id, r.users[1].telegram_id)
    payment = await submit(r, await start(r, method="manual"))
    async with AsyncSessionLocal() as db:
        await PaymentService(db).reject(payment_id=payment.id, admin_telegram_id=r.admin.telegram_id,
                                        reason="Not valid")
    await submit(r, await start(r, method="manual"))
    await quote(r, 2)
    async with AsyncSessionLocal() as db:
        partner = await AffiliateService(db).get(a["id"])
        totals = (await performance(db, partner, *report_dates("all"), daily=True))["totals"]
    assert totals["pending"] == totals["rejected"] == totals["open_orders"] == totals["cancelled"] == 1
    assert totals["approved"] == totals["buyers"] == totals["commissioned"] == 0
    assert Decimal(totals["conversion_pct"]) == 0


def test_tehran_date_selection_at_midnight():
    now = datetime(2026, 3, 31, 20, 30, tzinfo=timezone.utc)
    assert report_dates("today", now=now) == (date(2026, 4, 1), date(2026, 4, 1))
    assert report_dates("7d", now=now)[0] == date(2026, 3, 26)
    assert report_dates("30d", now=now)[0] == date(2026, 3, 3)
    with pytest.raises(ValueError):
        report_dates("custom", date(2026, 4, 1), date(2026, 4, 2), now)


@pytest.mark.asyncio
async def test_review_boundaries_cohort_and_daily_distinct_counts(campaign):
    r = campaign
    a = await setup_partner(r, buyers=(1, 2, 3))
    def moment(day, minute):
        return datetime(2025, 1, day, 20, minute, tzinfo=timezone.utc)

    def approved(user, reviewed, kind):
        return Payment(user_id=r.users[user].id, plan_id=r.plan.id, offer_code=r.plan.slug,
            status=PaymentStatus.APPROVED, payment_method="card", plan_name_snapshot="Plan",
            duration_days=30, amount=Decimal("70"), subscription_change_type=kind,
            created_at=moment(1, 29), reviewed_at=reviewed)

    async with AsyncSessionLocal() as db:
        for index, stamp in [(1, moment(1, 28)), (2, moment(1, 30)), (3, moment(2, 30))]:
            await db.execute(update(Referral).where(Referral.user_id == r.users[index].id).values(created_at=stamp))
        db.add_all([approved(1, moment(1, 29), "new"), approved(1, moment(1, 30), "upgrade"),
                    approved(1, moment(2, 30), "renewal"), approved(2, moment(2, 29), "new"),
                    approved(3, moment(3, 30), "new")])
        await db.flush()
        partner = await AffiliateService(db).get(a["id"])
        selected = (date(2025, 1, 2), date(2025, 1, 3))
        data = await performance(db, partner, *selected, daily=True)
        s = data["totals"]
        assert s == (await performance(db, partner, *selected))["totals"]
        assert s["joins"] == 2 and s["converted"] == 1 and Decimal(s["conversion_pct"]) == 50
        assert s["approved"] == 3 and s["buyers"] == 2 and s["first"] == 1
        assert s["upgrades"] == s["renewals"] == 1 and s["repeat"] == 2
        assert Decimal(s["sales_irt"]) == 210 and Decimal(s["renewal_irt"]) == 70
        assert [(d["date"], d["buyers"]) for d in data["daily"]] == [(selected[0], 2), (selected[1], 1)]
        assert sum(d["approved"] for d in data["daily"]) == s["approved"]
        empty = (await performance(db, partner, date(2024, 1, 1), date(2024, 1, 2), daily=True))
        assert not empty["daily"] and empty["totals"]["conversion_pct"] is None


@pytest.mark.asyncio
async def test_export_is_private_aggregate_xlsx_with_safe_labels(campaign):
    r = campaign
    a = await setup_partner(r, buyers=(1,), name="=1+2")
    await funds(r)
    await pay(r, await quote(r))
    url = f"/admin/affiliates/{a['id']}/performance"
    async with client() as api:
        actor = {"actor_telegram_id": r.admin.telegram_id}
        for output in ("json", "xlsx"):
            res = await api.get(url, params={"actor_telegram_id": r.users[1].telegram_id, "output": output})
            assert res.status_code == 403
        assert (await api.get(url, params={**actor, "period": "custom"})).status_code == 422
        assert (await api.get(url, params={**actor, "period": "custom", "start": "2025-01-03",
                                           "end": "2025-01-01"})).status_code == 422
        result = await api.get(url, params={**actor, "output": "xlsx"})
        assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
        with ZipFile(BytesIO(result.content)) as book:
            ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
            labels = book.read("xl/sharedStrings.xml").decode()
            assert "=1+2" in labels and str(r.users[1].telegram_id) not in labels
            assert "پورسانت" in labels
            sheet = ElementTree.fromstring(book.read("xl/worksheets/sheet1.xml"))
            assert not sheet.findall(f".//{ns}f")
            day = ElementTree.fromstring(book.read("xl/worksheets/sheet2.xml"))
            assert day.find(f".//{ns}sheetView").get("rightToLeft") == "1"
            sales = [n for n in day.findall(f".//{ns}c") if n.get("r").startswith("D") and n.get("r") != "D1"]
            assert sum(int(n.find(f"{ns}v").text) for n in sales) == 1
        api.headers.clear()
        assert (await api.get(url, params=actor)).status_code == 401
