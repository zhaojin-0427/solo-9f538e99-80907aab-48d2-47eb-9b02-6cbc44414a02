"""端到端 API 测试：建单排程、幂等报数、提前用尽重排、断纱拆回/报废、无解缺口、校验、持久化。"""

from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app import db as dbmod
from app.main import create_app

from .conftest import base_payload, legal_sheet_check


def create_order(client: TestClient, payload: dict | None = None) -> dict:
    r = client.post("/api/orders", json=payload or base_payload())
    assert r.status_code == 201, r.text
    return r.json()


def post_report(client: TestClient, oid: str, step_no: int, actual: int) -> "Response":  # noqa: F821
    return client.post(f"/api/orders/{oid}/reports", json={"step_no": step_no, "actual_cm": actual})


# ---------------------------------------------------------------------------
# 基础演示与文档
# ---------------------------------------------------------------------------


def test_health_docs_and_openapi(client: TestClient):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json()["status"] == "ok"

    r = client.get("/docs")
    assert r.status_code == 200 and "swagger" in r.text.lower()

    spec = client.get("/openapi.json").json()
    paths = set(spec["paths"])
    for p in [
        "/api/orders",
        "/api/orders/{order_id}",
        "/api/orders/{order_id}/reports",
        "/api/orders/{order_id}/breaks",
        "/api/orders/{order_id}/breaks/{incident_id}/rewind",
        "/api/orders/{order_id}/breaks/{incident_id}/scrap",
        "/api/orders/{order_id}/scrap",
    ]:
        assert p in paths, p


def test_create_order_returns_legal_sheet_with_usage_and_joints(client: TestClient):
    order = create_order(client)
    assert order["status"] == "in_progress"
    assert order["total_cm"] == 260
    assert order["required_blocks"] == 2
    assert order["deliverable_blocks"] == 2

    sheet = order["current_sheet"]
    assert sheet["rev"] == 1
    assert [(s["step_no"], s["cone_id"], s["planned_cm"]) for s in sheet["steps"]] == [
        (1, "c1", 140),
        (2, "c2", 120),
    ]
    assert sheet["joints"] == [
        {"position_cm": 140, "segment_id": "w1", "segment_kind": "waste",
         "segment_uid": sheet["joints"][0]["segment_uid"], "segment_name": "间隔废边"}
    ]
    assert [u["cone_id"] for u in sheet["cone_usage"]] == ["c1", "c2"]
    assert [u["planned_usage_cm"] for u in sheet["cone_usage"]] == [140, 120]
    legal_sheet_check(order)

    # 工单列表可见
    listing = client.get("/api/orders").json()
    assert any(o["id"] == order["id"] for o in listing)

    # 事件流含建单与首版排程
    etypes = [e["type"] for e in order["events"]]
    assert "order_created" in etypes and "plan_created" in etypes


# ---------------------------------------------------------------------------
# 报数、幂等、顺序与校验
# ---------------------------------------------------------------------------


def test_report_idempotent_and_full_completion(client: TestClient):
    order = create_order(client)
    oid = order["id"]

    r = post_report(client, oid, 1, 140)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["duplicate"] is False
    assert body["order"]["status"] == "in_progress"
    sheet = body["order"]["current_sheet"]
    assert sheet["steps"][0]["status"] == "done"
    assert sheet["steps"][1]["status"] == "active"
    c1 = next(c for c in body["order"]["cones"] if c["id"] == "c1")
    assert c1["consumed_cm"] == 140 and c1["remaining_cm"] == 20

    # 重报同一进一步骤：只记一笔，消耗不重复
    r2 = post_report(client, oid, 1, 140)
    assert r2.status_code == 200
    b2 = r2.json()
    assert b2["duplicate"] is True
    assert len(b2["order"]["reports"]) == 1
    c1 = next(c for c in b2["order"]["cones"] if c["id"] == "c1")
    assert c1["consumed_cm"] == 140

    # 用全局步骤号重报也命中同一笔
    r3 = post_report(client, oid, 1, 140)  # 首版 step_no 与 global 都是 1
    assert r3.json()["duplicate"] is True

    # 第二步报足 → 完成
    r = post_report(client, oid, 2, 120)
    assert r.status_code == 200, r.text
    final = r.json()["order"]
    assert final["status"] == "completed"
    assert final["cursor_cm"] == 260
    assert any(e["type"] == "completed" for e in final["events"])
    legal_sheet_check(final)

    # 完成后重报末步仍是幂等返回
    r = post_report(client, oid, 2, 120)
    assert r.json()["duplicate"] is True
    assert len(client.get(f"/api/orders/{oid}").json()["reports"]) == 2


def test_report_order_and_value_validation(client: TestClient):
    order = create_order(client)
    oid = order["id"]

    # 跳步报数
    r = post_report(client, oid, 2, 120)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "STEP_NOT_CURRENT"

    # 超计划
    r = post_report(client, oid, 1, 999)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "ACTUAL_EXCEEDS_PLAN"

    # 不存在的步骤号
    r = post_report(client, oid, 9, 10)
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "STEP_NOT_FOUND"

    # 小数长度被 StrictInt 拒绝
    r = client.post(f"/api/orders/{oid}/reports", json={"step_no": 1, "actual_cm": 12.5})
    assert r.status_code == 422


