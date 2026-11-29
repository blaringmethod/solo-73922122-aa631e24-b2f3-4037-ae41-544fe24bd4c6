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
    steps: list[StepOut] = Field(default_factory=list, description="本轮该侧要执行的动作，按原顺序。")


class CurrentRoundOut(BaseModel):
    round_no: int
    total_rounds: int
    left: SideRoundOut
    right: SideRoundOut


class WorkOrderOut(BaseModel):
    id: str
    status: Literal["in_progress", "completed"]
    created_at: str
    updated_at: str
    completed_at: str | None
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
