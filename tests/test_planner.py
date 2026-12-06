"""planner 纯函数单元测试： canonical 方案、接头约束、各类缺口、确定性。"""

from __future__ import annotations

import pytest

from app.planner import (
    ConeQueueItem,
    Segment,
    joint_zone_at,
    plan_continuation,
)


def seg(uid, kind, length, start, name=None, scrapped=False):
    return Segment(
        uid=uid, ord=0, kind=kind, length_cm=length,
        start_cm=start, end_cm=start + length, name=name, scrapped=scrapped,
    )


BASE_SEGMENTS = [
    seg("w0", "waste", 20, 0, "头废"),
    seg("s1", "sample", 100, 20, "试布A"),
    seg("w1", "waste", 20, 120, "间废"),
    seg("s2", "sample", 100, 140, "试布B"),
    seg("w2", "waste", 20, 240, "尾废"),
]


def queue(*lengths, start_ord=0):
    return [
        ConeQueueItem(cone_uid=f"c{i}", cone_ord=start_ord + i,
                      declared_cm=ln, remaining_cm=ln)
        for i, ln in enumerate(lengths)
    ]


def test_canonical_plan_base_example():
    r = plan_continuation(segments=BASE_SEGMENTS, required_blocks=2, queue=queue(160, 160))
    assert r.ok, r.gap
    assert [(s.cone_ord, s.start_cm, s.end_cm, s.planned_cm) for s in r.steps] == [
        (0, 0, 140, 140),   # 筒1 用到 W1 末端（140 = W1 与 S2 交界）
        (1, 140, 260, 120),  # 筒2 覆盖余下 120
    ]
    assert len(r.joints) == 1
    assert r.joints[0].position_cm == 140
    assert r.joints[0].segment_uid == "w1"
    assert r.origin_joint is None


def test_every_joint_must_be_in_zone_and_intervals_cover():
    configs = [
        (BASE_SEGMENTS, 2, [150, 150]),
        (BASE_SEGMENTS, 2, [140, 100, 20]),   # 三筒：0→140(W1)→240(W2 起点)→260
        (BASE_SEGMENTS, 1, [300]),
        (
            [seg("s0", "sample", 80, 0, "长样"), seg("w0", "waste", 10, 80),
             seg("s1", "sample", 40, 90), seg("w1", "waste", 10, 130)],
            1, [90, 50],
        ),
    ]
    for segments, req, cones in configs:
        qitems = queue(*cones)
        rem_by_ord = {q.cone_ord: q.remaining_cm for q in qitems}
        r = plan_continuation(segments=segments, required_blocks=req, queue=qitems)
        assert r.ok, f"应可行但返回缺口: {r.gap}"
        p = 0
        for st in r.steps:
            assert st.start_cm == p
            assert st.planned_cm <= rem_by_ord[st.cone_ord]
            if st.joint:
                assert joint_zone_at(st.joint.position_cm, segments) is not None
                assert st.joint.position_cm == st.end_cm
            p = st.end_cm
        assert p == segments[-1].end_cm


def test_quota_short_gap():
    r = plan_continuation(segments=BASE_SEGMENTS, required_blocks=3, queue=queue(160, 160))
    assert not r.ok
    assert r.gap.code == "QUOTA_SHORT"
    assert r.gap.details["deliverable_blocks"] == 2
    assert r.gap.details["shortfall_blocks"] == 1


def test_scrapped_sample_relaxes_joint_zones_and_quota_counts():
    segs = [
        seg("w0", "waste", 20, 0),
        seg("s1", "sample", 100, 20, scrapped=True),
        seg("w1", "waste", 20, 120),
        seg("s2", "sample", 100, 140),
        seg("w2", "waste", 20, 240),
    ]
    # 只有 s2 可交，required=1 可行；接头可以落在报废的 s1 内。
    r = plan_continuation(segments=segs, required_blocks=1, queue=queue(60, 200))
    assert r.ok, r.gap
    # 筒1 容量 60：贪心最远可行切点受后续约束，至少应产生位于 s1 内的接头机会
    joint_positions = [j.position_cm for j in r.joints]
    assert any(20 <= p <= 120 for p in joint_positions) or r.steps[0].end_cm == 260


