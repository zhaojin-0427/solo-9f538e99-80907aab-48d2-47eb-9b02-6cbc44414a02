"""FastAPI 请求模型（长度一律整厘米，使用 StrictInt 拒绝小数/布尔）。"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

SegmentKind = Literal["waste", "sample"]

_ORDER_EXAMPLE = {
    "title": "试布批次-001",
    "required_blocks": 2,
    "segments": [
        {"id": "w0", "kind": "waste", "name": "头道废边", "length_cm": 20},
        {"id": "s1", "kind": "sample", "name": "试布A", "length_cm": 100},
        {"id": "w1", "kind": "waste", "name": "间隔废边", "length_cm": 20},
        {"id": "s2", "kind": "sample", "name": "试布B", "length_cm": 100},
        {"id": "w2", "kind": "waste", "name": "尾废边", "length_cm": 20},
    ],
    "cones": [
        {"id": "c1", "label": "余纱筒1", "length_cm": 160},
        {"id": "c2", "label": "余纱筒2", "length_cm": 160},
    ],
}


class SegmentIn(BaseModel):
    id: Optional[str] = Field(default=None, description="段的业务编号，可省略；省略时服务端生成")
    kind: SegmentKind = Field(..., description="waste=废边，sample=试布")
    length_cm: StrictInt = Field(..., ge=1, le=1_000_000, description="段长（整厘米）")
    name: Optional[str] = Field(default=None, description="段名称，如“试布A1”“头道废边”")
    scrapped: bool = Field(
        default=False,
        description="该试布是否已是报废块（仅 sample 有意义）；报废试布内允许落接头",
    )


class ConeIn(BaseModel):
    id: Optional[str] = Field(default=None, description="筒的业务编号，可省略")
    length_cm: StrictInt = Field(..., ge=1, le=1_000_000, description="该筒余纱长度（整厘米）")
    label: Optional[str] = Field(default=None, description="筒标签/色号备注")


class OrderCreate(BaseModel):
    model_config = ConfigDict(json_schema_extra={"example": _ORDER_EXAMPLE})

    title: Optional[str] = Field(default=None, description="工单标题")
    required_blocks: StrictInt = Field(
        ..., ge=0, le=10_000, description="最低交样块数（未报废试布块）"
    )
    segments: list[SegmentIn] = Field(
        ..., min_length=1, max_length=500, description="试布与废边的排列（按经纱方向顺序）"
    )
    cones: list[ConeIn] = Field(
        ..., min_length=1, max_length=8, description="至多 8 筒同色余纱，数组顺序即给定筒序"
    )


class ReportIn(BaseModel):
    model_config = ConfigDict(json_schema_extra={"example": {"step_no": 1, "actual_cm": 140}})

    step_no: StrictInt = Field(..., ge=1, description="当前续绕单上的步骤号（从 1 开始）")
    actual_cm: StrictInt = Field(
        ..., ge=0, le=1_000_000, description="绕工凭步骤号报的实绕长度（整厘米）"
    )


class BreakIn(BaseModel):
    model_config = ConfigDict(json_schema_extra={"example": {"step_no": 1, "wound_cm": 60}})

    step_no: StrictInt = Field(..., ge=1, description="断纱时正在执行的步骤号")
    wound_cm: Optional[StrictInt] = Field(
        default=None, ge=0, description="本步骤断前已实绕长度；与 at_cm 二选一"
    )
    at_cm: Optional[StrictInt] = Field(
        default=None, ge=0, description="断口在经纱上的绝对坐标；与 wound_cm 二选一"
    )

    @model_validator(mode="after")
    def _check_location(self) -> "BreakIn":
        if (self.wound_cm is None) == (self.at_cm is None):
            raise ValueError("wound_cm 与 at_cm 必须且只能提供一个")
        return self


class RewindIn(BaseModel):
    note: Optional[str] = None


class ScrapIn(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"example": {"segment_id": "s1", "reason": "自测报废"}}
    )

    segment_id: Optional[str] = Field(
        default=None,
        description=(
            "要报废的试布段 id（业务 id 或服务端 uid）。可省略：省略时按短报记录的实际用尽点定位应报废试布；"
            "提供时必须与用尽点所在试布一致，否则退回且不落账"
        ),
    )
    at_cm: Optional[StrictInt] = Field(
        default=None,
        ge=0,
        description=(
            "报废确认位置（整厘米）。可省略：省略时取短报记录的实际用尽点；"
            "提供时必须等于实际用尽点，否则退回且保留待确认状态"
        ),
    )
    reason: Optional[str] = None
