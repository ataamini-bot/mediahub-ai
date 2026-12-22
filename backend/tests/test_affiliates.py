"""Financial integration: real subscription engine, no live transfers."""
import asyncio
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy import delete, select

from app.api.affiliates import AffiliateChange, Settlement, router
from app.api.users import get_or_create_telegram_user
from app.core.config import settings
from app.db.session import AsyncSessionLocal
from app.models.affiliate import Affiliate, AffiliateSettlement, Commission, Referral
from app.models.user import User
from app.services.affiliates import AffiliateConflict, AffiliateService, commission_amount
from app.services.credit import CreditService
from app.services.payment import PaymentService
from tests.test_coupons import records, create, funds, pay, start, submit
from tests.test_credit import quote


def change(r, **overrides):
    return AffiliateChange(**{"actor_telegram_id": r.admin.telegram_id,
        "telegram_id": r.base, "name": "Partner", "rate_bps": 1250,
        "purchase_limit": 1, "active": True, "expected_version": 0, **overrides})


@pytest_asyncio.fixture
async def campaign(records):
    r = records
    r.base = 8_100_000_000_000 + uuid4().int % 100_000_000
    try:
        yield r
    finally:
        async with AsyncSessionLocal() as db:
            scope = Affiliate.telegram_id.between(r.base, r.base+20)
            partners = select(Affiliate.id).where(scope)
            for table in (AffiliateSettlement, Commission, Referral):
                await db.execute(delete(table).where(table.affiliate_id.in_(partners)))
            await db.execute(delete(Affiliate).where(scope))
            await db.execute(delete(User).where(User.telegram_id.between(r.base, r.base+20)))
            await db.commit()


async def setup_partner(r, buyers=(1,), **terms):
    async with AsyncSessionLocal() as db:
        item = await AffiliateService(db).save(change(r, **terms))
        db.add_all(Referral(user_id=r.users[i].id, affiliate_id=item["id"]) for i in buyers)
        await db.commit()
        return item


async def report(partner):
    async with AsyncSessionLocal() as db:
        return await AffiliateService(db).detail(partner["id"])