def test_request_validation_limits(client: TestClient):
    # 9 筒超限
    payload = base_payload(cones=[{"id": f"c{i}", "length_cm": 100} for i in range(9)])
    r = client.post("/api/orders", json=payload)
    assert r.status_code == 422

    # 段长小数
    p = base_payload()
    p["segments"][0]["length_cm"] = 12.5
    assert client.post("/api/orders", json=p).status_code == 422

    # 空排列 / 空筒
    assert client.post("/api/orders", json=base_payload(segments=[])).status_code == 422
    assert client.post("/api/orders", json=base_payload(cones=[])).status_code == 422

    # 负的最低块数
    assert client.post("/api/orders", json=base_payload(required_blocks=-1)).status_code == 422

    # 断纱位置二选一校验
    order = create_order(client)
    r = client.post(f"/api/orders/{order['id']}/breaks",
                    json={"step_no": 1, "wound_cm": 10, "at_cm": 30})
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# 提前用尽 → 按实绕重排
# ---------------------------------------------------------------------------


def test_early_exhaustion_replans_at_legal_waste_point(client: TestClient):
    order = create_order(client)  # 首版 step1 计划 140（c1=160）
    oid = order["id"]

    # 只实绕 125，落在 W1 [120,140] 内 → 提前用尽，强制接头合规，自动重排
    r = post_report(client, oid, 1, 125)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["duplicate"] is False
    replan = body["replan"]
    assert replan and replan["ok"] is True and replan["rev"] == 2
    assert replan["trigger"] == "report_exhausted"

    order2 = body["order"]
    assert order2["status"] == "in_progress"
    assert order2["plan_rev"] == 2
    assert order2["cursor_cm"] == 125

    sheet2 = order2["current_sheet"]
    assert sheet2["rev"] == 2
    assert len(sheet2["steps"]) == 1
    st = sheet2["steps"][0]
    assert (st["step_no"], st["cone_id"], st["start_cm"], st["end_cm"], st["planned_cm"]) == (
        1, "c2", 125, 260, 135
    )
    assert sheet2["origin_joint"]["position_cm"] == 125
    assert sheet2["origin_joint"]["segment_id"] == "w1"
    legal_sheet_check(order2)

    # 旧版未做步骤已停用；已报步骤保留 done
    rev1 = next(rv for rv in order2["revisions"] if rv["rev"] == 1)
    statuses = {s["step_no"]: s["status"] for s in rev1["sheet"]["steps"]}
    assert statuses == {1: "done", 2: "disabled"}

    c1 = next(c for c in order2["cones"] if c["id"] == "c1")
    assert c1["exhausted"] is True and c1["consumed_cm"] == 125

    # 新单第 1 步报足 → 整单完成
    r = post_report(client, oid, 1, 135)
    assert r.status_code == 200, r.text
    final = r.json()["order"]
    assert final["status"] == "completed"
    assert sum(w["length_cm"] for w in final["windings"] if w["kind"] == "report") == 260
    etypes = [e["type"] for e in final["events"]]
    assert "cone_exhausted_early" in etypes and "replan" in etypes


def test_early_exhaustion_in_good_sample_requires_scrap_decision(client: TestClient):
    payload = base_payload(required_blocks=1, cones=[{"id": "c1", "length_cm": 160},
                                                    {"id": "c2", "length_cm": 220}])
    order = create_order(client, payload)
    oid = order["id"]
    # 实绕 60 → 用尽点 60 位于合格试布 S1 [20,120)
    r = post_report(client, oid, 1, 60)
    body = r.json()
    assert body["replan"]["ok"] is False
    assert body["replan"]["gap"]["code"] == "FORCED_JOINT_ILLEGAL"
    order1 = body["order"]
    assert order1["status"] == "awaiting_decision"
    assert order1["pending_decision"]["at_cm"] == 60

    # 不处理决策直接对未报步骤报数 → 409（重报已记录的 step1 则走幂等返回）
    assert post_report(client, oid, 2, 1).status_code == 409
    dup = post_report(client, oid, 1, 60).json()
    assert dup["duplicate"] is True

    # 报废 S1 后重排成功
    r = client.post(f"/api/orders/{oid}/scrap", json={"segment_id": "s1", "reason": "自测报废"})
    assert r.status_code == 200, r.text
    rb = r.json()
    assert rb["outcome"] == "replanned"
    order2 = rb["order"]
    assert order2["segments"][1]["scrapped"] is True
    assert order2["status"] == "in_progress"
    sheet = order2["current_sheet"]
    assert sheet["origin_joint"]["segment_id"] == "s1"
    assert sheet["steps"][0]["cone_id"] == "c2"
    assert sheet["steps"][0]["planned_cm"] == 200  # 60 → 260
    legal_sheet_check(order2)

    r = post_report(client, oid, sheet["steps"][0]["step_no"], 200)
    assert r.json()["order"]["status"] == "completed"


