"""API 数据模型。"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer, model_validator

Side = Literal["left", "right"]

DecimalStr = Annotated[Decimal, PlainSerializer(lambda value: format(value, "f"), return_type=str)]


class StepIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    grams: Decimal = Field(
        ...,
        description="有正负号的克数。正数加砝码，负数取下砝码。",
        examples=[100, -50],
    )
    distance_cm: Decimal = Field(
        ...,
        ge=0,
        description="距支点的厘米数，不能为负。",
        examples=[12.5],
    )


class WorkOrderIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start_weight_g: Decimal = Field(..., description="起始总重（克）。", examples=[1000])
    start_torque_gcm: Decimal = Field(..., description="起始力矩（克·厘米），左负右正。", examples=[0])
    weight_min_g: Decimal = Field(..., description="总重下限（克）。", examples=[800])
    weight_max_g: Decimal = Field(..., description="总重上限（克）。", examples=[1200])
    torque_min_gcm: Decimal = Field(..., description="力矩下限（克·厘米）。", examples=[-5000])
    torque_max_gcm: Decimal = Field(..., description="力矩上限（克·厘米）。", examples=[5000])
    use_cabinet: bool = Field(
        default=False,
        description=(
            "是否从共用料柜领用砝码。为 true 时，加码（正克数）至多 8 次、"
            "加码量必须为整克；含加码的轮次发料前处于待发料状态。"
        ),
    )
    left: list[StepIn] = Field(
        default_factory=list,
        max_length=20,
        description="左侧动作，按布展员执行顺序排列，至多 20 步。",
    )
    right: list[StepIn] = Field(
        default_factory=list,
        max_length=20,
        description="右侧动作，按布展员执行顺序排列，至多 20 步。",
    )

    @model_validator(mode="after")
    def _check_bounds(self) -> "WorkOrderIn":
        if self.weight_min_g > self.weight_max_g:
            raise ValueError("总重下限不能大于上限")
        if self.torque_min_gcm > self.torque_max_gcm:
            raise ValueError("力矩下限不能大于上限")
        if self.use_cabinet:
            additions = [
                step
                for side in (self.left, self.right)
                for step in side
                if step.grams > 0
            ]
            if len(additions) > 8:
                raise ValueError("从料柜领用的工单，加码（正克数）至多 8 次")
            for step in additions:
                if step.grams != step.grams.to_integral_value():
                    raise ValueError("从料柜领用的工单，加码量必须为整克")
        return self


class StepOut(BaseModel):
    step_no: int = Field(..., description="该侧在原录入顺序中的序号，从 1 开始。")
    grams: DecimalStr
    distance_cm: DecimalStr
    torque_gcm: DecimalStr = Field(..., description="本步力矩贡献，左负右正。")


class SideRoundOut(BaseModel):
    side: Side
    required: bool = Field(..., description="本轮该侧是否有动作、是否需要报到。")
    reported: bool = Field(..., description="本轮该侧是否已经报到。")
    steps: list[StepOut] = Field(
        default_factory=list,
        description="本轮该侧要执行的动作，按原顺序；待发料轮隐藏，返回空列表。",
    )


class CurrentRoundOut(BaseModel):
    round_no: int
    total_rounds: int
    material_status: Literal["not_required", "pending_dispense", "dispensed"] = Field(
        ...,
        description=(
            "本轮物料状态：not_required=不涉及料柜领用（非料柜工单或本轮无加码）；"
            "pending_dispense=含加码但尚未发料，动作隐藏且不可报到；"
            "dispensed=已发料放行。"
        ),
    )
    actions_hidden: bool = Field(
        ..., description="是否隐藏本轮动作（待发料轮为 true）。"
    )
    left: SideRoundOut
    right: SideRoundOut


class WorkOrderOut(BaseModel):
    id: str
    status: Literal["in_progress", "completed"]
    created_at: str
    updated_at: str
    completed_at: str | None
    use_cabinet: bool = Field(..., description="本工单是否从共用料柜领用砝码。")
    start_weight_g: DecimalStr
    start_torque_gcm: DecimalStr
    weight_min_g: DecimalStr
    weight_max_g: DecimalStr
    torque_min_gcm: DecimalStr
    torque_max_gcm: DecimalStr
    total_rounds: int
    current_round: CurrentRoundOut | None = Field(
        None, description="仅返回当前轮；已完工时为 null。"
    )


class WorkOrderListOut(BaseModel):
    items: list[WorkOrderOut]
    total: int


class ReportIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    round_no: int = Field(..., ge=1, description="报到的轮号。")
    side: Side = Field(..., description="报到的侧。")


class ReportOut(BaseModel):
    accepted: bool = Field(..., description="本次报到是否被接受（被接受也不一定推进）。")
    advanced: bool = Field(..., description="本次报到是否推进到了下一轮/完工。")
    reason: str | None = Field(None, description="未接受或未推进的原因。")
    work_order: WorkOrderOut


# ---------------------------------------------------------------------------
# 料柜与发料
# ---------------------------------------------------------------------------

MAX_SPEC_KINDS = 4
MAX_STOCK_PER_SPEC = 12


class RestockLineIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    grams: int = Field(..., gt=0, description="整克规格，必须为正整数。", examples=[50])
    count: int = Field(
        ...,
        ge=1,
        le=MAX_STOCK_PER_SPEC,
        description=f"本次补入枚数，单次 1~{MAX_STOCK_PER_SPEC} 枚。",
        examples=[4],
    )


class RestockIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[RestockLineIn] = Field(
        ...,
        min_length=1,
        description=f"补货明细；料柜登记规格至多 {MAX_SPEC_KINDS} 种，每种累计库存至多 {MAX_STOCK_PER_SPEC} 枚。",
    )


class CabinetSpecOut(BaseModel):
    grams: int
    count: int = Field(..., description="当前库存枚数。")


class CabinetOut(BaseModel):
    specs: list[CabinetSpecOut] = Field(..., description="按克重从大到小排列。")
    spec_kinds: int
    max_spec_kinds: int
    max_stock_per_spec: int


class PackLineOut(BaseModel):
    grams: int = Field(..., description="规格克重。")
    count: int = Field(..., description="本包使用该规格的枚数。")


class RequisitionPackOut(BaseModel):
    side: Side
    step_no: int = Field(..., description="该加码在所在侧原录入顺序中的步号。")
    target_grams: int = Field(..., description="该次加码需要的克数。")
    total_pieces: int = Field(..., description="本包总枚数（同克数下取最少枚）。")
    lines: list[PackLineOut] = Field(..., description="本包各规格及枚数。")


class DispenseIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    round_no: int = Field(..., ge=1, description="要发料的轮号。")


class DispenseOut(BaseModel):
    work_order_id: str
    round_no: int
    material_status: Literal["dispensed"]
    replayed: bool = Field(
        ...,
        description="true 表示该轮此前已发料，本次为幂等重试、直接返回原领料单且不再扣料。",
    )
    requisition_id: str
    packs: list[RequisitionPackOut] = Field(
        ..., description="本轮每次加码一包，按侧（left 先）和步号排列。"
    )


class DispenseFailure(BaseModel):
    target_grams: str
    reason: str


class DispenseShortageOut(BaseModel):
    code: Literal["insufficient_stock"]
    message: str
    work_order_id: str
    round_no: int
    failures: list[DispenseFailure] = Field(..., description="配不齐的加码包及原因。")
    cabinet: CabinetOut = Field(..., description="缺料时的当前库存（未扣减）。")
