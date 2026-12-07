#!/usr/bin/env python3
"""关键功能自检脚本（不依赖 pytest）：

  .venv/bin/python scripts/selfcheck.py

用独立临时 SQLite 库 + FastAPI TestClient 跑通：
  1. 建单生成续绕单（每筒用量、接头位置、接头合规）
  2. 报实绕 + 重复报数只记一笔
  3. 纱筒提前用尽 → 按实绕重排、旧步骤停用
  4. 断在试布内 → 拆回上一道废边再绕（拆下不回用）
  5. 断在试布内 → 报废这块再接（块数不足时给缺口）
  6. 余纱不足 → 无解缺口 + 记录保留
  7. 报废确认以短报实际用尽点为准：错报位置退回且保留待确认/原台账，
     正确确认从实绕点续绕并完整覆盖、可完工
  8. 既有库历史工单核对：报废块/确认位置不符（含已完工）→ 待核、
     详情列出证据、暂停新报数/断纱/恢复，正常工单不受影响
任一断言失败以非零码退出。
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("WEAVING_DB", str(Path(tempfile.mkdtemp(prefix="weaving-selfcheck-")) / "selfcheck.db"))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import create_app  # noqa: E402
from app.planner import Segment, joint_zone_at  # noqa: E402


def payload(**over):
    p = {
        "title": "自检批次",
        "required_blocks": 2,
        "segments": [
            {"id": "w0", "kind": "waste", "name": "头道废边", "length_cm": 20},
            {"id": "s1", "kind": "sample", "name": "试布A", "length_cm": 100},
            {"id": "w1", "kind": "waste", "name": "间隔废边", "length_cm": 20},
            {"id": "s2", "kind": "sample", "name": "试布B", "length_cm": 100},
            {"id": "w2", "kind": "waste", "name": "尾废边", "length_cm": 20},
        ],
        "cones": [
            {"id": "c1", "length_cm": 160},
            {"id": "c2", "length_cm": 160},
        ],
    }
    p.update(over)
    return p


def check_sheet_legal(order: dict) -> None:
    segs = [
        Segment(uid=s["uid"], ord=i, kind=s["kind"], length_cm=s["length_cm"],
                start_cm=s["start_cm"], end_cm=s["end_cm"], scrapped=s["scrapped"])
        for i, s in enumerate(order["segments"])
    ]
    sheet = order["current_sheet"]
    assert sheet is not None
    cursor = sheet["origin_cm"]
    for st in sheet["steps"]:
        assert st["start_cm"] == cursor
        assert st["planned_cm"] == st["end_cm"] - st["start_cm"]
        if st["joint"]:
            assert joint_zone_at(st["joint"]["position_cm"], segs), "接头落入禁区"
        cursor = st["end_cm"]
    assert cursor == order["total_cm"]


def print_sheet(order: dict) -> None:
    s = order["current_sheet"]
    print(f"\n=== 续绕单 工单 {order['id']} 第 {s['rev']} 版（{s['reason']}）"
          f" 全长 {order['total_cm']}cm 最低交样 {order['required_blocks']} 块"
          f" 可交 {order['deliverable_blocks']} 块 ===")
    if s["origin_joint"]:
        oj = s["origin_joint"]
        print(f"  起点接头 @{oj['position_cm']}cm -> {oj['segment_name'] or oj['segment_kind']}")
    for st in s["steps"]:
        j = f"  接头@{st['joint']['position_cm']}cm（{st['joint']['segment_name'] or st['joint']['segment_kind']}）" if st["joint"] else "  到经纱末端"
        print(f"  步骤{st['step_no']} 筒序{st['cone_ord']}({st['cone_id']}) "
              f"[{st['start_cm']}->{st['end_cm']}] 用量 {st['planned_cm']}cm 状态={st['status']}{j}")
    print("  每筒计划用量:", {u["cone_id"]: u["planned_usage_cm"] for u in s["cone_usage"]})


def main() -> int:
    client = TestClient(create_app())
    passed = 0

    def ok(name: str, cond: bool, detail: str = "") -> None:
        nonlocal passed
        if not cond:
            print(f"[FAIL] {name} {detail}")
            raise SystemExit(1)
        passed += 1
        print(f"[PASS] {name}")

    # 1. 建单
    r = client.post("/api/orders", json=payload())
    assert r.status_code == 201, r.text
    order = r.json()
    oid = order["id"]
    print_sheet(order)
    check_sheet_legal(order)
    ok("首版续绕单生成且接头全部合规", order["status"] == "in_progress" and len(order["current_sheet"]["steps"]) == 2)

    # 2. 报数幂等
    r1 = client.post(f"/api/orders/{oid}/reports", json={"step_no": 1, "actual_cm": 140}).json()
    ok("步骤1实绕140入账", r1["duplicate"] is False)
    r2 = client.post(f"/api/orders/{oid}/reports", json={"step_no": 1, "actual_cm": 140}).json()
    ok("重报只记一笔(duplicate)", r2["duplicate"] is True and len(r2["order"]["reports"]) == 1)
    r3 = client.post(f"/api/orders/{oid}/reports", json={"step_no": 2, "actual_cm": 120}).json()
    ok("步骤2报足后工单完成", r3["order"]["status"] == "completed")

    # 3. 提前用尽重排（新单）
    r = client.post("/api/orders", json=payload())
    oid2 = r.json()["id"]
    body = client.post(f"/api/orders/{oid2}/reports", json={"step_no": 1, "actual_cm": 125}).json()
    ok("短报125触发重排", body["replan"] and body["replan"]["ok"] and body["replan"]["rev"] == 2)
    o2 = body["order"]
    print_sheet(o2)
    check_sheet_legal(o2)
    rev1 = next(v for v in o2["revisions"] if v["rev"] == 1)
    statuses = {s["step_no"]: s["status"] for s in rev1["sheet"]["steps"]}
    ok("旧版未做步骤停用", statuses == {1: "done", 2: "disabled"}, str(statuses))
    body = client.post(f"/api/orders/{oid2}/reports", json={"step_no": 1, "actual_cm": 135}).json()
    ok("重排后报足完工", body["order"]["status"] == "completed")

    # 4. 断纱拆回
    r = client.post("/api/orders", json=payload()).json()
    oid3 = r["id"]
    br = client.post(f"/api/orders/{oid3}/breaks", json={"step_no": 1, "wound_cm": 60}).json()
    inc = br["incident"]["id"]
    rw = client.post(f"/api/orders/{oid3}/breaks/{inc}/rewind", json={}).json()
    ok("拆回废边40cm", rw["outcome"] == "replanned" and rw["rewind"]["removed_cm"] == 40)
    print_sheet(rw["order"])
    check_sheet_legal(rw["order"])
    client.post(f"/api/orders/{oid3}/reports", json={"step_no": 1, "actual_cm": 100})
    done = client.post(f"/api/orders/{oid3}/reports", json={"step_no": 2, "actual_cm": 140}).json()
    gross = sum(w["length_cm"] for w in done["order"]["windings"])
    ok("拆回流程完工且拆下纱不回用(毛耗300)", done["order"]["status"] == "completed" and gross == 300, f"gross={gross}")

    # 5. 断纱报废再接（块数够）
    r = client.post("/api/orders", json=payload(required_blocks=1,
                    cones=[{"id": "c1", "length_cm": 150}, {"id": "c2", "length_cm": 150}])).json()
    oid4 = r["id"]
    inc4 = client.post(f"/api/orders/{oid4}/breaks", json={"step_no": 1, "wound_cm": 60}).json()["incident"]["id"]
    sc = client.post(f"/api/orders/{oid4}/breaks/{inc4}/scrap").json()
    ok("报废S1后重排成功", sc["outcome"] == "replanned" and sc["order"]["segments"][1]["scrapped"])
    print_sheet(sc["order"])
    check_sheet_legal(sc["order"])
    client.post(f"/api/orders/{oid4}/reports", json={"step_no": 1, "actual_cm": 80})
    done4 = client.post(f"/api/orders/{oid4}/reports", json={"step_no": 2, "actual_cm": 120}).json()
    ok("报废流程完工且交样块数达标", done4["order"]["status"] == "completed"
       and done4["order"]["deliverable_blocks"] >= 1)

    # 6. 无解缺口
    r = client.post("/api/orders", json=payload(cones=[{"id": "c1", "length_cm": 100}])).json()
    ok("余纱不足给出YARN_SHORT缺口(160cm)",
       r["status"] == "no_solution" and r["gap"]["code"] == "YARN_SHORT"
       and r["gap"]["details"]["gap_cm"] == 160)
    got = client.get(f"/api/orders/{r['id']}").json()
    ok("无解工单记录保留可查", any(e["type"] == "plan_failed" for e in got["events"]))

    # 7. 报废确认：以短报实际用尽点为准
    r = client.post("/api/orders", json=payload(
        required_blocks=1,
        cones=[{"id": "c1", "length_cm": 160}, {"id": "c2", "length_cm": 220}],
    )).json()
    oid5 = r["id"]
    short = client.post(f"/api/orders/{oid5}/reports", json={"step_no": 1, "actual_cm": 60}).json()
    ok("用尽点60触发待报废决策",
       short["order"]["status"] == "awaiting_decision"
       and short["order"]["pending_decision"]["at_cm"] == 60)
    bad = client.post(f"/api/orders/{oid5}/scrap", json={"at_cm": 180, "segment_id": "s2"})
    ok("确认位置填别处被退回(422)且不改账",
       bad.status_code == 422 and bad.json()["error"]["code"] == "SCRAP_POSITION_MISMATCH")
    kept = client.get(f"/api/orders/{oid5}").json()
    ok("退回后保留待确认状态与原台账",
       kept["status"] == "awaiting_decision" and kept["plan_rev"] == 1
       and kept["cursor_cm"] == 60
       and not any(s["scrapped"] for s in kept["segments"]))
    good = client.post(f"/api/orders/{oid5}/scrap", json={}).json()
    ok("省略位置照常办理并从实绕点60续绕",
       good["outcome"] == "replanned"
       and good["order"]["current_sheet"]["origin_cm"] == 60
       and good["order"]["current_sheet"]["steps"][0]["start_cm"] == 60)
    fin = client.post(f"/api/orders/{oid5}/reports", json={"step_no": 1, "actual_cm": 200}).json()
    cover_min = min(w["from_cm"] for w in fin["order"]["windings"] if w["kind"] == "report")
    cover_max = max(w["to_cm"] for w in fin["order"]["windings"] if w["kind"] == "report")
    ok("正确确认后完工且实绕覆盖0→260无跳段",
       fin["order"]["status"] == "completed" and cover_min == 0 and cover_max == 260,
       f"cover={cover_min}..{cover_max}")

    # 8. 既有库历史工单核对（含已完工）
    import sqlite3
    r = client.post("/api/orders", json=payload(
        required_blocks=1,
        cones=[{"id": "c1", "length_cm": 160}, {"id": "c2", "length_cm": 220}],
    )).json()
    oid6 = r["id"]
    client.post(f"/api/orders/{oid6}/reports", json={"step_no": 1, "actual_cm": 60})
    conn = sqlite3.connect(os.environ["WEAVING_DB"])
    conn.row_factory = sqlite3.Row
    try:
        segs = client.get(f"/api/orders/{oid6}").json()["segments"]
        uid_s2 = next(s["uid"] for s in segs if s["id"] == "s2")
        with conn:
            conn.execute(
                "UPDATE segments SET scrapped=1, scrap_reason='forced-joint@180cm' WHERE uid=?",
                (uid_s2,),
            )
            conn.execute("UPDATE orders SET status='completed', cursor_cm=260, plan_rev=2, "
                         "decision_json=NULL WHERE id=?", (oid6,))
            now = "2026-01-01T00:00:00Z"
            max_seq = conn.execute(
                "SELECT COALESCE(MAX(seq),0)+1 s FROM events WHERE order_id=?", (oid6,)
            ).fetchone()["s"]
            conn.execute(
                "INSERT INTO plan_revisions (order_id, rev, reason, origin_cm, "
                "origin_seam_required, created_at) VALUES (?,2,'scrap',180,1,?)", (oid6, now)
            )
            conn.execute(
                "INSERT INTO events (order_id, seq, type, payload_json, created_at) VALUES (?,?,?,?,?)",
                (oid6, max_seq, "scrap",
                 '{"segment_uid":"%s","segment_name":"试布B","at_cm":180,'
                 '"context":"forced_joint_decision"}' % uid_s2, now),
            )
    finally:
        conn.close()
    c2 = TestClient(create_app())  # 重新建 app = 模拟重启，触发历史核对
    detail = c2.get(f"/api/orders/{oid6}").json()
    finding = (detail.get("pending_verification") or {}).get("findings", [{}])[0]
    ok("历史完工单报废确认不符被标待核",
       detail["status"] == "pending_verification"
       and finding.get("exhaustion_point_cm") == 60
       and finding.get("wrong_position_cm") == 180
       and finding.get("wrongly_scrapped_segment_id") == "s2",
       str(finding))
    paused = c2.post(f"/api/orders/{oid6}/breaks", json={"step_no": 1, "wound_cm": 10})
    ok("待核单暂停断纱/报数",
       paused.status_code == 409
       and paused.json()["error"]["code"] == "ORDER_PENDING_VERIFICATION"
       and c2.post(f"/api/orders/{oid6}/reports",
                   json={"step_no": 2, "actual_cm": 10}).status_code == 409)
    normal = c2.post("/api/orders", json=payload()).json()
    ok("正常工单不受待核影响",
       c2.post(f"/api/orders/{normal['id']}/reports",
               json={"step_no": 1, "actual_cm": 140}).status_code == 200)

    print(f"\nSELFCHECK OK — {passed} 项关键断言全部通过。DB={os.environ['WEAVING_DB']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