def test_scrap_decision_quota_shortfall_is_no_solution_but_records_kept(client: TestClient):
    payload = base_payload(required_blocks=2, cones=[{"id": "c1", "length_cm": 160},
                                                    {"id": "c2", "length_cm": 220}])
    order = create_order(client, payload)
    oid = order["id"]
    post_report(client, oid, 1, 60)  # 进入 awaiting_decision

    r = client.post(f"/api/orders/{oid}/scrap", json={"segment_id": "s1"})
    assert r.status_code == 200
    body = r.json()
    assert body["outcome"] == "no_solution"
    assert body["gap"]["code"] == "QUOTA_SHORT"
    assert body["gap"]["details"]["shortfall_blocks"] == 1

    detail = client.get(f"/api/orders/{oid}").json()
    assert detail["status"] == "no_solution"
    assert detail["gap"]["code"] == "QUOTA_SHORT"
    assert any(s["id"] == "s1" and s["scrapped"] for s in detail["segments"])
    # 实绕与事件记录仍在
    assert len(detail["windings"]) >= 1
    assert any(e["type"] == "scrap" for e in detail["events"])
    assert any(e["type"] == "plan_failed" for e in detail["events"])
    # 无解后不能对未报步骤再报数；已记录步骤的重报仍幂等
    assert post_report(client, oid, 2, 10).status_code == 409
    assert post_report(client, oid, 1, 60).json()["duplicate"] is True
    assert len(detail["reports"]) == 1


# ---------------------------------------------------------------------------
# 断纱：拆回废边 / 报废再接
# ---------------------------------------------------------------------------


def _break_at_s1(client, order: dict, wound: int = 60) -> dict:
    r = client.post(
        f"/api/orders/{order['id']}/breaks",
        json={"step_no": 1, "wound_cm": wound},
    )
    assert r.status_code == 201, r.text
    return r.json()


