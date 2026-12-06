"""续绕排程核心（纯函数，不依赖 Web / 数据库）。

坐标约定
--------
经纱沿长度方向展开为整数厘米坐标：``0`` 为起点，``L`` 为全长。
每一段（废边 / 试布）占据区间 ``[start_cm, end_cm)``，长度为整厘米。
接头是两筒纱的分界点，只允许落在：

* 废边段（``kind == "waste"``）；
* 已报废的试布段（``kind == "sample" and scrapped``）。

边界点按“含端点”判定：例如废边 ``[120,140]`` 的末端 140 同时是
下一段试布的起点，接头系在废边边缘上，视为合规。

排程思路
--------
给定按筒序排列、各自尚有可用长度的筒队列，把剩余经纱切成若干区间，
第 j 个区间使用队列第 j 筒，区间长度不得超过该筒剩余长度；
区间之间的内部切点必须是合规接头位。

用分层可行性 DP（按筒序号分层）判断是否存在合法切分，再从起点做
“尽量把当前筒用到最远合规切点”的确定性重建，得到唯一续绕单。
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from typing import Optional

WASTE = "waste"
SAMPLE = "sample"


@dataclass(frozen=True)
class Segment:
    """一段废边或试布。"""

    uid: str
    ord: int
    kind: str  # WASTE / SAMPLE
    length_cm: int
    start_cm: int
    end_cm: int
    name: Optional[str] = None
    scrapped: bool = False

    @property
    def is_joint_zone(self) -> bool:
        """该段是否允许承载接头。"""
        return self.kind == WASTE or (self.kind == SAMPLE and self.scrapped)


@dataclass(frozen=True)
class ConeQueueItem:
    """排程队列中的一筒（筒序 + 当前真实可用长度）。"""

    cone_uid: str
    cone_ord: int
    declared_cm: int
    remaining_cm: int


@dataclass(frozen=True)
class Joint:
    position_cm: int
    segment_uid: str
    segment_kind: str
    segment_name: Optional[str]


@dataclass(frozen=True)
class PlannedStep:
    """续绕单上的一行：某筒负责的区间。"""

    cone_uid: str
    cone_ord: int
    start_cm: int
    end_cm: int
    planned_cm: int
    joint: Optional[Joint]  # 本行结束处的接头；最后一行（到经纱末端）为 None


@dataclass(frozen=True)
class Gap:
    """无解缺口说明。code 供程序判断，message 为中文说明，details 为结构化数据。"""

    code: str
    message: str
    details: dict


@dataclass(frozen=True)
class PlanResult:
    ok: bool
    steps: tuple[PlannedStep, ...] = ()
    joints: tuple[Joint, ...] = ()
    origin_joint: Optional[Joint] = None
    gap: Optional[Gap] = None
    diagnostics: dict = None  # type: ignore[assignment]

    def to_summary(self) -> dict:
        """供 JSON 序列化的精简结构（steps 仍由 service 层补序号）。"""
        return {
            "ok": self.ok,
            "gap": self.gap.__dict__ if self.gap else None,
            "diagnostics": self.diagnostics or {},
        }


def locate_segment(p: int, segments: list[Segment]) -> Optional[Segment]:
    """按半开区间定位坐标 p 所属段；p == L 时归入最后一段。"""
    for seg in segments:
        if seg.start_cm <= p < seg.end_cm:
            return seg
    if segments and p == segments[-1].end_cm:
        return segments[-1]
    return None


def joint_zone_at(p: int, segments: list[Segment]) -> Optional[Segment]:
    """返回坐标 p 处可承载接头的段（端点含）；不合规返回 None。

    segments 已按排列顺序（ord）排列；坐标落在多个合规段交界时取排列靠前的段。
    """
    for seg in segments:
        if seg.is_joint_zone and seg.start_cm <= p <= seg.end_cm:
            return seg
    return None


def _joint_at(p: int, segments: list[Segment]) -> Joint:
    seg = joint_zone_at(p, segments)
    if seg is None:  # 仅在已确认合规的切点上调用
        raise ValueError(f"坐标 {p} 不是合规接头位")
    return Joint(
        position_cm=p,
        segment_uid=seg.uid,
        segment_kind=seg.kind,
        segment_name=seg.name,
    )


def _build_nodes(segments: list[Segment], origin: int, end: int) -> list[int]:
    """所有可能的切分坐标：起点、终点，以及 (origin, end) 内的合规整数接头位。"""
    positions = {origin, end}
    for seg in segments:
        if not seg.is_joint_zone:
            continue
        lo = max(origin + 1, seg.start_cm)
        hi = min(end - 1, seg.end_cm)  # 内部切点必须严格小于经纱终点
        if lo <= hi:
            positions.update(range(lo, hi + 1))
    return sorted(positions)


def _forward_furthest(
    nodes: list[int], queue: list[ConeQueueItem], origin: int
) -> int:
    """前向可达性诊断：不要求走通，返回任何路径能到达的最远坐标。"""
    reachable = {origin}
    furthest = origin
    for item in queue:
        nxt: set[int] = set()
        limit_cap = item.remaining_cm
        for p in reachable:
            upper = p + limit_cap
            for q in nodes:
                if q <= p:
                    continue
                if q > upper:
                    break
                nxt.add(q)
        reachable = nxt
        if not reachable:
            break
        furthest = max(furthest, max(reachable))
    return furthest


def plan_continuation(
    *,
    segments: list[Segment],
    required_blocks: int,
    queue: list[ConeQueueItem],
    origin_cm: int = 0,
    origin_seam_required: bool = False,
) -> PlanResult:
    """生成续绕方案。

    参数
    ----
    segments:
        已计算坐标的段排列。
    required_blocks:
        最低交样块数（未报废试布块数量必须 >= 该值）。
    queue:
        按给定筒序排列的可用筒队列；``remaining_cm`` 为按实绕扣减后的真实余量。
    origin_cm:
        本次排程的起点（续排时为当前绕纱游标 / 回拆点）。
    origin_seam_required:
        起点处是否必然是一个筒间接头（例如前一筒提前用尽，新筒从该点接上）。
        为 True 时起点本身也必须落在合规接头区。
    """
    if not segments:
        return PlanResult(
            ok=False,
            gap=Gap(
                code="EMPTY_LAYOUT",
                message="试布与废边排列为空，无法排程。",
                details={},
            ),
        )

    total_cm = segments[-1].end_cm

    # 1) 交样块数约束：只有未报废的试布块能交样。
    deliverable = [s for s in segments if s.kind == SAMPLE and not s.scrapped]
    if required_blocks > len(deliverable):
        scrapped = [
            {"segment_uid": s.uid, "name": s.name, "length_cm": s.length_cm}
            for s in segments
            if s.kind == SAMPLE and s.scrapped
        ]
        shortfall = required_blocks - len(deliverable)
        return PlanResult(
            ok=False,
            gap=Gap(
                code="QUOTA_SHORT",
                message=(
                    f"规定至少交 {required_blocks} 块试布，当前只有 "
                    f"{len(deliverable)} 块未报废，缺口 {shortfall} 块；"
                    "报废试布只会减少可交块数，无法补足。"
                ),
                details={
                    "required_blocks": required_blocks,
                    "deliverable_blocks": len(deliverable),
                    "shortfall_blocks": shortfall,
                    "scrapped_samples": scrapped,
                },
            ),
        )

    # 已经绕到终点（正常收尾时不应再调用排程）。
    if origin_cm >= total_cm:
        return PlanResult(ok=True, diagnostics={"reason": "already_at_end"})

    # 2) 起点处的强制接头合规性。
    origin_joint: Optional[Joint] = None
    if origin_seam_required:
        zone = joint_zone_at(origin_cm, segments)
        if zone is None:
            at_seg = locate_segment(origin_cm, segments)
            return PlanResult(
                ok=False,
                gap=Gap(
                    code="FORCED_JOINT_ILLEGAL",
                    message=(
                        f"纱筒在 {origin_cm} cm 处提前用尽，下一筒必须在此接头，"
                        f"但该位置落在试布段「{at_seg.name if at_seg else '?'}」"
                        f"（{at_seg.start_cm if at_seg else '?'}-"
                        f"{at_seg.end_cm if at_seg else '?'} cm）内部，"
                        "接头不允许落在未报废试布内；需报废该块后再重排。"
                    ),
                    details={
                        "at_cm": origin_cm,
                        "segment_uid": at_seg.uid if at_seg else None,
                        "segment_name": at_seg.name if at_seg else None,
                        "segment_start_cm": at_seg.start_cm if at_seg else None,
                        "segment_end_cm": at_seg.end_cm if at_seg else None,
                    },
                ),
            )
        origin_joint = _joint_at(origin_cm, segments)

    # 3) 纱量总量约束。
    active_queue = [q for q in queue if q.remaining_cm > 0]
    need_cm = total_cm - origin_cm
    capacity_cm = sum(q.remaining_cm for q in active_queue)
    if capacity_cm < need_cm:
        return PlanResult(
            ok=False,
            gap=Gap(
                code="YARN_SHORT",
                message=(
                    f"剩余经纱需 {need_cm} cm，队列中余纱合计仅 {capacity_cm} cm，"
                    f"长度缺口 {need_cm - capacity_cm} cm（拆下不回用的纱已从余量中扣减）。"
                ),
                details={
                    "origin_cm": origin_cm,
                    "need_cm": need_cm,
                    "capacity_cm": capacity_cm,
                    "gap_cm": need_cm - capacity_cm,
                    "queue": [
                        {
                            "cone_uid": q.cone_uid,
                            "cone_ord": q.cone_ord,
                            "declared_cm": q.declared_cm,
                            "remaining_cm": q.remaining_cm,
                        }
                        for q in queue
                    ],
                },
            ),
        )

    if not active_queue:
        return PlanResult(
            ok=False,
            gap=Gap(
                code="YARN_SHORT",
                message="没有仍有余纱的纱筒可用于续绕。",
                details={"origin_cm": origin_cm, "need_cm": need_cm, "gap_cm": need_cm},
            ),
        )

    # 4) 分层可行性 DP。
    nodes = _build_nodes(segments, origin_cm, total_cm)
    node_index = {p: i for i, p in enumerate(nodes)}
    m = len(active_queue)

    # ok[j][i]：站在节点 nodes[i]、下一个使用队列第 j 筒时，能否走到终点。
    ok = [[False] * len(nodes) for _ in range(m + 1)]
    ok[m][node_index[total_cm]] = True
    for j in range(m - 1, -1, -1):
        cap = active_queue[j].remaining_cm
        good_coords = [nodes[i] for i in range(len(nodes)) if ok[j + 1][i]]
        for i, p in enumerate(nodes):
            if p == total_cm:
                ok[j][i] = True
                continue
            first_after = bisect_right(good_coords, p)
            if first_after < len(good_coords) and good_coords[first_after] <= p + cap:
                ok[j][i] = True

    if not ok[0][node_index[origin_cm]]:
        furthest = _forward_furthest(nodes, active_queue, origin_cm)
        zones = [
            {
                "segment_uid": s.uid,
                "kind": s.kind,
                "name": s.name,
                "start_cm": s.start_cm,
                "end_cm": s.end_cm,
                "length_cm": s.length_cm,
            }
            for s in segments
            if s.is_joint_zone
        ]
        return PlanResult(
            ok=False,
            gap=Gap(
                code="NO_LEGAL_JOINT",
                message=(
                    "余纱总量足够，但按筒序与各筒长度无法把接头全部安排在废边/"
                    "已报废试布内：当前筒够不到下一个合规接头位。"
                    f"最多只能续绕到 {furthest} cm，距终点还差 "
                    f"{total_cm - furthest} cm；可报废挡路的试布块或补充余纱筒。"
                ),
                details={
                    "origin_cm": origin_cm,
                    "total_cm": total_cm,
                    "furthest_reachable_cm": furthest,
                    "gap_cm": total_cm - furthest,
                    "joint_zones": zones,
                    "queue": [
                        {
                            "cone_uid": q.cone_uid,
                            "cone_ord": q.cone_ord,
                            "remaining_cm": q.remaining_cm,
                        }
                        for q in active_queue
                    ],
                },
            ),
        )

    # 5) 确定性重建：每一步选“最远的可行切点”，尽量用满当前筒。
    steps: list[PlannedStep] = []
    joints: list[Joint] = []
    p = origin_cm
    j = 0
    while p < total_cm:
        if j >= m:  # 理论上不会发生（DP 已保证）
            return PlanResult(
                ok=False,
                gap=Gap(
                    code="INTERNAL_ERROR",
                    message="排程重建失败：筒队列耗尽。",
                    details={"at_cm": p},
                ),
            )
        cap = active_queue[j].remaining_cm
        upper = min(total_cm, p + cap)
        candidates = [
            q
            for q in nodes
            if p < q <= upper and ok[j + 1][node_index[q]]
        ]
        if not candidates:  # 理论上不会发生
            return PlanResult(
                ok=False,
                gap=Gap(
                    code="INTERNAL_ERROR",
                    message="排程重建失败：找不到下一步切点。",
                    details={"at_cm": p, "cone_ord": active_queue[j].cone_ord},
                ),
            )
        q = max(candidates)
        item = active_queue[j]
        joint = None if q == total_cm else _joint_at(q, segments)
        if joint is not None:
            joints.append(joint)
        steps.append(
            PlannedStep(
                cone_uid=item.cone_uid,
                cone_ord=item.cone_ord,
                start_cm=p,
                end_cm=q,
                planned_cm=q - p,
                joint=joint,
            )
        )
        p = q
        j += 1

    return PlanResult(
        ok=True,
        steps=tuple(steps),
        joints=tuple(joints),
        origin_joint=origin_joint,
        diagnostics={
            "nodes": len(nodes),
            "cones_used": len(steps),
            "total_planned_cm": sum(s.planned_cm for s in steps),
        },
    )
