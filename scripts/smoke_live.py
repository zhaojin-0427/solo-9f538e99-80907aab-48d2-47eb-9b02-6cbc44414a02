#!/usr/bin/env python3
"""对已启动的服务做 HTTP 冒烟（默认 http://127.0.0.1:8000）。

用法：
  .venv/bin/python scripts/smoke_live.py --base-url http://127.0.0.1:8011
  docker compose up --build 后：
  .venv/bin/python scripts/smoke_live.py
"""

from __future__ import annotations

import argparse
import sys

import httpx


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8000")
    args = ap.parse_args()
    base = args.base_url.rstrip("/")

    with httpx.Client(base_url=base, timeout=10) as cli:
        h = cli.get("/healthz").raise_for_status().json()
        assert h["status"] == "ok", h
        print("[ok] /healthz", h)

        payload = {
            "title": "HTTP冒烟批次",
            "required_blocks": 2,
            "segments": [
                {"id": "w0", "kind": "waste", "length_cm": 20},
                {"id": "s1", "kind": "sample", "name": "试布A", "length_cm": 100},
                {"id": "w1", "kind": "waste", "length_cm": 20},
                {"id": "s2", "kind": "sample", "name": "试布B", "length_cm": 100},
                {"id": "w2", "kind": "waste", "length_cm": 20},
            ],
            "cones": [{"id": "c1", "length_cm": 160}, {"id": "c2", "length_cm": 160}],
        }
        o = cli.post("/api/orders", json=payload).raise_for_status().json()
        oid = o["id"]
        sheet = o["current_sheet"]
        print(f"[ok] 建单 {oid} 首版步骤: "
              + ", ".join(f"#{s['step_no']} {s['cone_id']} {s['planned_cm']}cm"
                          f"@{s['joint']['position_cm'] if s['joint'] else 'END'}"
                          for s in sheet["steps"]))
        assert sheet["steps"][0]["planned_cm"] == 140
        assert sheet["joints"][0]["position_cm"] == 140

        r1 = cli.post(f"/api/orders/{oid}/reports", json={"step_no": 1, "actual_cm": 140}).json()
        assert r1["duplicate"] is False
        r1b = cli.post(f"/api/orders/{oid}/reports", json={"step_no": 1, "actual_cm": 140}).json()
        assert r1b["duplicate"] is True and len(r1b["order"]["reports"]) == 1
        print("[ok] 报数 + 重报幂等")

        done = cli.post(f"/api/orders/{oid}/reports", json={"step_no": 2, "actual_cm": 120}).json()
        assert done["order"]["status"] == "completed"
        print("[ok] 正常完工")

        # 提前用尽重排
        o2 = cli.post("/api/orders", json=payload).raise_for_status().json()
        b = cli.post(f"/api/orders/{o2['id']}/reports", json={"step_no": 1, "actual_cm": 125}).json()
        assert b["replan"]["ok"] and b["replan"]["rev"] == 2
        print(f"[ok] 提前用尽重排 rev2: 新步骤 "
              f"{b['replan']['sheet']['steps'][0]['planned_cm']}cm 起点接头@125")
        fin = cli.post(f"/api/orders/{o2['id']}/reports",
                       json={"step_no": 1, "actual_cm": 135}).json()
        assert fin["order"]["status"] == "completed"
        print("[ok] 重排后完工")

        # 断纱拆回
        o3 = cli.post("/api/orders", json=payload).raise_for_status().json()
        br = cli.post(f"/api/orders/{o3['id']}/breaks",
                      json={"step_no": 1, "wound_cm": 60}).raise_for_status().json()
        rw = cli.post(f"/api/orders/{o3['id']}/breaks/{br['incident']['id']}/rewind",
                      json={}).raise_for_status().json()
        assert rw["outcome"] == "replanned" and rw["rewind"]["removed_cm"] == 40
        print(f"[ok] 断纱拆回: 回退到 {rw['rewind']['to_cm']}cm, 拆下 {rw['rewind']['removed_cm']}cm 不回用")

        # 报废确认：以短报实际用尽点为准，错报位置退回
        scrap_payload = dict(payload, required_blocks=1,
                             cones=[{"id": "c1", "length_cm": 160},
                                    {"id": "c2", "length_cm": 220}])
        o4 = cli.post("/api/orders", json=scrap_payload).raise_for_status().json()
        b = cli.post(f"/api/orders/{o4['id']}/reports",
                     json={"step_no": 1, "actual_cm": 60}).json()
        assert b["order"]["status"] == "awaiting_decision"
        bad = cli.post(f"/api/orders/{o4['id']}/scrap",
                       json={"at_cm": 180, "segment_id": "s2"})
        assert bad.status_code == 422
        assert bad.json()["error"]["code"] == "SCRAP_POSITION_MISMATCH"
        print(f"[ok] 确认位置 180 与用尽点 60 不符 -> 422 退回")
        kept = cli.get(f"/api/orders/{o4['id']}").json()
        assert kept["status"] == "awaiting_decision" and kept["cursor_cm"] == 60
        assert not any(s["scrapped"] for s in kept["segments"])
        good = cli.post(f"/api/orders/{o4['id']}/scrap", json={}).raise_for_status().json()
        assert good["outcome"] == "replanned"
        assert good["order"]["current_sheet"]["origin_cm"] == 60
        fin = cli.post(f"/api/orders/{o4['id']}/reports",
                       json={"step_no": 1, "actual_cm": 200}).json()
        assert fin["order"]["status"] == "completed"
        print("[ok] 省略位置照常办理：报废 S1 并从实绕点 60 续绕完工")

    print("SMOKE OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
