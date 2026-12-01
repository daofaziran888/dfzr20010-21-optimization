"""成绩更正复核接口：领取接续编号、游标队列与按复核编号重算排名。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from app.schemas import ActionResult
from app.services.score_correction import ScoreCorrectionService

router = APIRouter(prefix="/api/score-correction", tags=["成绩更正复核"])


class ClaimQuery(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    对应场次: str | None = Field(default=None, max_length=100)


class RecalcPayload(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    复核编号: str = Field(min_length=1, max_length=100)


@router.post("/claim", response_model=ActionResult)
def claim_correction(payload: ClaimQuery) -> ActionResult:
    """领取当前可处理的下一笔本组更正，系统分配单调递增的更正复核编号。"""
    service = ScoreCorrectionService()
    entry = service.claim_next(payload.对应场次)
    if entry is None:
        raise HTTPException(status_code=409, detail="当前没有可领取的待核更正")
    return ActionResult(
        ok=True,
        message=f"已领取复核编号 {entry['复核编号']}",
        entry=entry,
    )


@router.get("/queue")
def review_queue(
    after: int = Query(default=0, ge=0, description="上一页最后一条更正记录 id，首页传 0"),
    对应场次: str | None = Query(default=None),
    size: int = Query(default=20, ge=1, le=200),
) -> dict:
    """按稳定 id 游标接续返回可处理更正，避免翻页重复点算。"""
    service = ScoreCorrectionService()
    items, total = service.review_queue(
        after_id=after, event_name=对应场次, size=size
    )
    next_after = items[-1]["id"] if items else after
    return {
        "items": items,
        "total": total,
        "size": size,
        "next_after": next_after,
        "has_more": total > len(items),
    }


@router.post("/recalculate", response_model=ActionResult)
def recalculate_by_review_no(payload: RecalcPayload) -> ActionResult:
    """排名计算接口消费与该次确认关联的更正复核编号，重算对应场次。"""
    service = ScoreCorrectionService()
    entry, message = service.recalc_by_review_no(payload.复核编号)
    if entry is None:
        raise HTTPException(status_code=409, detail=message)
    return ActionResult(ok=True, message=message, entry=entry)
