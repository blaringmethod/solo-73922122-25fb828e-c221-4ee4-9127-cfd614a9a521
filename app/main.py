"""墙纸对花裁料 FastAPI 接口。

接口一览（/docs 可直接演示）
----------------------------
POST /orders                  出单：求总耗长最少的裁单，配不齐返回 422 无解
POST /orders/{order_id}/confirm  凭单号确认：无冲突才一并扣料，否则整单退回
GET  /orders / GET /orders/{id}  查单
GET  /rolls / POST /rolls        余卷查询/建档（最多 3 卷）
POST /rolls/{id}/adjust          模拟出单后的外部扣料（演示退回用）
POST /admin/reset                重置演示数据
"""
from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field, field_validator

from . import db
from .planner import Plan, Roll, RollPlan, find_best_plan


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db(seed=True)
    yield


app = FastAPI(
    title="墙纸对花裁料接口",
    version="1.0.0",
    lifespan=lifespan,
    description="左右拼接对花：按花距/错花量计算各幅顶端花位，从余卷断口顺裁，"
    "料头计入耗料，给出总耗长最少的裁单；确认时做版本校验，冲突整单退回。",
)


# ----------------------------- 模型 ---------------------------------

class OrderRequest(BaseModel):
    pattern_repeat: int = Field(..., gt=0, description="花距 R，整厘米，>=1")
    offset_cm: int = Field(..., ge=0, description="相邻两幅错花量，整厘米，>=0")
    first_top: int = Field(..., ge=0, description="首幅顶端花位，0 <= first_top < 花距")
    net_lengths: list[int] = Field(
        ..., min_length=1, max_length=7, description="从左到右各幅净长，1~7 幅，整厘米"
    )

    @field_validator("net_lengths")
    @classmethod
    def _check_net(cls, v: list[int]) -> list[int]:
        if any(x <= 0 for x in v):
            raise ValueError("每幅净长必须为正整数")
        return v


class RollCreate(BaseModel):
    remaining: int = Field(..., gt=0, description="剩余长度，整厘米")
    break_position: int = Field(..., ge=0, description="断口花位（>=0，接口按花距取余使用）")


class RollAdjust(BaseModel):
    deduct_cm: int = Field(..., gt=0, description="出单后扣掉的长度，整厘米")
    new_break_position: int = Field(..., ge=0, description="扣料后的断口花位")


# --------------------------- 序列化 ---------------------------------

def _cut_dict(step: Any) -> dict[str, Any]:
    return {
        "panel_index": step.panel_index,
        "top_position": step.top_position,
        "head_trim_cm": step.head_trim,
        "net_length_cm": step.net_length,
        "consumed_cm": step.consumed,
    }


def _roll_plan_dict(rp: RollPlan) -> dict[str, Any]:
    return {
        "roll_id": rp.roll_id,
        "cut_sequence": [_cut_dict(c) for c in rp.cuts],
        "total_consumed_cm": rp.total_consumed,
        "total_head_trim_cm": rp.total_head_trim,
        "remaining_after_cm": rp.remaining_after,
        "break_position_after": rp.break_position_after,
    }


def _plan_response(order_id: str, req: OrderRequest, plan: Plan, status: str) -> dict[str, Any]:
    roll_plans = [_roll_plan_dict(rp) for rp in plan.roll_plans]
    return {
        "order_id": order_id,
        "status": status,
        "inputs": {
            "pattern_repeat": req.pattern_repeat,
            "offset_cm": req.offset_cm,
            "first_top": req.first_top,
            "net_lengths": req.net_lengths,
        },
        "panel_top_positions": plan.panel_top_positions,
        "total_net_cm": plan.total_net,
        "total_head_trim_cm": plan.total_head_trim,
        "total_consumed_cm": plan.total_consumed,
        "roll_plans": roll_plans,
    }


# --------------------------- 业务接口 --------------------------------