@pytest.mark.asyncio
async def test_first_registration_wins_even_under_race_and_invalid_links_are_harmless(campaign):
    r = campaign
    a = await setup_partner(r, buyers=())
    b = await setup_partner(r, buyers=(), telegram_id=r.base+1)
    inactive = await setup_partner(r, buyers=(), telegram_id=r.base+2, active=False)

    async def register(uid, code):
        async with AsyncSessionLocal() as db:
            return await get_or_create_telegram_user(telegram_id=uid, db=db, affiliate_code=code)

    linked = await register(r.base+5, a["code"])
    await register(r.base+5, b["code"])
    await register(r.users[1].telegram_id, b["code"])
    await register(r.base, a["code"])
    await register(r.base+6, inactive["code"])
    await register(r.base+7, "unknown")
    raced = await asyncio.wait_for(asyncio.gather(register(r.base+8, b["code"]),
                                                  register(r.base+8, a["code"])), 15)
    assert raced[0].id == raced[1].id
    async with AsyncSessionLocal() as db:
        rows = (await db.scalars(select(Referral).where(Referral.affiliate_id.in_(
            [a["id"], b["id"], inactive["id"]])))).all()
        lookup = {row.user_id: row.affiliate_id for row in rows}
        assert set(lookup) == {linked.id, raced[0].id}
        assert lookup[linked.id] == a["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("limit,expected", [(1, 1), (5, 5), (None, 6)])
async def test_limit_is_per_buyer_and_not_reset_by_renewal_or_double_click(campaign, limit, expected):
    r = campaign
    partner = await setup_partner(r, buyers=(1, 3), purchase_limit=limit)
    for i in (1, 3):
        await funds(r, i, "700")
        for _ in range(6):
            order = await quote(r, i)
            result = await asyncio.wait_for(asyncio.gather(pay(r, order, i), pay(r, order, i)), 15)
            assert result[0]["payment_id"] == result[1]["payment_id"]
    result = await report(partner)
    totals = result["totals"]["IRT"]
    assert result["referrals"] == 2 and totals["orders"] == 2*expected
    assert Decimal(totals["due"]) == 2*expected*12
    assert {row["purchase_no"] for row in result["recent"]} <= set(range(1, expected+1))


@pytest.mark.asyncio
@pytest.mark.parametrize("buyer,currency,expected", [(1, "IRT", "10"), (2, "USDT", "0.1234")])
async def test_rejection_does_not_consume_first_purchase_and_approval_uses_discounted_price(
        campaign, buyer, currency, expected):
    r = campaign
    partner = await setup_partner(r, buyers=(buyer,))
    await create(r, currency=currency)
    first = await submit(r, await start(r, buyer, "manual"), buyer)
    async with AsyncSessionLocal() as db:
        await PaymentService(db).reject(payment_id=first.id, admin_telegram_id=r.admin.telegram_id,
                                        reason="Invalid receipt")
    assert not (await report(partner))["totals"]
    second = await submit(r, await start(r, buyer, "manual"), buyer)

    async def approve():
        async with AsyncSessionLocal() as db:
            await PaymentService(db).approve(payment_id=second.id, admin_telegram_id=r.admin.telegram_id)

    await asyncio.wait_for(asyncio.gather(approve(), approve()), 15)
    info = await report(partner)
    assert info["recent"][0]["purchase_no"] == 1
    assert info["totals"][currency]["orders"] == 1
    assert Decimal(info["totals"][currency]["due"]) == Decimal(expected)
    assert Decimal(info["totals"][currency]["sales"]) == second.amount


@pytest.mark.asyncio
async def test_paused_orders_still_count_and_edits_do_not_reprice_or_reset(campaign):
    r = campaign
    partner = await setup_partner(r, buyers=(1, 2))
    await funds(r, 1, "500")
    await funds(r, 2, "10")
    await pay(r, await quote(r))
    async with AsyncSessionLocal() as db:
        await AffiliateService(db).save(change(r, expected_version=1, active=False), partner["id"])
        await db.commit()
    await pay(r, await quote(r))
    async with AsyncSessionLocal() as db:
        with pytest.raises(AffiliateConflict):
            await AffiliateService(db).save(change(r, expected_version=1), partner["id"])
        await AffiliateService(db).save(change(r, expected_version=2, rate_bps=2000, purchase_limit=3),
                                       partner["id"])
        await db.commit()
    await pay(r, await quote(r))
    await pay(r, await quote(r))
    await pay(r, await quote(r, 2), 2)
    result = await report(partner)
    assert Decimal(result["totals"]["IRT"]["due"]) == 12+20
    assert Decimal(result["totals"]["USDT"]["due"]) == Decimal("0.2469")
    assert sorted((c["purchase_no"], c["rate_bps"]) for c in result["recent"]) == [
        (1, 1250), (1, 2000), (3, 2000)]


@pytest.mark.asyncio
async def test_settlement_is_bound_to_preview_and_only_one_concurrent_confirm_wins(campaign):
    r = campaign
    partner = await setup_partner(r, purchase_limit=None)
    await funds(r, amount="300")
    await pay(r, await quote(r))
    totals = (await report(partner))["totals"]["IRT"]
    request = Settlement(actor_telegram_id=r.admin.telegram_id, currency="IRT",
                         previous_paid=totals["paid"], earned_to_date=totals["earned"])
    await pay(r, await quote(r))

    async def confirm():
        async with AsyncSessionLocal() as db:
            result = await AffiliateService(db).settle(partner["id"], request)
            await db.commit()
            return result
    responses = await asyncio.wait_for(asyncio.gather(confirm(), confirm(), return_exceptions=True), 15)
    assert sum(isinstance(x, AffiliateConflict) for x in responses) == 1
    result = await report(partner)
    assert len(result["settlements"]) == 1
    assert Decimal(result["totals"]["IRT"]["paid"]) == 12
    assert Decimal(result["totals"]["IRT"]["due"]) == 12


@pytest.mark.asyncio
async def test_failed_credit_debit_rolls_back_commission(campaign, monkeypatch):
    r = campaign
    partner = await setup_partner(r)
    await funds(r)
    order = await quote(r)

    async def fail(self, *args, **kwargs):
        await self.db.flush()
        assert await self.db.scalar(select(Commission).where(Commission.affiliate_id == partner["id"]))
        raise RuntimeError("debit aborted")

    with monkeypatch.context() as patch:
        patch.setattr(CreditService, "append", fail)
        with pytest.raises(RuntimeError, match="debit aborted"):
            await pay(r, order)
    assert not (await report(partner))["totals"]
    await pay(r, order)
    assert (await report(partner))["recent"][0]["purchase_no"] == 1


@pytest.mark.asyncio
async def test_admin_api_requires_internal_auth_and_permission_and_protects_identity(campaign):
    r = campaign
    app = FastAPI()
    app.include_router(router)
    path = "/admin/affiliates"
    headers = {"X-Internal-API-Key": settings.bot_backend_api_key}
    body = change(r).model_dump()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post(path, json=body)).status_code == 401
        client.headers.update(headers)
        denied = {"actor_telegram_id": r.users[1].telegram_id}
        assert (await client.get(path, params=denied)).status_code == 403
        assert (await client.post(path, json={**body, **denied})).status_code == 403
        item = (await client.post(path, json=body)).json()
        assert (await client.post(path, json=body)).status_code == 409
        detail = f"{path}/{item['id']}"
        assert (await client.get(detail, params=denied)).status_code == 403
        assert (await client.put(detail, json={**body, **denied})).status_code == 403
        assert (await client.post(detail + "/settlements", json={
            **denied, "currency": "IRT", "previous_paid": "0", "earned_to_date": "10"})).status_code == 403
        update = dict(body, expected_version=1, purchase_limit=5)
        assert (await client.put(detail, json=dict(update, telegram_id=r.base+1))).status_code == 409
        edited = (await client.put(detail, json=update)).json()
        assert edited["code"] == item["code"] and edited["purchase_limit"] == 5


@pytest.mark.parametrize("changes", [{"rate_bps": 0}, {"rate_bps": 10001}, {"purchase_limit": 0},
                                    {"purchase_limit": -1}, {"purchase_limit": 1.5}, {"purchase_limit": True},
                                    {"name": "  "}, {"telegram_id": 0}])
def test_invalid_partner_settings(changes):
    with pytest.raises(ValidationError):
        AffiliateChange(**{"actor_telegram_id": 1, "telegram_id": 2, "name": "Example",
                          "rate_bps": 1000, "purchase_limit": 5, "expected_version": 0,
                          "active": True, **changes})


def test_exact_rounding():
    assert commission_amount(Decimal("101"), 1250, "IRT") == Decimal("12")
    assert commission_amount(Decimal("1.2345"), 1250, "USDT") == Decimal("0.1543")