def test_yarn_short_gap_reports_exact_deficit():
    r = plan_continuation(segments=BASE_SEGMENTS, required_blocks=2, queue=queue(100))
    assert not r.ok
    assert r.gap.code == "YARN_SHORT"
    assert r.gap.details["need_cm"] == 260
    assert r.gap.details["capacity_cm"] == 100
    assert r.gap.details["gap_cm"] == 160


def test_forced_seam_inside_good_sample_is_gap():
    r = plan_continuation(
        segments=BASE_SEGMENTS, required_blocks=2, queue=queue(160),
        origin_cm=60, origin_seam_required=True,
    )
    assert not r.ok
    assert r.gap.code == "FORCED_JOINT_ILLEGAL"
    assert r.gap.details["at_cm"] == 60
    assert r.gap.details["segment_uid"] == "s1"


def test_forced_seam_in_waste_is_allowed():
    r = plan_continuation(
        segments=BASE_SEGMENTS, required_blocks=2, queue=queue(160),
        origin_cm=125, origin_seam_required=True,
    )
    assert r.ok, r.gap
    assert r.origin_joint is not None
    assert r.origin_joint.position_cm == 125
    assert r.origin_joint.segment_uid == "w1"
    assert r.steps[0].start_cm == 125
    assert r.steps[0].end_cm == 260


def test_geometry_gap_when_first_cone_cannot_reach_zone():
    segs = [
        seg("s0", "sample", 500, 0, "长试布"),
        seg("w0", "waste", 20, 500),
        seg("s1", "sample", 10, 520),
        seg("w1", "waste", 10, 530),
    ]
    r = plan_continuation(segments=segs, required_blocks=1, queue=queue(100, 500))
    assert not r.ok
    assert r.gap.code == "NO_LEGAL_JOINT"
    assert r.gap.details["furthest_reachable_cm"] == 0
    assert r.gap.details["gap_cm"] == 540


def test_rewind_queue_uses_reduced_remaining_same_cone():
    """回拆后同一筒带着扣减后的真实余量重新入队（拆下的纱不回用）。"""
    segs = BASE_SEGMENTS
    # 断在 60，回拆到 20（W0 末端）；c1 已耗 60（断前实绕），余 100；c2 余 160。
    queue_items = [
        ConeQueueItem("c1", 0, 160, 100),
        ConeQueueItem("c2", 1, 160, 160),
    ]
    r = plan_continuation(
        segments=segs, required_blocks=2, queue=queue_items,
        origin_cm=20, origin_seam_required=True,
    )
    assert r.ok, r.gap
    assert [(s.cone_ord, s.start_cm, s.end_cm, s.planned_cm) for s in r.steps] == [
        (0, 20, 120, 100),  # c1 恰好用完剩余 100，接头@120（W1 起点）
        (1, 120, 260, 140),
    ]


def test_deterministic():
    r1 = plan_continuation(segments=BASE_SEGMENTS, required_blocks=2, queue=queue(160, 160))
    r2 = plan_continuation(segments=BASE_SEGMENTS, required_blocks=2, queue=queue(160, 160))
    assert [(s.start_cm, s.end_cm) for s in r1.steps] == [(s.start_cm, s.end_cm) for s in r2.steps]


def test_zero_remaining_cones_skipped():
    r = plan_continuation(
        segments=BASE_SEGMENTS, required_blocks=2,
        queue=[ConeQueueItem("c0", 0, 50, 0), ConeQueueItem("c1", 1, 260, 260)],
        origin_cm=0,
    )
    assert r.ok, r.gap
    assert len(r.steps) == 1
    assert r.steps[0].cone_ord == 1
