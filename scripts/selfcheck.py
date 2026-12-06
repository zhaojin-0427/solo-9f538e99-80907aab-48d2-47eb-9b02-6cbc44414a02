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

    print(f"\nSELFCHECK OK — {passed} 项关键断言全部通过。DB={os.environ['WEAVING_DB']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
