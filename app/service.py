"""工单与进度的业务服务层：SQLite 事务 + 续绕状态机。

状态机
------
订单 status：
* in_progress      当前续绕单可报数；
* break_open       有断纱事故待处理（拆回 / 报废二选一）；
* awaiting_decision 提前用尽迫使接头落在合格试布内，等待报废该块后重排；
* completed        全部步骤按计划绕完，经纱接足全长；
* no_solution      无解（配额/纱量/接头几何），缺口已写入 gap_json，记录全部保留。

所有实绕长度落在 reports + windings + events 中，只增不改不删；
同一步骤重报由 reports 唯一约束去重，接口层返回 duplicate=True。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from . import db
from .planner import (
    ConeQueueItem,
    Gap,
    Joint,
    PlanResult,
    Segment,
    SAMPLE,
    WASTE,
    joint_zone_at,
    locate_segment,
    plan_continuation,
)
from .schemas import BreakIn, OrderCreate, ReportIn, ScrapIn

# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details: Optional[dict] = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _json_dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def add_event(conn: sqlite3.Connection, order_id: str, etype: str, payload: dict) -> int:  # noqa: F821
    row = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM events WHERE order_id=?",
        (order_id,),
    ).fetchone()
    seq = int(row["next_seq"])
    conn.execute(
        "INSERT INTO events (order_id, seq, type, payload_json, created_at) VALUES (?,?,?,?,?)",
        (order_id, seq, etype, _json_dumps(payload), now_iso()),
    )
    return seq


def gap_dict(gap: Optional[Gap], context: Optional[dict] = None) -> Optional[dict]:
    if gap is None:
        return None
    data = {"code": gap.code, "message": gap.message, "details": gap.details}
    if context:
        data["context"] = context
    return data


# ---------------------------------------------------------------------------
# 读取 / 序列化
# ---------------------------------------------------------------------------


def _segment_dom(conn, order_id: str) -> list[Segment]:
    rows = conn.execute(
        "SELECT * FROM segments WHERE order_id=? ORDER BY ord", (order_id,)
    ).fetchall()
    return [
        Segment(
            uid=r["uid"],
            ord=r["ord"],
            kind=r["kind"],
            length_cm=r["length_cm"],
            start_cm=r["start_cm"],
            end_cm=r["end_cm"],
            name=r["name"],
            scrapped=bool(r["scrapped"]),
        )
        for r in rows
    ]


def _segment_map(conn, order_id: str) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for r in conn.execute("SELECT * FROM segments WHERE order_id=?", (order_id,)).fetchall():
        out[r["uid"]] = dict(r)
    return out


def _cone_map(conn, order_id: str) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for r in conn.execute("SELECT * FROM cones WHERE order_id=?", (order_id,)).fetchall():
        out[r["uid"]] = dict(r)
    return out


def _build_queue(conn, order_id: str, from_cone_ord: int = 0) -> list[ConeQueueItem]:
    rows = conn.execute(
        "SELECT * FROM cones WHERE order_id=? AND ord>=? ORDER BY ord",
        (order_id, from_cone_ord),
    ).fetchall()
    return [
        ConeQueueItem(
            cone_uid=r["uid"],
            cone_ord=r["ord"],
            declared_cm=r["declared_cm"],
            remaining_cm=max(0, r["declared_cm"] - r["consumed_cm"]),
        )
        for r in rows
    ]


def _joint_dict(joint: Optional[Joint], seg_map: dict[str, dict]) -> Optional[dict]:
    if joint is None:
        return None
    seg = seg_map.get(joint.segment_uid)
    return {
        "position_cm": joint.position_cm,
        "segment_uid": joint.segment_uid,
        "segment_id": seg["client_id"] if seg else None,
        "segment_kind": joint.segment_kind,
        "segment_name": joint.segment_name,
    }


def _step_dict(row: dict, seg_map: dict[str, dict], cone_map: dict[str, dict]) -> dict:
    cone = cone_map.get(row["cone_uid"], {})
    joint = None
    if row["joint_position_cm"] is not None:
        seg = seg_map.get(row["joint_segment_uid"], {})
        joint = {
            "position_cm": row["joint_position_cm"],
            "segment_uid": row["joint_segment_uid"],
            "segment_id": seg.get("client_id"),
            "segment_kind": seg.get("kind"),
            "segment_name": seg.get("name"),
        }
    return {
        "step_no": row["seq_in_rev"],
        "global_step_no": row["global_step_no"],
        "rev": row["rev"],
        "cone_ord": row["cone_ord"],
        "cone_uid": row["cone_uid"],
        "cone_id": cone.get("client_id"),
        "cone_label": cone.get("label"),
        "start_cm": row["start_cm"],
        "end_cm": row["end_cm"],
        "planned_cm": row["planned_cm"],
        "status": row["status"],
        "joint": joint,
    }


def build_sheet(conn, order_row: sqlite3.Row, rev: Optional[int] = None) -> Optional[dict]:
    """构造某一版续绕单（默认当前版本）。"""
    rev = rev if rev is not None else order_row["plan_rev"]
    if not rev:
        return None
    seg_map = _segment_map(conn, order_row["id"])
    cone_map = _cone_map(conn, order_row["id"])
    rev_row = conn.execute(
        "SELECT * FROM plan_revisions WHERE order_id=? AND rev=?",
        (order_row["id"], rev),
    ).fetchone()
    if rev_row is None:
        return None
    step_rows = conn.execute(
        "SELECT * FROM steps WHERE order_id=? AND rev=? ORDER BY seq_in_rev",
        (order_row["id"], rev),
    ).fetchall()
    steps = [_step_dict(dict(r), seg_map, cone_map) for r in step_rows]

    usage: dict[int, dict] = {}
    joints: list[dict] = []
    for st in steps:
        u = usage.setdefault(
            st["cone_ord"],
            {
                "cone_ord": st["cone_ord"],
                "cone_uid": st["cone_uid"],
                "cone_id": st["cone_id"],
                "cone_label": st["cone_label"],
                "planned_usage_cm": 0,
            },
        )
        u["planned_usage_cm"] += st["planned_cm"]
        if st["joint"]:
            joints.append(st["joint"])

    origin_joint = None
    if rev_row["origin_seam_required"]:
        zone = joint_zone_at(rev_row["origin_cm"], _segment_dom(conn, order_row["id"]))
        if zone is not None:
            origin_joint = {
                "position_cm": rev_row["origin_cm"],
                "segment_uid": zone.uid,
                "segment_id": seg_map[zone.uid]["client_id"],
                "segment_kind": zone.kind,
                "segment_name": zone.name,
            }

    return {
        "rev": rev,
        "reason": rev_row["reason"],
        "generated_at": rev_row["created_at"],
        "origin_cm": rev_row["origin_cm"],
        "origin_joint": origin_joint,
        "steps": steps,
        "joints": joints,
        "cone_usage": [usage[k] for k in sorted(usage)],
        "total_planned_cm": sum(s["planned_cm"] for s in steps),
    }


def _cone_dict(r: sqlite3.Row) -> dict:
    declared = r["declared_cm"]
    consumed = r["consumed_cm"]
    return {
        "uid": r["uid"],
        "id": r["client_id"],
        "ord": r["ord"],
        "label": r["label"],
        "declared_cm": declared,
        "consumed_cm": consumed,
        "remaining_cm": max(0, declared - consumed),
        "exhausted": bool(r["exhausted"]),
        "exhausted_at": r["exhausted_at"],
    }


def order_detail(conn, order_id: str) -> dict:
    row = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    if row is None:
        raise ApiError(404, "ORDER_NOT_FOUND", f"工单 {order_id} 不存在")
    return _order_detail_from_row(conn, row)


def get_order_safe(order_id: str) -> dict:
    """供路由使用：自行管理连接。"""
    conn = db.connect()
    try:
        return order_detail(conn, order_id)
    finally:
        conn.close()


def _order_detail_from_row(conn, row: sqlite3.Row) -> dict:
    oid = row["id"]
    seg_rows = conn.execute("SELECT * FROM segments WHERE order_id=? ORDER BY ord", (oid,)).fetchall()
    cone_rows = conn.execute("SELECT * FROM cones WHERE order_id=? ORDER BY ord", (oid,)).fetchall()
    rev_rows = conn.execute(
        "SELECT * FROM plan_revisions WHERE order_id=? ORDER BY rev", (oid,)
    ).fetchall()
    incident_rows = conn.execute(
        "SELECT * FROM incidents WHERE order_id=? ORDER BY created_at", (oid,)
    ).fetchall()
    event_rows = conn.execute(
        "SELECT * FROM events WHERE order_id=? ORDER BY seq", (oid,)
    ).fetchall()
    winding_rows = conn.execute(
        "SELECT * FROM windings WHERE order_id=? ORDER BY id", (oid,)
    ).fetchall()
    report_rows = conn.execute(
        "SELECT * FROM reports WHERE order_id=? ORDER BY id", (oid,)
    ).fetchall()

    segments = []
    for r in seg_rows:
        d = dict(r)
        d["scrapped"] = bool(r["scrapped"])
        d["id"] = r["client_id"]  # 与请求体中的段业务编号对齐
        segments.append(d)
    cones = [_cone_dict(r) for r in cone_rows]

    revisions = []
    for rv in rev_rows:
        sheet = build_sheet(conn, row, rev=rv["rev"])
        revisions.append(
            {
                "rev": rv["rev"],
                "reason": rv["reason"],
                "origin_cm": rv["origin_cm"],
                "origin_seam_required": bool(rv["origin_seam_required"]),
                "created_at": rv["created_at"],
                "sheet": sheet,
            }
        )

    incidents = []
    for r in incident_rows:
        d = dict(r)
        d["status"] = r["status"]
        d["resolution"] = json.loads(r["resolution_json"]) if r["resolution_json"] else None
        incidents.append(d)

    events = [
        {"seq": r["seq"], "type": r["type"], "payload": json.loads(r["payload_json"]), "created_at": r["created_at"]}
        for r in event_rows
    ]
    windings = [dict(r) for r in winding_rows]
    for w in windings:
        w["removed"] = bool(w["removed"])
    reports = [dict(r) for r in report_rows]

    gap = json.loads(row["gap_json"]) if row["gap_json"] else None
    decision = json.loads(row["decision_json"]) if row["decision_json"] else None
    deliverable = sum(1 for s in segments if s["kind"] == SAMPLE and not s["scrapped"])
    scrapped = sum(1 for s in segments if s["kind"] == SAMPLE and s["scrapped"])

    return {
        "id": oid,
        "title": row["title"],
        "status": row["status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "required_blocks": row["required_blocks"],
        "total_cm": row["total_cm"],
        "cursor_cm": row["cursor_cm"],
        "plan_rev": row["plan_rev"],
        "deliverable_blocks": deliverable,
        "scrapped_blocks": scrapped,
        "gap": gap,
        "pending_decision": decision,
        "config": json.loads(row["config_json"]),
        "segments": segments,
        "cones": cones,
        "current_sheet": build_sheet(conn, row),
        "revisions": revisions,
        "reports": reports,
        "windings": windings,
        "incidents": incidents,
        "events": events,
    }


def list_orders() -> list[dict]:
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT id, title, status, required_blocks, total_cm, cursor_cm, plan_rev, "
            "created_at, updated_at, gap_json FROM orders ORDER BY created_at DESC"
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["gap"] = json.loads(r["gap_json"]) if r["gap_json"] else None
            d.pop("gap_json", None)
            d["deliverable_blocks"] = conn.execute(
                "SELECT COUNT(*) c FROM segments WHERE order_id=? AND kind='sample' AND scrapped=0",
                (r["id"],),
            ).fetchone()["c"]
            out.append(d)
        return out
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 建单 + 首版排程
# ---------------------------------------------------------------------------


def _insert_revision_and_steps(
    conn,
    oid: str,
    rev: int,
    result: PlanResult,
    *,
    reason: str,
    origin_cm: int,
    seam_required: bool,
    now: str,
    activate_first: bool = True,
) -> dict:
    """把成功的 PlanResult 落库为一个新版本续绕单及其步骤，返回 sheet 字典。"""
    conn.execute(
        "INSERT INTO plan_revisions (order_id, rev, reason, origin_cm, origin_seam_required, created_at) "
        "VALUES (?,?,?,?,?,?)",
        (oid, rev, reason, origin_cm, 1 if seam_required else 0, now),
    )
    max_global = conn.execute(
        "SELECT COALESCE(MAX(global_step_no), 0) m FROM steps WHERE order_id=?", (oid,)
    ).fetchone()["m"]

    seg_map = _segment_map(conn, oid)
    for i, st in enumerate(result.steps, start=1):
        global_no = max_global + i
        status = "active" if (activate_first and i == 1) else "pending"
        joint_pos = st.joint.position_cm if st.joint else None
        joint_seg = st.joint.segment_uid if st.joint else None
        conn.execute(
            "INSERT INTO steps (order_id, global_step_no, rev, seq_in_rev, cone_uid, cone_ord, "
            "start_cm, end_cm, planned_cm, joint_position_cm, joint_segment_uid, status, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                oid,
                global_no,
                rev,
                i,
                st.cone_uid,
                st.cone_ord,
                st.start_cm,
                st.end_cm,
                st.planned_cm,
                joint_pos,
                joint_seg,
                status,
                now,
            ),
        )

    add_event(
        conn,
        oid,
        "plan_created" if rev == 1 else "replan",
        {
            "rev": rev,
            "reason": reason,
            "origin_cm": origin_cm,
            "steps": [
                {
                    "step_no": i,
                    "cone_ord": st.cone_ord,
                    "start_cm": st.start_cm,
                    "end_cm": st.end_cm,
                    "planned_cm": st.planned_cm,
                    "joint_cm": st.joint.position_cm if st.joint else None,
                }
                for i, st in enumerate(result.steps, start=1)
            ],
            "joints_cm": [j.position_cm for j in result.joints],
        },
    )

    order_row = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
    return build_sheet(conn, order_row, rev=rev)  # type: ignore[return-value]


def create_order(payload: OrderCreate) -> dict:
    # 业务编号唯一性校验
    seg_ids = [s.id for s in payload.segments if s.id]
    cone_ids = [c.id for c in payload.cones if c.id]
    if len(set(seg_ids)) != len(seg_ids):
        raise ApiError(422, "DUPLICATE_CLIENT_ID", "段的 id 在排列中重复")
    if len(set(cone_ids)) != len(cone_ids):
        raise ApiError(422, "DUPLICATE_CLIENT_ID", "筒的 id 在筒序中重复")

    now = now_iso()
    oid = new_id("ord")

    # 计算坐标并构造领域段
    dom_segments: list[Segment] = []
    seg_rows_input = []
    cursor = 0
    for ord_i, s in enumerate(payload.segments):
        uid = new_id("seg")
        start = cursor
        end = cursor + s.length_cm
        cursor = end
        scrapped = bool(s.scrapped and s.kind == SAMPLE)  # 废边的 scrapped 无意义
        dom_segments.append(
            Segment(
                uid=uid,
                ord=ord_i,
                kind=s.kind,
                length_cm=s.length_cm,
                start_cm=start,
                end_cm=end,
                name=s.name,
                scrapped=scrapped,
            )
        )
        seg_rows_input.append((uid, ord_i, s.id, s.kind, s.name, s.length_cm, start, end, scrapped))

    cone_rows_input = []
    dom_queue: list[ConeQueueItem] = []
    for ord_i, c in enumerate(payload.cones):
        uid = new_id("cone")
        cone_rows_input.append((uid, ord_i, c.id, c.label, c.length_cm))
        dom_queue.append(
            ConeQueueItem(cone_uid=uid, cone_ord=ord_i, declared_cm=c.length_cm, remaining_cm=c.length_cm)
        )

    result = plan_continuation(
        segments=dom_segments,
        required_blocks=payload.required_blocks,
        queue=dom_queue,
        origin_cm=0,
        origin_seam_required=False,
    )

    conn = db.connect()
    try:
        with conn:
            conn.execute(
                "INSERT INTO orders (id, title, status, required_blocks, total_cm, cursor_cm, "
                "plan_rev, gap_json, decision_json, config_json, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    oid,
                    payload.title,
                    "in_progress" if result.ok else "no_solution",
                    payload.required_blocks,
                    cursor,
                    0,
                    1 if result.ok else 0,
                    _json_dumps(gap_dict(result.gap)) if result.gap else None,
                    None,
                    payload.model_dump_json(),
                    now,
                    now,
                ),
            )
            for row in seg_rows_input:
                conn.execute(
                    "INSERT INTO segments (uid, order_id, ord, client_id, kind, name, length_cm, "
                    "start_cm, end_cm, scrapped) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (row[0], oid, row[1], row[2], row[3], row[4], row[5], row[6], row[7], 1 if row[8] else 0),
                )
            for uid, ord_i, cid, label, length in cone_rows_input:
                conn.execute(
                    "INSERT INTO cones (uid, order_id, ord, client_id, label, declared_cm, consumed_cm, "
                    "exhausted) VALUES (?,?,?,?,?,?,0,0)",
                    (uid, oid, ord_i, cid, label, length),
                )

            add_event(
                conn,
                oid,
                "order_created",
                {
                    "title": payload.title,
                    "required_blocks": payload.required_blocks,
                    "segment_count": len(payload.segments),
                    "cone_count": len(payload.cones),
                    "total_cm": cursor,
                },
            )

            if result.ok:
                _insert_revision_and_steps(
                    conn, oid, 1, result, reason="initial", origin_cm=0,
                    seam_required=False, now=now,
                )
            else:
                add_event(conn, oid, "plan_failed", {"gap": gap_dict(result.gap)})

            row = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
            detail = _order_detail_from_row(conn, row)
        return detail
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 报实绕长度（幂等）
# ---------------------------------------------------------------------------


def _current_step(conn, oid: str, rev: int, step_no: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM steps WHERE order_id=? AND rev=? AND seq_in_rev=?",
        (oid, rev, step_no),
    ).fetchone()
    if row is None:
        raise ApiError(404, "STEP_NOT_FOUND", f"当前续绕单上没有步骤号 {step_no}")
    return row


def _resolve_report_step(conn, oid: str, current_rev: int, step_no: int) -> sqlite3.Row:
    """报数步骤解析：优先当前续绕单的行号；否则按工单全局步骤号兜底。"""
    row = conn.execute(
        "SELECT * FROM steps WHERE order_id=? AND rev=? AND seq_in_rev=?",
        (oid, current_rev, step_no),
    ).fetchone()
    if row is not None:
        return row
    row = conn.execute(
        "SELECT * FROM steps WHERE order_id=? AND global_step_no=?",
        (oid, step_no),
    ).fetchone()
    if row is not None:
        return row
    raise ApiError(
        404,
        "STEP_NOT_FOUND",
        f"找不到步骤号 {step_no}：请使用最新续绕单 current_sheet.steps[].step_no",
    )


def submit_report(order_id: str, body: ReportIn) -> dict:
    conn = db.connect()
    try:
        with conn:
            order = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
            if order is None:
                raise ApiError(404, "ORDER_NOT_FOUND", f"工单 {order_id} 不存在")
            oid = order["id"]
            rev = order["plan_rev"]

            # 先解析目标步骤（当前单行号优先，全局步骤号兜底），再按全局步骤号幂等。
            step = _resolve_report_step(conn, oid, rev, body.step_no)
            existing = conn.execute(
                "SELECT * FROM reports WHERE order_id=? AND global_step_no=?",
                (oid, step["global_step_no"]),
            ).fetchone()
            if existing is not None:
                detail = _order_detail_from_row(conn, order)
                return {
                    "duplicate": True,
                    "report": dict(existing),
                    "order": detail,
                    "replan": None,
                }

            if order["status"] == "no_solution":
                raise ApiError(409, "ORDER_NO_SOLUTION", "工单已判定无解并收尾，实绕记录已保留，不能再报数")
            if order["status"] == "completed":
                raise ApiError(409, "ORDER_COMPLETED", "工单已完成，无需再报数")
            if order["status"] == "break_open":
                raise ApiError(409, "BREAK_PENDING", "存在未处理的断纱，请先选择“拆回上一道废边”或“报废该块”")
            if order["status"] == "awaiting_decision":
                raise ApiError(409, "DECISION_PENDING", "纱筒用尽点接头不合规，请先报废挡路试布块再续排")

            if step["status"] == "disabled":
                raise ApiError(409, "STEP_DISABLED", "该步骤属于已停用的旧续绕单，请按最新续绕单步骤号报数")
            if step["status"] == "broken":
                raise ApiError(409, "STEP_BROKEN", "该步骤发生断纱且尚未处理")
            # 顺序报数：同一版单内前面的步骤必须都已完成。
            prior = conn.execute(
                "SELECT COUNT(*) c FROM steps WHERE order_id=? AND rev=? AND seq_in_rev<? AND status!='done'",
                (oid, step["rev"], step["seq_in_rev"]),
            ).fetchone()["c"]
            if prior:
                raise ApiError(409, "STEP_NOT_CURRENT", "请按步骤顺序报数，前面尚有未完成步骤")

            if body.actual_cm > step["planned_cm"]:
                raise ApiError(
                    422,
                    "ACTUAL_EXCEEDS_PLAN",
                    f"实绕 {body.actual_cm} cm 超过该步骤计划用量 {step['planned_cm']} cm",
                    {"step_no": body.step_no, "planned_cm": step["planned_cm"], "actual_cm": body.actual_cm},
                )

            now = now_iso()
            cur = conn.execute(
                "INSERT INTO reports (order_id, rev, seq_in_rev, global_step_no, actual_cm, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (oid, step["rev"], step["seq_in_rev"], step["global_step_no"], body.actual_cm, now),
            )
            report_id = cur.lastrowid
            new_cursor = step["start_cm"] + body.actual_cm
            conn.execute(
                "INSERT INTO windings (order_id, global_step_no, cone_uid, from_cm, to_cm, length_cm, "
                "kind, ref_kind, ref_id, removed, created_at) VALUES (?,?,?,?,?,?,?,?,?,0,?)",
                (
                    oid,
                    step["global_step_no"],
                    step["cone_uid"],
                    step["start_cm"],
                    new_cursor,
                    body.actual_cm,
                    "report",
                    "report",
                    str(report_id),
                    now,
                ),
            )
            conn.execute(
                "UPDATE cones SET consumed_cm = consumed_cm + ? WHERE uid=?",
                (body.actual_cm, step["cone_uid"]),
            )
            conn.execute(
                "UPDATE steps SET status='done' WHERE order_id=? AND global_step_no=?",
                (oid, step["global_step_no"]),
            )
            conn.execute(
                "UPDATE orders SET cursor_cm=?, updated_at=? WHERE id=?",
                (new_cursor, now, oid),
            )
            add_event(
                conn,
                oid,
                "report",
                {
                    "rev": step["rev"],
                    "step_no": step["seq_in_rev"],
                    "global_step_no": step["global_step_no"],
                    "cone_ord": step["cone_ord"],
                    "planned_cm": step["planned_cm"],
                    "actual_cm": body.actual_cm,
                    "cursor_cm": new_cursor,
                },
            )

            replan_info: Optional[dict] = None
            short = body.actual_cm < step["planned_cm"]

            if not short:
                nxt = conn.execute(
                    "SELECT * FROM steps WHERE order_id=? AND rev=? AND seq_in_rev>? ORDER BY seq_in_rev LIMIT 1",
                    (oid, step["rev"], step["seq_in_rev"]),
                ).fetchone()
                if nxt is not None:
                    conn.execute(
                        "UPDATE steps SET status='active' WHERE order_id=? AND global_step_no=?",
                        (oid, nxt["global_step_no"]),
                    )
                    conn.execute(
                        "UPDATE orders SET status='in_progress', updated_at=? WHERE id=?", (now, oid)
                    )
                else:
                    conn.execute(
                        "UPDATE orders SET status='completed', updated_at=? WHERE id=?", (now, oid)
                    )
                    add_event(conn, oid, "completed", {"cursor_cm": new_cursor, "total_cm": order["total_cm"]})
            else:
                # 纱筒提前用尽：标记该筒耗尽，停用本版其余未做步骤，按实绕位置重排。
                conn.execute(
                    "UPDATE cones SET exhausted=1, exhausted_at=? WHERE uid=?",
                    (now, step["cone_uid"]),
                )
                conn.execute(
                    "UPDATE steps SET status='disabled' WHERE order_id=? AND rev=? AND status IN ('pending','active')",
                    (oid, step["rev"]),
                )
                add_event(
                    conn,
                    oid,
                    "cone_exhausted_early",
                    {
                        "cone_ord": step["cone_ord"],
                        "step_no": step["seq_in_rev"],
                        "global_step_no": step["global_step_no"],
                        "planned_cm": step["planned_cm"],
                        "actual_cm": body.actual_cm,
                        "at_cm": new_cursor,
                    },
                )

                segments = _segment_dom(conn, oid)
                queue = _build_queue(conn, oid, from_cone_ord=step["cone_ord"] + 1)
                result = plan_continuation(
                    segments=segments,
                    required_blocks=order["required_blocks"],
                    queue=queue,
                    origin_cm=new_cursor,
                    origin_seam_required=True,
                )
                if result.ok:
                    new_rev = rev + 1
                    sheet = _insert_revision_and_steps(
                        conn, oid, new_rev, result,
                        reason="report_exhausted", origin_cm=new_cursor,
                        seam_required=True, now=now,
                    )
                    conn.execute(
                        "UPDATE orders SET plan_rev=?, status='in_progress', gap_json=NULL, "
                        "decision_json=NULL, updated_at=? WHERE id=?",
                        (new_rev, now, oid),
                    )
                    replan_info = {"ok": True, "trigger": "report_exhausted", "rev": new_rev, "sheet": sheet}
                else:
                    g = gap_dict(result.gap, context={"trigger": "report_exhausted", "at_cm": new_cursor})
                    if result.gap and result.gap.code == "FORCED_JOINT_ILLEGAL":
                        decision = {
                            "kind": "forced_joint",
                            "at_cm": new_cursor,
                            "exhausted_cone_ord": step["cone_ord"],
                            "gap": g,
                            "message": "用尽点位于未报废试布内，请报废该块后续排",
                        }
                        conn.execute(
                            "UPDATE orders SET status='awaiting_decision', gap_json=?, decision_json=?, "
                            "updated_at=? WHERE id=?",
                            (_json_dumps(g), _json_dumps(decision), now, oid),
                        )
                    else:
                        conn.execute(
                            "UPDATE orders SET status='no_solution', gap_json=?, decision_json=NULL, "
                            "updated_at=? WHERE id=?",
                            (_json_dumps(g), now, oid),
                        )
                    add_event(conn, oid, "plan_failed", {"gap": g})
                    replan_info = {"ok": False, "gap": g}

            fresh = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
            detail = _order_detail_from_row(conn, fresh)
            return {"duplicate": False, "report": {
                "order_id": oid,
                "rev": step["rev"],
                "seq_in_rev": step["seq_in_rev"],
                "global_step_no": step["global_step_no"],
                "actual_cm": body.actual_cm,
                "created_at": now,
            }, "order": detail, "replan": replan_info}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 断纱事故
# ---------------------------------------------------------------------------


def open_break(order_id: str, body: BreakIn) -> dict:
    conn = db.connect()
    try:
        with conn:
            order = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
            if order is None:
                raise ApiError(404, "ORDER_NOT_FOUND", f"工单 {order_id} 不存在")
            oid = order["id"]
            if order["status"] != "in_progress":
                raise ApiError(
                    409,
                    "ORDER_NOT_ACTIVE",
                    f"工单当前状态为 {order['status']}，不能登记断纱",
                )
            rev = order["plan_rev"]
            step = _current_step(conn, oid, rev, body.step_no)
            if step["status"] != "active":
                raise ApiError(409, "STEP_NOT_ACTIVE", f"步骤 {body.step_no} 不是当前正在绕的步骤")

            if body.wound_cm is not None:
                wound = body.wound_cm
                if wound > step["planned_cm"]:
                    raise ApiError(
                        422, "WOUND_EXCEEDS_PLAN",
                        f"断前实绕 {wound} cm 超过步骤计划 {step['planned_cm']} cm",
                    )
                at_cm = step["start_cm"] + wound
            else:
                at_cm = body.at_cm  # type: ignore[assignment]
                if not (step["start_cm"] <= at_cm <= step["end_cm"]):
                    raise ApiError(
                        422, "BREAK_OUTSIDE_STEP",
                        f"断口坐标 {at_cm} 不在步骤区间 [{step['start_cm']},{step['end_cm']}] 内",
                    )
                wound = at_cm - step["start_cm"]

            segments = _segment_dom(conn, oid)
            seg = locate_segment(at_cm, segments)
            if seg is None or seg.kind != SAMPLE:
                raise ApiError(
                    422,
                    "BREAK_NOT_IN_SAMPLE",
                    f"断口位置 {at_cm} cm 不在试布段内（位于废边或段外）；废边内断纱可直接继续，无需拆回/报废流程",
                    {"at_cm": at_cm, "segment_uid": seg.uid if seg else None},
                )

            now = now_iso()
            incident_id = new_id("brk")
            conn.execute(
                "INSERT INTO incidents (id, order_id, rev, seq_in_rev, global_step_no, cone_uid, "
                "wound_cm, at_cm, segment_uid, status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    incident_id, oid, rev, body.step_no, step["global_step_no"], step["cone_uid"],
                    wound, at_cm, seg.uid, "open", now,
                ),
            )
            conn.execute(
                "INSERT INTO windings (order_id, global_step_no, cone_uid, from_cm, to_cm, length_cm, "
                "kind, ref_kind, ref_id, removed, created_at) VALUES (?,?,?,?,?,?, 'break','incident',?,0,?)",
                (
                    oid, step["global_step_no"], step["cone_uid"], step["start_cm"], at_cm,
                    wound, incident_id, now,
                ),
            )
            conn.execute(
                "UPDATE cones SET consumed_cm = consumed_cm + ? WHERE uid=?",
                (wound, step["cone_uid"]),
            )
            conn.execute(
                "UPDATE steps SET status='broken' WHERE order_id=? AND global_step_no=?",
                (oid, step["global_step_no"]),
            )
            conn.execute(
                "UPDATE orders SET status='break_open', cursor_cm=?, updated_at=? WHERE id=?",
                (at_cm, now, oid),
            )
            add_event(
                conn, oid, "break",
                {
                    "incident_id": incident_id,
                    "step_no": body.step_no,
                    "at_cm": at_cm,
                    "wound_cm": wound,
                    "segment_uid": seg.uid,
                    "segment_name": seg.name,
                },
            )
            inc = conn.execute("SELECT * FROM incidents WHERE id=?", (incident_id,)).fetchone()
            detail = _order_detail_from_row(conn, conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone())
            return {"incident": dict(inc), "order": detail}
    finally:
        conn.close()


def _load_open_incident(conn, oid: str, incident_id: str) -> sqlite3.Row:
    inc = conn.execute(
        "SELECT * FROM incidents WHERE id=? AND order_id=?", (incident_id, oid)
    ).fetchone()
    if inc is None:
        raise ApiError(404, "INCIDENT_NOT_FOUND", f"断纱记录 {incident_id} 不存在")
    if inc["status"] != "open":
        raise ApiError(409, "INCIDENT_RESOLVED", f"该断纱已按 {inc['status']} 处理，不能重复处理")
    return inc


def _disable_old_sheet_steps(conn, oid: str, rev: int, now: str) -> None:
    conn.execute(
        "UPDATE steps SET status='disabled' WHERE order_id=? AND rev=? AND status!='done'",
        (oid, rev),
    )


def _finish_recovery_replan(
    conn, oid: str, order: sqlite3.Row, *, reason: str, origin: int,
    queue: list[ConeQueueItem], seam_required: bool, now: str, context: dict,
) -> dict:
    """恢复动作后的统一重排落库；返回响应片段。"""
    result = plan_continuation(
        segments=_segment_dom(conn, oid),
        required_blocks=order["required_blocks"],
        queue=queue,
        origin_cm=origin,
        origin_seam_required=seam_required,
    )
    if result.ok:
        new_rev = order["plan_rev"] + 1
        sheet = _insert_revision_and_steps(
            conn, oid, new_rev, result, reason=reason, origin_cm=origin,
            seam_required=seam_required, now=now,
        )
        conn.execute(
            "UPDATE orders SET plan_rev=?, status='in_progress', cursor_cm=?, gap_json=NULL, "
            "decision_json=NULL, updated_at=? WHERE id=?",
            (new_rev, origin, now, oid),
        )
        return {"outcome": "replanned", "replan": {"ok": True, "trigger": reason, "rev": new_rev, "sheet": sheet}, "gap": None}

    g = gap_dict(result.gap, context=context)
    conn.execute(
        "UPDATE orders SET status='no_solution', gap_json=?, decision_json=NULL, updated_at=? WHERE id=?",
        (_json_dumps(g), now, oid),
    )
    add_event(conn, oid, "plan_failed", {"gap": g, "trigger": reason})
    return {"outcome": "no_solution", "replan": {"ok": False, "gap": g}, "gap": g}


def resolve_rewind(order_id: str, incident_id: str, note: Optional[str] = None) -> dict:
    """拆回上一道废边再绕：游标回退，拆下的纱记为损失（不回补筒余量），重排。"""
    conn = db.connect()
    try:
        with conn:
            order = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
            if order is None:
                raise ApiError(404, "ORDER_NOT_FOUND", f"工单 {order_id} 不存在")
            oid = order["id"]
            inc = _load_open_incident(conn, oid, incident_id)
            now = now_iso()
            at_cm = inc["at_cm"]

            segments = _segment_dom(conn, oid)
            preceding_wastes = [s for s in segments if s.kind == WASTE and s.end_cm <= at_cm]
            if not preceding_wastes:
                raise ApiError(
                    409,
                    "NO_PRECEDING_WASTE",
                    "断口之前没有废边可拆回，无法执行“拆回上一道废边”；请选择报废这块再接",
                )
            target = max(s.end_cm for s in preceding_wastes)
            removed_cm = at_cm - target
            if removed_cm < 0:
                raise ApiError(409, "REWIND_TARGET_INVALID", "回拆点坐标异常")

            resolution = {
                "action": "rewind_to_previous_waste",
                "from_cm": at_cm,
                "to_cm": target,
                "removed_cm": removed_cm,
                "removed_yarn_reused": False,
                "note": note,
                "resolved_at": now,
            }
            conn.execute(
                "UPDATE incidents SET status='resolved_rewind', resolved_at=?, resolution_json=? WHERE id=?",
                (now, _json_dumps(resolution), incident_id),
            )
            conn.execute(
                "UPDATE windings SET removed=1 WHERE ref_kind='incident' AND ref_id=?",
                (incident_id,),
            )
            _disable_old_sheet_steps(conn, oid, inc["rev"], now)
            add_event(conn, oid, "rewind", {
                "incident_id": incident_id,
                "from_cm": at_cm,
                "to_cm": target,
                "removed_cm": removed_cm,
                "yarn_reused": False,
                "note": note,
            })

            broken_step = conn.execute(
                "SELECT * FROM steps WHERE order_id=? AND global_step_no=?",
                (oid, inc["global_step_no"]),
            ).fetchone()
            queue = _build_queue(conn, oid, from_cone_ord=broken_step["cone_ord"])
            result_info = _finish_recovery_replan(
                conn, oid, order,
                reason="rewind", origin=target, queue=queue, seam_required=True, now=now,
                context={"trigger": "rewind", "incident_id": incident_id, "removed_cm": removed_cm, "target_cm": target},
            )

            fresh = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
            detail = _order_detail_from_row(conn, fresh)
            return {
                "outcome": result_info["outcome"],
                "incident": dict(conn.execute("SELECT * FROM incidents WHERE id=?", (incident_id,)).fetchone()),
                "rewind": resolution,
                "order": detail,
                "replan": result_info["replan"],
                "gap": result_info["gap"],
            }
    finally:
        conn.close()


def resolve_scrap_break(order_id: str, incident_id: str) -> dict:
    """报废断在其中的试布块，然后从断口处按实绕重排（该块此后允许落接头）。"""
    conn = db.connect()
    try:
        with conn:
            order = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
            if order is None:
                raise ApiError(404, "ORDER_NOT_FOUND", f"工单 {order_id} 不存在")
            oid = order["id"]
            inc = _load_open_incident(conn, oid, incident_id)
            now = now_iso()
            seg_row = conn.execute("SELECT * FROM segments WHERE uid=? AND order_id=?", (inc["segment_uid"], oid)).fetchone()
            if seg_row is None:
                raise ApiError(404, "SEGMENT_NOT_FOUND", "断口对应段不存在")

            conn.execute(
                "UPDATE segments SET scrapped=1, scrap_reason=?, scraped_at=? WHERE uid=?",
                (f"break:{incident_id}", now, inc["segment_uid"]),
            )
            resolution = {
                "action": "scrap_sample_block",
                "segment_uid": inc["segment_uid"],
                "segment_name": seg_row["name"],
                "at_cm": inc["at_cm"],
                "resolved_at": now,
            }
            conn.execute(
                "UPDATE incidents SET status='resolved_scrap', resolved_at=?, resolution_json=? WHERE id=?",
                (now, _json_dumps(resolution), incident_id),
            )
            _disable_old_sheet_steps(conn, oid, inc["rev"], now)
            add_event(conn, oid, "scrap", {
                "incident_id": incident_id,
                "segment_uid": inc["segment_uid"],
                "segment_name": seg_row["name"],
                "reason": f"break:{incident_id}",
                "at_cm": inc["at_cm"],
            })

            broken_step = conn.execute(
                "SELECT * FROM steps WHERE order_id=? AND global_step_no=?",
                (oid, inc["global_step_no"]),
            ).fetchone()
            queue = _build_queue(conn, oid, from_cone_ord=broken_step["cone_ord"])
            result_info = _finish_recovery_replan(
                conn, oid, order,
                reason="scrap", origin=inc["at_cm"], queue=queue, seam_required=True, now=now,
                context={"trigger": "scrap_break", "incident_id": incident_id,
                         "segment_uid": inc["segment_uid"]},
            )

            fresh = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
            detail = _order_detail_from_row(conn, fresh)
            return {
                "outcome": result_info["outcome"],
                "incident": dict(conn.execute("SELECT * FROM incidents WHERE id=?", (incident_id,)).fetchone()),
                "scrap": resolution,
                "order": detail,
                "replan": result_info["replan"],
                "gap": result_info["gap"],
            }
    finally:
        conn.close()


def scrap_decision(order_id: str, body: ScrapIn) -> dict:
    """处理“提前用尽点落在合格试布内”的决策：报废指定块后重排。"""
    conn = db.connect()
    try:
        with conn:
            order = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
            if order is None:
                raise ApiError(404, "ORDER_NOT_FOUND", f"工单 {order_id} 不存在")
            oid = order["id"]
            if order["status"] != "awaiting_decision" or not order["decision_json"]:
                raise ApiError(409, "NO_PENDING_DECISION", "当前没有待处理的接头决策")
            decision = json.loads(order["decision_json"])
            at_cm = body.at_cm or decision.get("at_cm") or order["cursor_cm"]

            segments = _segment_dom(conn, oid)
            target_seg: Optional[Segment] = None
            if body.segment_id:
                row = conn.execute(
                    "SELECT * FROM segments WHERE order_id=? AND (uid=? OR client_id=?)",
                    (oid, body.segment_id, body.segment_id),
                ).fetchone()
                if row is None:
                    raise ApiError(404, "SEGMENT_NOT_FOUND", f"段 {body.segment_id} 不存在")
                target_seg = next((s for s in segments if s.uid == row["uid"]), None)
                if target_seg is None or not (target_seg.start_cm <= at_cm <= target_seg.end_cm):
                    raise ApiError(422, "SEGMENT_DOES_NOT_CONTAIN_POINT",
                                   f"指定段不含接头点 {at_cm} cm")
            else:
                target_seg = locate_segment(at_cm, segments)

            if target_seg is None or target_seg.kind != SAMPLE:
                raise ApiError(422, "SCRAP_TARGET_NOT_SAMPLE",
                               f"坐标 {at_cm} 处不是试布块，无需报废")
            if target_seg.scrapped:
                raise ApiError(409, "ALREADY_SCRAPPED", "该试布块已报废")

            now = now_iso()
            reason = body.reason or f"forced-joint@{at_cm}cm"
            conn.execute(
                "UPDATE segments SET scrapped=1, scrap_reason=?, scraped_at=? WHERE uid=?",
                (reason, now, target_seg.uid),
            )
            add_event(conn, oid, "scrap", {
                "segment_uid": target_seg.uid,
                "segment_name": target_seg.name,
                "reason": reason,
                "at_cm": at_cm,
                "context": "forced_joint_decision",
            })

            exhausted_ord = int(decision.get("exhausted_cone_ord", -1))
            queue = _build_queue(conn, oid, from_cone_ord=exhausted_ord + 1)
            result_info = _finish_recovery_replan(
                conn, oid, order,
                reason="scrap", origin=at_cm, queue=queue, seam_required=True, now=now,
                context={"trigger": "forced_joint_scrap", "at_cm": at_cm,
                         "segment_uid": target_seg.uid},
            )

            fresh = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
            detail = _order_detail_from_row(conn, fresh)
            return {
                "outcome": result_info["outcome"],
                "scrap": {"segment_uid": target_seg.uid, "segment_name": target_seg.name,
                          "at_cm": at_cm, "reason": reason},
                "order": detail,
                "replan": result_info["replan"],
                "gap": result_info["gap"],
            }
    finally:
        conn.close()