def test_break_in_sample_rewind_to_previous_waste_and_replan(client: TestClient):
    order = create_order(client)  # cones 160/160
    oid = order["id"]
    br = _break_at_s1(client, order, wound=60)
    inc = br["incident"]
    assert inc["status"] == "open"
    assert inc["at_cm"] == 60 and inc["segment_uid"] == br["order"]["segments"][1]["uid"]
    assert br["order"]["status"] == "break_open"
    c1 = next(c for c in br["order"]["cones"] if c["id"] == "c1")
    assert c1["consumed_cm"] == 60  # 断前实绕已计入该筒消耗

    # 断纱未处理时报数被拒
    assert post_report(client, oid, 1, 10).status_code == 409

    r = client.post(f"/api/orders/{oid}/breaks/{inc['id']}/rewind", json={"note": "自测拆回"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["outcome"] == "replanned"
    assert body["rewind"]["from_cm"] == 60
    assert body["rewind"]["to_cm"] == 20          # 上一道废边 W0 末端
    assert body["rewind"]["removed_cm"] == 40
    assert body["rewind"]["removed_yarn_reused"] is False

    order2 = body["order"]
    assert order2["status"] == "in_progress"
    assert order2["cursor_cm"] == 20
    sheet = order2["current_sheet"]
    assert sheet["rev"] == 2
    assert [(s["step_no"], s["cone_id"], s["start_cm"], s["end_cm"], s["planned_cm"])
             for s in sheet["steps"]] == [
        (1, "c1", 20, 120, 100),   # 同一筒扣掉断前 60 后余 100，拆下 40 不回用
        (2, "c2", 120, 260, 140),
    ]
    assert sheet["origin_joint"]["position_cm"] == 20
    legal_sheet_check(order2)

    # 重复处理同一事故 → 409
    r2 = client.post(f"/api/orders/{oid}/breaks/{inc['id']}/rewind", json={})
    assert r2.status_code == 409
    assert r2.json()["error"]["code"] == "INCIDENT_RESOLVED"

    # 按新单报足并完工
    assert post_report(client, oid, 1, 100).status_code == 200
    r = post_report(client, oid, 2, 140)
    assert r.status_code == 200, r.text
    final = r.json()["order"]
    assert final["status"] == "completed"
    # 毛耗纱 = 断前 60 + 新步骤 100 + 140 = 300；其中 40 拆下报废，成品经纱 260
    gross = sum(w["length_cm"] for w in final["windings"])
    assert gross == 300
    c1_final = next(c for c in final["cones"] if c["id"] == "c1")
    assert c1_final["consumed_cm"] == 160 and c1_final["remaining_cm"] == 0
    rewind_event = next(e for e in final["events"] if e["type"] == "rewind")
    assert rewind_event["payload"]["removed_cm"] == 40
    assert final["incidents"][0]["status"] == "resolved_rewind"


def test_break_in_sample_scrap_block_and_continue(client: TestClient):
    payload = base_payload(required_blocks=1, cones=[{"id": "c1", "length_cm": 150},
                                                    {"id": "c2", "length_cm": 150}])
    order = create_order(client, payload)
    oid = order["id"]
    br = _break_at_s1(client, order, wound=60)
    inc_id = br["incident"]["id"]

    r = client.post(f"/api/orders/{oid}/breaks/{inc_id}/scrap")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["outcome"] == "replanned"
    order2 = body["order"]
    assert order2["segments"][1]["scrapped"] is True  # S1 报废
    assert order2["deliverable_blocks"] == 1
    sheet = order2["current_sheet"]
    assert sheet["origin_joint"]["segment_id"] == "s1"  # 断口在报废块内，接头合规
    assert [(s["cone_id"], s["start_cm"], s["end_cm"], s["planned_cm"]) for s in sheet["steps"]] == [
        ("c1", 60, 140, 80),
        ("c2", 140, 260, 120),
    ]
    legal_sheet_check(order2)

    assert post_report(client, oid, 1, 80).status_code == 200
    r = post_report(client, oid, 2, 120)
    assert r.json()["order"]["status"] == "completed"
    final = client.get(f"/api/orders/{oid}").json()
    assert final["incidents"][0]["status"] == "resolved_scrap"
    assert any(e["type"] == "scrap" for e in final["events"])


def test_break_scrap_below_required_blocks_gives_gap_and_keeps_records(client: TestClient):
    order = create_order(client)  # required_blocks=2，S1/S2 两块好布
    oid = order["id"]
    inc_id = _break_at_s1(client, order, wound=30)["incident"]["id"]

    r = client.post(f"/api/orders/{oid}/breaks/{inc_id}/scrap")
    assert r.status_code == 200
    body = r.json()
    assert body["outcome"] == "no_solution"
    assert body["gap"]["code"] == "QUOTA_SHORT"
    assert body["gap"]["details"]["required_blocks"] == 2
    assert body["gap"]["details"]["deliverable_blocks"] == 1

    detail = client.get(f"/api/orders/{oid}").json()
    assert detail["status"] == "no_solution"
    # 实绕记录（断前 30cm）与事故、事件均保留
    assert sum(w["length_cm"] for w in detail["windings"]) == 30
    assert detail["incidents"][0]["status"] == "resolved_scrap"


def test_break_outside_sample_rejected(client: TestClient):
    order = create_order(client)
    oid = order["id"]
    # step1 区间 [0,140)；at_cm=10 落在 W0 废边 [0,20)
    r = client.post(f"/api/orders/{oid}/breaks", json={"step_no": 1, "at_cm": 10})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "BREAK_NOT_IN_SAMPLE"

    # 断口超出步骤区间
    r = client.post(f"/api/orders/{oid}/breaks", json={"step_no": 1, "at_cm": 150})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "BREAK_OUTSIDE_STEP"


def test_rewind_without_preceding_waste_conflicts(client: TestClient):
    # 排列以试布开头，断在第一块试布内 → 没有上一道废边，只能报废
    payload = {
        "required_blocks": 1,
        "segments": [
            {"id": "s0", "kind": "sample", "name": "开头试布", "length_cm": 100},
            {"id": "w0", "kind": "waste", "length_cm": 20},
            {"id": "s1", "kind": "sample", "length_cm": 100},
        ],
        "cones": [{"id": "c1", "length_cm": 220}],
    }
    order = create_order(client, payload)
    oid = order["id"]
    # 首版单筒覆盖 [0,220)（220 筒容 >= 全长 220），step1 即整段
    br = client.post(f"/api/orders/{oid}/breaks", json={"step_no": 1, "wound_cm": 40})
    assert br.status_code == 201, br.text
    inc_id = br.json()["incident"]["id"]
    r = client.post(f"/api/orders/{oid}/breaks/{inc_id}/rewind", json={})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "NO_PRECEDING_WASTE"
    # 报废路径仍可用
    r = client.post(f"/api/orders/{oid}/breaks/{inc_id}/scrap")
    assert r.status_code == 200
    assert r.json()["outcome"] in ("replanned", "no_solution")


# ---------------------------------------------------------------------------
# 报废确认：以短报实际用尽点为准，错报退回，历史工单核对 / 待核
# ---------------------------------------------------------------------------


def test_scrap_confirm_omitted_fields_uses_actual_exhaustion_point(client: TestClient):
    """确认时省略位置/段号：按短报用尽点照常办理，并从实绕点续绕。"""
    payload = base_payload(required_blocks=1, cones=[{"id": "c1", "length_cm": 160},
                                                    {"id": "c2", "length_cm": 220}])
    order = create_order(client, payload)
    oid = order["id"]
    post_report(client, oid, 1, 60)  # 用尽点 60 在试布 S1 [20,120)

    r = client.post(f"/api/orders/{oid}/scrap", json={})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["outcome"] == "replanned"
    assert body["scrap"]["at_cm"] == 60
    assert body["scrap"]["segment_uid"] == order["segments"][1]["uid"]
    assert body["verified_from_report"]["actual_exhaustion_cm"] == 60
    assert body["order"]["status"] == "in_progress"
    sheet = body["order"]["current_sheet"]
    assert sheet["origin_cm"] == 60
    assert sheet["steps"][0]["start_cm"] == 60
    assert sheet["steps"][0]["end_cm"] == 260
    legal_sheet_check(body["order"])


def test_scrap_confirm_wrong_position_rejected_and_state_kept(client: TestClient):
    """确认时填了别处的位置：退回，保留待确认状态与原台账（不报废、不续绕）。"""
    payload = base_payload(required_blocks=1, cones=[{"id": "c1", "length_cm": 160},
                                                    {"id": "c2", "length_cm": 220}])
    order = create_order(client, payload)
    oid = order["id"]
    post_report(client, oid, 1, 60)

    before = client.get(f"/api/orders/{oid}").json()
    assert before["status"] == "awaiting_decision"
    assert before["cursor_cm"] == 60

    # 填 S2 内的 180：位置既不是用尽点 60，也不是待报废块 S1
    r = client.post(f"/api/orders/{oid}/scrap", json={"at_cm": 180})
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "SCRAP_POSITION_MISMATCH"
    assert err["details"]["given_at_cm"] == 180
    assert err["details"]["actual_exhaustion_cm"] == 60

    after = client.get(f"/api/orders/{oid}").json()
    assert after["status"] == "awaiting_decision"
    assert after["plan_rev"] == before["plan_rev"]
    assert after["cursor_cm"] == before["cursor_cm"]
    assert len(after["reports"]) == len(before["reports"])
    assert len(after["windings"]) == len(before["windings"])
    assert sum(1 for s in after["segments"] if s["scrapped"]) == 0
    assert after["pending_decision"]["at_cm"] == 60

    # 再换一个“别处”的段号 S2（位置仍取用尽点）也应退回
    r = client.post(f"/api/orders/{oid}/scrap", json={"segment_id": "s2"})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "SCRAP_TARGET_MISMATCH"
    after2 = client.get(f"/api/orders/{oid}").json()
    assert after2["status"] == "awaiting_decision"
    assert sum(1 for s in after2["segments"] if s["scrapped"]) == 0

    # 用正确位置（= 用尽点）照常办理
    r = client.post(f"/api/orders/{oid}/scrap", json={"at_cm": 60, "segment_id": "s1"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["outcome"] == "replanned"
    assert body["order"]["segments"][1]["scrapped"] is True
    assert body["order"]["current_sheet"]["steps"][0]["start_cm"] == 60


def test_scrap_confirm_wrong_block_rejected(client: TestClient):
    """位置对、段号错：退回且不落账，保留待确认。"""
    payload = base_payload(required_blocks=1, cones=[{"id": "c1", "length_cm": 160},
                                                    {"id": "c2", "length_cm": 220}])
    order = create_order(client, payload)
    oid = order["id"]
    post_report(client, oid, 1, 60)

    r = client.post(f"/api/orders/{oid}/scrap", json={"at_cm": 60, "segment_id": "s2"})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "SCRAP_TARGET_MISMATCH"
    detail = client.get(f"/api/orders/{oid}").json()
    assert detail["status"] == "awaiting_decision"
    assert sum(1 for s in detail["segments"] if s["scrapped"]) == 0


def test_scrap_confirm_no_plan_keeps_confirmed_scrap_and_gap(client: TestClient):
    """正确确认后算不出新单：报废与缺口都保留（no_solution），后续新报数被拒。"""
    order = create_order(client)  # required_blocks=2，S1/S2 两块
    oid = order["id"]
    post_report(client, oid, 1, 60)  # 进入 awaiting_decision

    r = client.post(f"/api/orders/{oid}/scrap", json={"segment_id": "s1"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["outcome"] == "no_solution"
    assert body["gap"]["code"] == "QUOTA_SHORT"
    detail = client.get(f"/api/orders/{oid}").json()
    assert detail["status"] == "no_solution"
    assert detail["segments"][1]["scrapped"] is True
    assert detail["gap"]["code"] == "QUOTA_SHORT"
    assert post_report(client, oid, 2, 10).status_code == 409
    assert len(detail["reports"]) == 1


def test_scrap_confirm_legacy_order_multiple_short_reports(client: TestClient):
    """旧单多次短报：按每次短报分别核对对应报废，错报退回、正确确认从实绕点续绕。"""
    payload = base_payload(
        required_blocks=1,
        segments=[
            {"id": "w0", "kind": "waste", "name": "头道废边", "length_cm": 20},
            {"id": "s1", "kind": "sample", "name": "试布A", "length_cm": 40},
            {"id": "w1", "kind": "waste", "name": "间隔废边", "length_cm": 20},
            {"id": "s2", "kind": "sample", "name": "试布B", "length_cm": 40},
            {"id": "w2", "kind": "waste", "name": "尾废边", "length_cm": 120},
        ],
        cones=[
            {"id": "c1", "length_cm": 60},
            {"id": "c2", "length_cm": 40},
            {"id": "c3", "length_cm": 200},
        ],
    )
    order = create_order(client, payload)
    oid = order["id"]
    assert order["status"] == "in_progress"

    # 第 1 次短报：计划 60、实绕 20 → 用尽点 20（废边末端，强制接头合规）→ 自动出第 2 版
    r = post_report(client, oid, 1, 20)
    assert r.json()["replan"]["ok"] is True, r.text
    # 第 2 次短报：第 2 版步骤 1 计划 40、实绕 30 → 用尽点 50（试布 A 内）→ 待报废决策
    r = post_report(client, oid, 1, 30)
    assert r.json()["order"]["status"] == "awaiting_decision"

    detail = client.get(f"/api/orders/{oid}").json()
    assert len(detail["exhaustion_points"]) == 2
    assert [e["exhaustion_point_cm"] for e in detail["exhaustion_points"]] == [20, 50]
    assert [e["global_step_no"] for e in detail["exhaustion_points"]] == [1, 4]
    assert detail["exhaustion_points"][0]["joint_zone_kind"] == "waste"
    assert detail["exhaustion_points"][1]["segment_name"] == "试布A"
    assert detail["pending_decision"]["report_global_step_no"] == 4
    assert detail["pending_decision"]["at_cm"] == 50

    # 错报别处：退回，保留待确认与原台账（不得按错报位置跳过未绕经纱）
    r = client.post(f"/api/orders/{oid}/scrap", json={"at_cm": 100})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "SCRAP_POSITION_MISMATCH"
    assert r.json()["error"]["details"]["actual_exhaustion_cm"] == 50
    kept = client.get(f"/api/orders/{oid}").json()
    assert kept["status"] == "awaiting_decision"
    assert kept["plan_rev"] == detail["plan_rev"]
    assert sum(1 for s in kept["segments"] if s["scrapped"]) == 0

    # 省略位置/段号：按第 2 次短报的实际用尽点 50 确认报废 S1，并从 50 续绕
    r = client.post(f"/api/orders/{oid}/scrap", json={})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["verified_from_report"]["report_global_step_no"] == 4
    assert body["scrap"]["at_cm"] == 50
    assert body["scrap"]["segment_uid"] == order["segments"][1]["uid"]
    assert body["order"]["status"] == "in_progress"
    assert body["order"]["current_sheet"]["origin_cm"] == 50
    assert body["order"]["current_sheet"]["steps"][0]["start_cm"] == 50
    legal_sheet_check(body["order"])
    # 第 1 次短报的台账仍在，可查
    assert [e["exhaustion_point_cm"] for e in body["order"]["exhaustion_points"]] == [20, 50]


def test_scrap_confirm_old_decision_without_report_linkage(client: TestClient, db_path: str):
    """旧库待确认单没有 report_global_step_no：按决策的用尽点定位对应短报后照常办理。"""
    payload = base_payload(required_blocks=1, cones=[{"id": "c1", "length_cm": 160},
                                                    {"id": "c2", "length_cm": 220}])
    order = create_order(client, payload)
    oid = order["id"]
    post_report(client, oid, 1, 60)

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            decision = json.loads(
                conn.execute("SELECT decision_json FROM orders WHERE id=?", (oid,)).fetchone()[0]
            )
            decision.pop("report_global_step_no", None)
            decision.pop("expected_segment_uid", None)
            conn.execute(
                "UPDATE orders SET decision_json=? WHERE id=?",
                (json.dumps(decision, ensure_ascii=False), oid),
            )
    finally:
        conn.close()

    # 错的仍退回
    r = client.post(f"/api/orders/{oid}/scrap", json={"at_cm": 180})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "SCRAP_POSITION_MISMATCH"
    # 省略位置照常办理，仍按实际用尽点 60 报废 S1 并从 60 续绕
    r = client.post(f"/api/orders/{oid}/scrap", json={})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["scrap"]["at_cm"] == 60
    assert body["order"]["current_sheet"]["origin_cm"] == 60


def test_audit_legacy_bad_scrap_flags_completed_order_pending(client: TestClient, db_path: str):
    """历史库中的完工单若报废确认与短报用尽点不符：标待核，详情列证据，暂停新操作。"""
    order = create_order(client)
    oid = order["id"]
    post_report(client, oid, 1, 60)  # awaiting_decision，用尽点 60 在 S1

    # 模拟旧版本误收“别处位置 180 / 误报废 S2”的确认：直接改库，模拟历史脏数据
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            conn.execute("UPDATE segments SET scrapped=1, scrap_reason='forced-joint@180cm' "
                         "WHERE order_id=? AND client_id='s2'", (oid,))
            conn.execute(
                "UPDATE orders SET status='completed', cursor_cm=260, plan_rev=2, "
                "decision_json=NULL WHERE id=?", (oid,)
            )
            now = "2026-01-01T00:00:00Z"
            max_seq = conn.execute(
                "SELECT COALESCE(MAX(seq),0)+1 s FROM events WHERE order_id=?", (oid,)
            ).fetchone()["s"]
            conn.execute(
                "INSERT INTO plan_revisions (order_id, rev, reason, origin_cm, origin_seam_required, created_at) "
                "VALUES (?,2,'scrap',180,1,?)", (oid, now)
            )
            conn.execute(
                "INSERT INTO events (order_id, seq, type, payload_json, created_at) VALUES (?,?,?,?,?)",
                (oid, max_seq, "scrap",
                 '{"segment_uid":"%s","segment_name":"试布B","at_cm":180,"context":"forced_joint_decision"}'
                 % order["segments"][3]["uid"], now),
            )
    finally:
        conn.close()

    # 新 app 实例启动即核对既有库（含已显示完工的）
    app2 = create_app()
    c2 = TestClient(app2)
    detail = c2.get(f"/api/orders/{oid}").json()
    assert detail["status"] == "pending_verification"
    assert detail["pending_verification"]["previous_status"] == "completed"
    finding = detail["pending_verification"]["findings"][0]
    assert finding["exhaustion_point_cm"] == 60
    assert finding["confirmed_position_cm"] == 180
    assert finding["wrong_position_cm"] == 180
    assert finding["wrongly_scrapped_segment_id"] == "s2"
    assert finding["expected_scrap_segment_id"] == "s1"
    assert "SCRAP_BLOCK_MISMATCH" in finding["issues"] or "WRONGLY_SCRAPPED" in finding["issues"]
    assert "用尽点 60 cm" in finding["summary"] and "误报废试布「试布B」" in finding["summary"]
    assert detail["segments"][3]["scrapped"] is True  # 原台账不动
    assert any(e["type"] == "order_flagged_pending_verification" for e in detail["events"])

    # 待核单暂停新报数、断纱及恢复
    assert post_report(c2, oid, 1, 60).json()["duplicate"] is True  # 已有实绕可查
    assert post_report(c2, oid, 2, 10).status_code == 409
    assert post_report(c2, oid, 2, 10).json()["error"]["code"] == "ORDER_PENDING_VERIFICATION"
    r = c2.post(f"/api/orders/{oid}/breaks", json={"step_no": 1, "wound_cm": 10})
    assert r.status_code == 409 and r.json()["error"]["code"] == "ORDER_PENDING_VERIFICATION"
    r = c2.post(f"/api/orders/{oid}/scrap", json={})
    assert r.status_code == 409 and r.json()["error"]["code"] == "ORDER_PENDING_VERIFICATION"

    # 正常工单不受影响
    normal = create_order(c2)
    assert c2.get(f"/api/orders/{normal['id']}").json()["status"] == "in_progress"
    assert post_report(c2, normal["id"], 1, 140).status_code == 200


def test_audit_legacy_wrong_rewind_position_flags_pending(client: TestClient, db_path: str):
    """历史库中“确认位置与短报用尽点不符”（如从别处续绕）也会被核出。"""
    payload = base_payload(required_blocks=1, cones=[{"id": "c1", "length_cm": 160},
                                                    {"id": "c2", "length_cm": 220}])
    order = create_order(client, payload)
    oid = order["id"]
    post_report(client, oid, 1, 60)

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            # 模拟旧逻辑：确认位置填了别处的 180，却报废了用尽点所在的 S1，
            # 并从 180 续绕完工（跳过 60→180 一段没绕的经纱）
            conn.execute(
                "UPDATE plan_revisions SET origin_cm=180 WHERE order_id=? AND rev=2", (oid,)
            )
            conn.execute("UPDATE steps SET start_cm=180 WHERE order_id=? AND rev=2", (oid,))
            now = "2026-01-01T00:00:00Z"
            if conn.execute(
                "SELECT COUNT(*) c FROM plan_revisions WHERE order_id=? AND rev=2", (oid,)
            ).fetchone()["c"] == 0:
                # 旧逻辑确认成功后确实生成了下一版单（origin 50 来自实际用尽点 50；
                # 之后被旧代码按请求里的 180 续绕，这里同时改写表内起点模拟该历史）
                conn.execute(
                    "INSERT INTO plan_revisions (order_id, rev, reason, origin_cm, "
                    "origin_seam_required, created_at) VALUES (?,2,'scrap',180,1,?)",
                    (oid, now),
                )
                max_seq = conn.execute(
                    "SELECT COALESCE(MAX(seq),0)+1 s FROM events WHERE order_id=?", (oid,)
                ).fetchone()["s"]
                conn.execute(
                    "INSERT INTO events (order_id, seq, type, payload_json, created_at) "
                    "VALUES (?,?,?,?,?)",
                    (oid, max_seq, "replan",
                     '{"rev":2,"reason":"scrap","origin_cm":50,"steps":[],"joints_cm":[]}', now),
                )
            conn.execute("UPDATE segments SET scrapped=1, scrap_reason='forced-joint@180cm' "
                         "WHERE order_id=? AND client_id='s1'", (oid,))
            conn.execute("UPDATE orders SET status='completed', cursor_cm=260, "
                         "decision_json=NULL WHERE id=?", (oid,))
            now = "2026-01-01T00:00:00Z"
            max_seq = conn.execute(
                "SELECT COALESCE(MAX(seq),0)+1 s FROM events WHERE order_id=?", (oid,)
            ).fetchone()["s"]
            conn.execute(
                "INSERT INTO events (order_id, seq, type, payload_json, created_at) VALUES (?,?,?,?,?)",
                (oid, max_seq, "scrap",
                 '{"segment_uid":"%s","segment_name":"试布A","at_cm":180,"context":"forced_joint_decision"}'
                 % order["segments"][1]["uid"], now),
            )
    finally:
        conn.close()

    app2 = create_app()
    c2 = TestClient(app2)
    detail = c2.get(f"/api/orders/{oid}").json()
    assert detail["status"] == "pending_verification"
    finding = detail["pending_verification"]["findings"][0]
    assert finding["exhaustion_point_cm"] == 60
    assert finding["wrong_position_cm"] == 180
    # 旧逻辑确认成功并生成下一版单时，(plan_created/replan 事件的原始 origin) 仍是
    # 短报的 60；若表里起点被后续改到 180，则按漏绕的 180 作为错报位置标出。
    assert "POSITION_MISMATCH" in finding["issues"] or "POSSIBLE_POSITION_MISMATCH" in finding["issues"]


# ---------------------------------------------------------------------------
# 初始无解缺口
# ---------------------------------------------------------------------------


def test_initial_yarn_short_explains_gap(client: TestClient):
    payload = base_payload(cones=[{"id": "c1", "length_cm": 100}])
    order = create_order(client, payload)
    assert order["status"] == "no_solution"
    assert order["current_sheet"] is None
    assert order["gap"]["code"] == "YARN_SHORT"
    assert order["gap"]["details"]["gap_cm"] == 160

    # GET 同样可见，记录已落库
    got = client.get(f"/api/orders/{order['id']}").json()
    assert got["gap"]["code"] == "YARN_SHORT"
    assert any(e["type"] == "plan_failed" for e in got["events"])


def test_initial_geometry_gap_and_pre_scrapped_remedy(client: TestClient):
    layout = [
        {"id": "s0", "kind": "sample", "name": "长试布", "length_cm": 500},
        {"id": "w0", "kind": "waste", "length_cm": 20},
        {"id": "s1", "kind": "sample", "name": "短试布", "length_cm": 10},
        {"id": "w1", "kind": "waste", "length_cm": 10},
    ]
    payload = {"required_blocks": 1, "segments": layout,
               "cones": [{"id": "c1", "length_cm": 100}, {"id": "c2", "length_cm": 500}]}
    order = create_order(client, payload)
    assert order["status"] == "no_solution"
    assert order["gap"]["code"] == "NO_LEGAL_JOINT"
    assert order["gap"]["details"]["furthest_reachable_cm"] == 0
    assert order["gap"]["details"]["gap_cm"] == 540

    # 把挡路长试布在接单时标记为已报废 → 接头可落入，方案可行
    layout2 = [dict(s, scrapped=(s["id"] == "s0")) for s in layout]
    payload2 = {"required_blocks": 1, "segments": layout2,
                "cones": [{"id": "c1", "length_cm": 100}, {"id": "c2", "length_cm": 500}]}
    ok_order = create_order(client, payload2)
    assert ok_order["status"] == "in_progress", ok_order.get("gap")
    first_joint = ok_order["current_sheet"]["joints"][0]
    assert first_joint["segment_id"] == "s0"
    legal_sheet_check(ok_order)


# ---------------------------------------------------------------------------
# SQLite 持久化 / 重启可见
# ---------------------------------------------------------------------------


def test_sqlite_rows_persist_and_new_app_instance_reads(client: TestClient, db_path: str):
    order = create_order(client)
    oid = order["id"]

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        assert conn.execute("SELECT COUNT(*) c FROM orders WHERE id=?", (oid,)).fetchone()["c"] == 1
        assert conn.execute("SELECT COUNT(*) c FROM segments WHERE order_id=?", (oid,)).fetchone()["c"] == 5
        assert conn.execute("SELECT COUNT(*) c FROM cones WHERE order_id=?", (oid,)).fetchone()["c"] == 2
        assert conn.execute("SELECT COUNT(*) c FROM steps WHERE order_id=?", (oid,)).fetchone()["c"] == 2
    finally:
        conn.close()

    # 模拟服务重启：新建 app（同一 DB 文件），数据仍在
    app2 = create_app()
    c2 = TestClient(app2)
    r = c2.get(f"/api/orders/{oid}")
    assert r.status_code == 200
    assert r.json()["id"] == oid

    # 模块 DB 路径确实指向测试库
    assert dbmod.DB_PATH == db_path
