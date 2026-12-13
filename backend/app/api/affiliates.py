from datetime import date
from decimal import Decimal
from typing import Literal

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.operations import actor
from app.core.internal_auth import require_internal_api_key
from app.db.session import get_db
from app.services.affiliates import AffiliateConflict, AffiliateService
from app.services.affiliate_report import performance, report_dates
from app.services.affiliate_export import workbook, MIME

router = APIRouter(prefix="/admin/affiliates", tags=["affiliates"],
                   dependencies=[Depends(require_internal_api_key)])


class AffiliateChange(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    actor_telegram_id: int = Field(gt=0, lt=2**63)
    telegram_id: int = Field(gt=0, lt=2**52)
    name: str = Field(min_length=1, max_length=60, pattern=r"^[^\x00-\x1f\x7f]+$")
    rate_bps: int = Field(ge=1, le=10000)
    purchase_limit: int | None = Field(ge=1, le=1_000_000)
    active: bool
    expected_version: int = Field(ge=0)


class Settlement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    actor_telegram_id: int = Field(gt=0, lt=2**63, strict=True)
    currency: Literal["IRT", "USDT"]
    previous_paid: Decimal = Field(ge=0, max_digits=28, decimal_places=4)
    earned_to_date: Decimal = Field(gt=0, max_digits=28, decimal_places=4)

    @model_validator(mode="after")
    def valid_totals(self):
        if self.currency == "IRT" and any(n != n.to_integral_value()
                                           for n in (self.previous_paid, self.earned_to_date)):
            raise ValueError("Toman amounts must be whole numbers")
        return self


async def authorize(db, telegram_id):
    await actor(db, telegram_id, "affiliates.manage")
    return AffiliateService(db)


async def write(db, operation):
    try:
        result = await operation
        await db.commit()
        return result
    except (AffiliateConflict, IntegrityError, LookupError) as exc:
        await db.rollback()
        if isinstance(exc, LookupError):
            raise HTTPException(404, "affiliate_missing") from exc
        raise HTTPException(409, "duplicate" if isinstance(exc, IntegrityError) else "stale") from exc


@router.get("")
async def listing(actor_telegram_id: int = Query(gt=0), page: int = Query(default=1, ge=1),
                  db: AsyncSession = Depends(get_db)):
    service = await authorize(db, actor_telegram_id)
    return await service.listing(page)


@router.get("/{partner_id}")
async def detail(partner_id: int, actor_telegram_id: int = Query(gt=0), db: AsyncSession = Depends(get_db)):
    service = await authorize(db, actor_telegram_id)
    try:
        return await service.detail(partner_id)
    except LookupError as exc:
        raise HTTPException(404, "affiliate_missing") from exc


@router.post("")
async def create(data: AffiliateChange, db: AsyncSession = Depends(get_db)):
    service = await authorize(db, data.actor_telegram_id)
    return await write(db, service.save(data))


@router.put("/{partner_id}")
async def change(partner_id: int, data: AffiliateChange, db: AsyncSession = Depends(get_db)):
    service = await authorize(db, data.actor_telegram_id)
    return await write(db, service.save(data, partner_id))


@router.post("/{partner_id}/settlements")
async def settle(partner_id: int, data: Settlement, db: AsyncSession = Depends(get_db)):
    service = await authorize(db, data.actor_telegram_id)
    return await write(db, service.settle(partner_id, data))


@router.get("/{partner_id}/performance")
async def partner_report(partner_id: int, actor_telegram_id: int = Query(gt=0, lt=2**63),
                         period: Literal["all", "today", "7d", "30d", "custom"] = "all",
                         start: date | None = None, end: date | None = None,
                         output: Literal["json", "xlsx"] = "json", language: Literal["fa", "en"] = "fa",
                         db: AsyncSession = Depends(get_db)):
    if not 0 < partner_id < 2**31:
        raise HTTPException(404, "affiliate_missing")
    # Read joins, checkouts, payments and commissions from one consistent snapshot.
    await db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    service = await authorize(db, actor_telegram_id)
    try:
        partner = await service.get(partner_id)
        first, last = report_dates(period, start, end)
    except LookupError as exc:
        raise HTTPException(404, "affiliate_missing") from exc
    except ValueError as exc:
        raise HTTPException(422, "invalid_date_range") from exc
    data = await performance(db, partner, first, last, daily=output == "xlsx")
    if output == "json":
        return data
    # Release the database connection before generating the workbook.
    await db.rollback()
    body = await anyio.to_thread.run_sync(workbook, data, language)
    return Response(content=body, media_type=MIME, headers={
        "Cache-Control": "no-store",
        "Content-Disposition": f'attachment; filename="affiliate-{partner_id}-{last}.xlsx"'})