@app.post("/orders", status_code=201, summary="出单：求总耗长最少的对花裁单")
def create_order(req: OrderRequest) -> dict[str, Any]:
    if req.first_top >= req.pattern_repeat:
        raise HTTPException(
            status_code=422,
            detail=f"首幅顶端花位 first_top 必须小于花距 {req.pattern_repeat}",
        )

    roll_rows = db.list_rolls()
    if len(roll_rows) > db.MAX_ROLLS:
        # 数据层已限制，防御性处理
        roll_rows = roll_rows[: db.MAX_ROLLS]
    rolls = [
        Roll(
            roll_id=r["id"],
            remaining=r["remaining"],
            break_position=r["break_position"] % req.pattern_repeat,
            version=r["version"],
        )
        for r in roll_rows
    ]

    plan = find_best_plan(
        rolls=rolls,
        net_lengths=req.net_lengths,
        pattern_repeat=req.pattern_repeat,
        first_top=req.first_top,
        offset=req.offset_cm,
    )
    if plan is None:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "NO_FEASIBLE_PLAN",
                "message": "无解：现有余卷无法配齐这些幅（含对花料头的总耗料超出卷长）",
                "rolls": [
                    {"roll_id": r.roll_id, "remaining_cm": r.remaining,
                     "break_position": r.break_position}
                    for r in rolls
                ],
            },
        )

    order_id = "WP" + uuid.uuid4().hex[:12].upper()
    plan_dicts = [_roll_plan_dict(rp) for rp in plan.roll_plans]
    db.insert_order(
        order_id=order_id,
        payload=req.model_dump(),
        plan_dicts=plan_dicts,
        panel_tops=plan.panel_top_positions,
    )
    return _plan_response(order_id, req, plan, status="created")


@app.post("/orders/{order_id}/confirm", summary="凭单号确认：通过则扣料，冲突则整单退回")
def confirm_order(order_id: str) -> dict[str, Any]:
    try:
        order = db.confirm_order(order_id)
    except db.OrderConflict as exc:
        # 整单退回：单据置 returned，库存未动
        current = db.get_order(order_id)
        raise HTTPException(
            status_code=409,
            detail={
                "code": "ORDER_RETURNED",
                "message": "所用卷在出单后被扣过料（即使花位绕回原处），整单退回，未扣减库存",
                "order_id": order_id,
                "changed_rolls": _safe_json(exc.args[0]),
                "order": _order_brief(current),
            },
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc).strip("'"))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    return {
        "order_id": order_id,
        "status": order["status"],
        "message": "确认成功，已按裁单一并扣料并更新各卷断口花位",
        "total_consumed_cm": order["total_consumed"],
        "plan": order["plan_json"],
        "roll_snapshots": order["rolls"],
    }


@app.get("/orders", summary="单据列表")
def orders() -> list[dict[str, Any]]:
    return db.list_orders()


@app.get("/orders/{order_id}", summary="查单")
def get_order(order_id: str) -> dict[str, Any]:
    order = db.get_order(order_id)
    if order is None:
        raise HTTPException(status_code=404, detail=f"单号 {order_id} 不存在")
    return order


@app.get("/rolls", summary="余卷列表（最多 3 卷）")
def rolls() -> list[dict[str, Any]]:
    return db.list_rolls()


@app.post("/rolls", status_code=201, summary="余卷建档")
def create_roll(body: RollCreate) -> dict[str, Any]:
    try:
        return db.create_roll(body.remaining, body.break_position)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@app.post("/rolls/{roll_id}/adjust", summary="模拟出单后的外部扣料（演示退回）")
def adjust_roll(roll_id: int, body: RollAdjust) -> dict[str, Any]:
    try:
        return db.adjust_roll(roll_id, body.deduct_cm, body.new_break_position)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc).strip("'"))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.post("/admin/reset", summary="重置演示数据（3 卷余卷 + 清空单据）")
def reset() -> dict[str, Any]:
    db.reset_db()
    return {"message": "已重置", "rolls": db.list_rolls()}


def _safe_json(raw: str) -> Any:
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return raw


def _order_brief(order: dict[str, Any] | None) -> dict[str, Any] | None:
    if order is None:
        return None
    return {
        "order_id": order["id"],
        "status": order["status"],
        "return_reason": order["return_reason"],
        "total_consumed_cm": order["total_consumed"],
    }
