"""FastAPI 应用入口。"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query, status

from .models import (
    CabinetOut,
    CabinetSpecOut,
    CurrentRoundOut,
    DispenseIn,
    DispenseOut,
    DispenseShortageOut,
    MAX_SPEC_KINDS,
    MAX_STOCK_PER_SPEC,
    PackLineOut,
    ReportIn,
    ReportOut,
    RequisitionPackOut,
    RestockIn,
    SideRoundOut,
    StepOut,
    WorkOrderIn,
    WorkOrderListOut,
    WorkOrderOut,
)
from .planner import Step
from .store import (
    RestockError,
    Store,
    WorkOrderRecord,
    build_plan,
)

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
        dispensed = store().dispensed_rounds(record.id)
        current: CurrentRoundOut | None = None
        if record.status == "in_progress":
            round_no = record.current_round
            required = record.required_sides_for(round_no)
            # 料柜工单且本轮含加码：发料前为待发料，隐藏动作；发料后放行。
            has_addition = record.use_cabinet and record.round_has_addition(round_no)
            if not has_addition:
                material_status = "not_required"
            elif round_no in dispensed:
                material_status = "dispensed"
            else:
                material_status = "pending_dispense"
            actions_hidden = material_status == "pending_dispense"

            def side_out(side_name: str) -> SideRoundOut:
                side_steps = required[side_name]
                return SideRoundOut(
                    side=side_name,
                    required=bool(side_steps),
                    reported=(round_no, side_name) in reports,
                    steps=[] if actions_hidden else [to_step_out(s) for s in side_steps],
                )

            current = CurrentRoundOut(
                round_no=round_no,
                total_rounds=record.total_rounds,
                material_status=material_status,
                actions_hidden=actions_hidden,
                left=side_out("left"),
                right=side_out("right"),
            )
        return WorkOrderOut(
            id=record.id,
            status=record.status,
            created_at=record.created_at,
            updated_at=record.updated_at,
            completed_at=record.completed_at,
            use_cabinet=record.use_cabinet,
            start_weight_g=record.start_weight_g,
            start_torque_gcm=record.start_torque_gcm,
            weight_min_g=record.weight_min_g,
            weight_max_g=record.weight_max_g,
            torque_min_gcm=record.torque_min_gcm,
            torque_max_gcm=record.torque_max_gcm,
            total_rounds=record.total_rounds,
            current_round=current,
        )

    def cabinet_out(stock: dict[int, int]) -> CabinetOut:
        specs = [
            CabinetSpecOut(grams=grams, count=count)
            for grams, count in sorted(stock.items(), reverse=True)
        ]
        return CabinetOut(
            specs=specs,
            spec_kinds=len(specs),
            max_spec_kinds=MAX_SPEC_KINDS,
            max_stock_per_spec=MAX_STOCK_PER_SPEC,
        )

    def requisition_to_outcome(requisition, replayed: bool) -> DispenseOut:
        packs = [
            RequisitionPackOut(
                side=pack.side,
                step_no=pack.step_no,
                target_grams=pack.target_grams,
                total_pieces=pack.total_pieces,
                lines=[
                    PackLineOut(grams=line.grams, count=line.count) for line in pack.lines
                ],
            )
            for pack in requisition.packs
        ]
        return DispenseOut(
            work_order_id=requisition.work_order_id,
            round_no=requisition.round_no,
            material_status="dispensed",
            replayed=replayed,
            requisition_id=requisition.requisition_id,
            packs=packs,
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
            use_cabinet=payload.use_cabinet,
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

    # ------------------------------------------------------------------
    # 料柜：查询与补货
    # ------------------------------------------------------------------

    @app.get(
        "/cabinet",
        response_model=CabinetOut,
        tags=["料柜"],
        summary="查看料柜库存",
    )
    def get_cabinet() -> CabinetOut:
        return cabinet_out(store().get_cabinet())

    @app.post(
        "/cabinet/restocks",
        response_model=CabinetOut,
        status_code=status.HTTP_200_OK,
        tags=["料柜"],
        summary="补货",
        description=(
            f"按整克规格补入砝码。料柜登记规格至多 {MAX_SPEC_KINDS} 种、"
            f"每种累计库存至多 {MAX_STOCK_PER_SPEC} 枚；违反约束返回 422 且库存不变。"
        ),
        responses={422: {"description": "超出规格种类或单种库存上限"}},
    )
    def restock(payload: RestockIn) -> CabinetOut:
        items = [(item.grams, item.count) for item in payload.items]
        try:
            new_stock = store().restock(items)
        except RestockError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={"code": "cabinet_limit_exceeded", "message": str(exc)},
            )
        return cabinet_out(new_stock)

    # ------------------------------------------------------------------
    # 发料
    # ------------------------------------------------------------------

    @app.post(
        "/work-orders/{work_order_id}/dispenses",
        response_model=DispenseOut,
        tags=["发料"],
        summary="按轮发料（给当前轮每次加码配一包）",
        description=(
            "给指定轮的每次加码单独配一包，恰好凑足克数、枚数最少，按侧和步号"
            "列出各包规格与枚数。整轮配齐才在一个事务里扣料并放行；配不齐返回"
            "409 报缺料、库存不动、该轮继续待发料。已发料轮重试幂等返回原领料单。"
        ),
        responses={
            409: {"model": DispenseShortageOut, "description": "缺料，整轮未发、库存保留"},
            422: {"description": "非料柜工单、轮号非法或该轮无加码"},
        },
    )
    def dispense(work_order_id: str, payload: DispenseIn) -> DispenseOut:
        fetch_or_404(work_order_id)
        outcome = store().dispense(work_order_id, payload.round_no)
        if outcome.kind == "rejected":
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={"code": "dispense_not_allowed", "message": outcome.reason},
            )
        if outcome.kind == "shortage":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "insufficient_stock",
                    "message": (
                        f"第 {payload.round_no} 轮配不齐，已保留库存、未发料，"
                        "该轮继续待发料；补货后可重新发料。"
                    ),
                    "work_order_id": work_order_id,
                    "round_no": payload.round_no,
                    "failures": [
                        {
                            "target_grams": failure["target_grams"],
                            "reason": failure["reason"],
                        }
                        for failure in outcome.failures
                    ],
                    "cabinet": cabinet_out(store().get_cabinet()).model_dump(),
                },
            )
        assert outcome.requisition is not None
        return requisition_to_outcome(
            outcome.requisition, replayed=(outcome.kind == "replayed")
        )

    return app


app = create_app()
