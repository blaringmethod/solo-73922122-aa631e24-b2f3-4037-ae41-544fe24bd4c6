"""FastAPI 应用入口。"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from decimal import Decimal

from fastapi import FastAPI, HTTPException, Query, status

from .models import (
    CurrentRoundOut,
    ReportIn,
    ReportOut,
    SideRoundOut,
    StepIn,
    StepOut,
    WorkOrderIn,
    WorkOrderListOut,
    WorkOrderOut,
)
from .planner import Step
from .store import Store, WorkOrderRecord, build_plan

DEFAULT_DB = os.environ.get("DATABASE_PATH", "data/workbench.db")


def create_app(db_path: str | None = None) -> FastAPI:
    path = db_path or os.environ.get("DATABASE_PATH", DEFAULT_DB)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.store = Store(path)
        yield

    app = FastAPI(
        title="杠杆展台换砝码工单服务",
        version="1.0.0",
        description=(
            "两名布展员各管杠杆一侧，按录入顺序执行砝码动作。\n\n"
            "服务把动作编排成最少轮次：每轮内允许任意穿插，且从起点到每步做完，"
            "总重（克）与力矩（克·厘米，左负右正）都必须落在给定范围内。\n\n"
            "无解的方案不会创建工单。接口只返回当前轮；两侧中本轮有动作的都必须"
            "按当前轮号报到，全部报完后才进入下一轮。重报、迟报不推进进度。"
        ),
        lifespan=lifespan,
    )

    def store() -> Store:
        return app.state.store

    def to_step_out(step) -> StepOut:
        return StepOut(
            step_no=step.step_no,
            grams=step.grams,
            distance_cm=step.distance_cm,
            torque_gcm=step.torque_gcm,
        )

    def serialize(record: WorkOrderRecord) -> WorkOrderOut:
        reports = store().get_reports(record.id)
        current: CurrentRoundOut | None = None
        if record.status == "in_progress":
            required = record.required_sides_for(record.current_round)
            current = CurrentRoundOut(
                round_no=record.current_round,
                total_rounds=record.total_rounds,
                left=SideRoundOut(
                    side="left",
                    required=bool(required["left"]),
                    reported=(record.current_round, "left") in reports,
                    steps=[to_step_out(step) for step in required["left"]],
                ),
                right=SideRoundOut(
                    side="right",
                    required=bool(required["right"]),
                    reported=(record.current_round, "right") in reports,
                    steps=[to_step_out(step) for step in required["right"]],
                ),
            )
        return WorkOrderOut(
            id=record.id,
            status=record.status,
            created_at=record.created_at,
            updated_at=record.updated_at,
            completed_at=record.completed_at,
            start_weight_g=record.start_weight_g,
            start_torque_gcm=record.start_torque_gcm,
            weight_min_g=record.weight_min_g,
            weight_max_g=record.weight_max_g,
            torque_min_gcm=record.torque_min_gcm,
            torque_max_gcm=record.torque_max_gcm,
            total_rounds=record.total_rounds,
            current_round=current,
        )

    def fetch_or_404(work_order_id: str) -> WorkOrderRecord:
        record = store().get_work_order(work_order_id)
        if record is None:
            raise HTTPException(status_code=404, detail="工单不存在")
        return record

    @app.get("/healthz", tags=["系统"], summary="健康检查")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post(
        "/work-orders",
        response_model=WorkOrderOut,
        status_code=status.HTTP_201_CREATED,
        tags=["工单"],
        summary="开单并规划轮次",
        responses={422: {"description": "参数不合法，或方案无解（不会开工单）"}},
    )
    def create_work_order(payload: WorkOrderIn) -> WorkOrderOut:
        left = [Step(item.grams, item.distance_cm) for item in payload.left]
        right = [Step(item.grams, item.distance_cm) for item in payload.right]
        plan = build_plan(
            start_weight_g=payload.start_weight_g,
            start_torque_gcm=payload.start_torque_gcm,
            weight_min_g=payload.weight_min_g,
            weight_max_g=payload.weight_max_g,
            torque_min_gcm=payload.torque_min_gcm,
            torque_max_gcm=payload.torque_max_gcm,
            left=left,
            right=right,
        )
        if not plan.feasible:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={"code": plan.code, "message": plan.message},
            )
        record = store().create_work_order(
            start_weight_g=payload.start_weight_g,
            start_torque_gcm=payload.start_torque_gcm,
            weight_min_g=payload.weight_min_g,
            weight_max_g=payload.weight_max_g,
            torque_min_gcm=payload.torque_min_gcm,
            torque_max_gcm=payload.torque_max_gcm,
            left=left,
            right=right,
            plan=plan,
        )
        return serialize(record)

    @app.get(
        "/work-orders",
        response_model=WorkOrderListOut,
        tags=["工单"],
        summary="列出工单",
    )
    def list_work_orders(
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ) -> WorkOrderListOut:
        records, total = store().list_work_orders(limit=limit, offset=offset)
        return WorkOrderListOut(items=[serialize(item) for item in records], total=total)

    @app.get(
        "/work-orders/{work_order_id}",
        response_model=WorkOrderOut,
        tags=["工单"],
        summary="查看工单当前轮次",
        description="只返回当前轮；已完工时 current_round 为 null。",
    )
    def get_work_order(work_order_id: str) -> WorkOrderOut:
        return serialize(fetch_or_404(work_order_id))

    @app.post(
        "/work-orders/{work_order_id}/reports",
        response_model=ReportOut,
        tags=["进度"],
        summary="按轮报完",
        description=(
            "报当前轮某一侧已做完。只有两侧中本轮有动作的侧都报完，才推进到下一轮"
            "或完工。重复报到、迟报到旧轮次都不会推进。"
        ),
    )
    def report_progress(work_order_id: str, payload: ReportIn) -> ReportOut:
        fetch_or_404(work_order_id)
        accepted, advanced, reason, record = store().report(
            work_order_id, payload.round_no, payload.side
        )
        assert record is not None
        return ReportOut(
            accepted=accepted,
            advanced=advanced,
            reason=reason,
            work_order=serialize(record),
        )

    return app


app = create_app()
