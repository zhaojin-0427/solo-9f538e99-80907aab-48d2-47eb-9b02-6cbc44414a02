"""工单与进度的业务服务层：SQLite 事务 + 续绕状态机。

状态机
------
订单 status：
* in_progress      当前续绕单可报数；
* break_open       有断纱事故待处理（拆回 / 报废二选一）；
* awaiting_decision 提前用尽迫使接头落在合格试布内，等待报废该块后重排；
* completed        全部步骤按计划绕完，经纱接足全长；
* no_solution      无解（配额/纱量/接头几何），缺口已写入 gap_json，记录全部保留；
* pending_verification 待核：核对发现历史报废确认与实际用尽点/待报废试布不符，
  暂停该单的新报数、断纱及恢复操作，原台账只读保留，等待人工复核。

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
# 待核（pending_verification）
# ---------------------------------------------------------------------------

PENDING_STATUS = "pending_verification"


def _load_review(conn, order_id: str) -> Optional[dict]:
    row = conn.execute(
        "SELECT * FROM order_reviews WHERE order_id=?", (order_id,)
    ).fetchone()
    if row is None:
        return None
    return {
        "order_id": row["order_id"],
        "previous_status": row["previous_status"],
        "findings": json.loads(row["findings_json"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _flag_pending_verification(
    conn,
    order: sqlite3.Row,
    findings: list[dict],
    now: str,
) -> None:
    """把工单标为待核（含已完工单），不改动任何原有台账字段。

    同一工单再次核出新的错报时，合并复核结果（按短报 global_step_no 去重）
    并追加审计事件；不把工单打回完工/可报数状态。
    """
    oid = order["id"]
    previous_status = order["status"]
    existing = _load_review(conn, oid)
    if existing is None:
        previous_status = order["status"]
        merged = findings
        conn.execute(
            "INSERT INTO order_reviews (order_id, previous_status, findings_json, created_at, updated_at) "
            "VALUES (?,?,?,?,?)",
            (oid, previous_status, _json_dumps(merged), now, now),
        )
    else:
        previous_status = existing["previous_status"]
        merged = list(existing["findings"])
        known = {f.get("report_global_step_no") for f in merged}
        for f in findings:
            if f.get("report_global_step_no") not in known:
                merged.append(f)
        conn.execute(
            "UPDATE order_reviews SET findings_json=?, updated_at=? WHERE order_id=?",
            (_json_dumps(merged), now, oid),
        )
    conn.execute(
        "UPDATE orders SET status=?, updated_at=? WHERE id=?",
        (PENDING_STATUS, now, oid),
    )
    add_event(
        conn,
        oid,
        "order_flagged_pending_verification",
        {
            "previous_status": previous_status,
            "findings": findings,
            "action": "原台账保留，暂停新报数/断纱/恢复，待人工复核",
        },
    )


def _ensure_writable(order: sqlite3.Row) -> None:  # noqa: F821
    """待核工单暂停接收新的报数、断纱及恢复操作；其余状态由各接口自行校验。"""
    if order["status"] == PENDING_STATUS:
        raise ApiError(
            409,
            "ORDER_PENDING_VERIFICATION",
            "工单存在待核的报废确认（用尽点/待报废试布不符），已暂停接收新的报数、断纱及恢复操作；"
            "原台账保留，请先人工复核。",
        )


def _scrap_segment_before(
    uid: str,
    report_seq: Optional[int],
    scrap_seqs_by_uid: dict[str, list[int]],
    segments: list[Segment],
) -> bool:
    """判断某试布段在该次短报之前是否已经报废（接单时预报废 / 更早的报废动作）。"""
    if report_seq is not None:
        if any(s <= report_seq for s in scrap_seqs_by_uid.get(uid, [])):
            return True
    seg = next((s for s in segments if s.uid == uid), None)
    if seg is not None and seg.scrapped and not scrap_seqs_by_uid.get(uid):
        return True  # 接单时即标记报废，没有报废事件
    if seg is not None and seg.scrapped and report_seq is None:
        return True  # 无可靠事件序号时按已报废处理，避免误判
    return False


def _short_report_evidence(
    conn, oid: str, segments: list[Segment], order_status: Optional[str] = None
) -> list[dict]:
    """逐次短报重建“实际用尽点 / 应报废试布 / 已确认报废”的核对证据。

    不依赖当前工单状态，只按只追加的 reports / steps / plan_revisions / events
    还原每次短报及其后续报废确认；旧 SQLite 卷中的历史工单同样适用。
    """
    reports = conn.execute(
        "SELECT * FROM reports WHERE order_id=? ORDER BY id", (oid,)
    ).fetchall()
    rev_rows = {
        r["rev"]: r
        for r in conn.execute(
            "SELECT * FROM plan_revisions WHERE order_id=?", (oid,)
        ).fetchall()
    }
    seg_client = {
        r["uid"]: r["client_id"]
        for r in conn.execute(
            "SELECT uid, client_id FROM segments WHERE order_id=?", (oid,)
        ).fetchall()
    }
    events = conn.execute("SELECT * FROM events WHERE order_id=? ORDER BY seq", (oid,)).fetchall()
    report_seq_by_global: dict[int, int] = {}
    forced_scraps: list[tuple[int, dict]] = []
    scrap_seqs_by_uid: dict[str, list[int]] = {}
    for ev in events:
        payload = json.loads(ev["payload_json"])
        if ev["type"] == "report":
            g = payload.get("global_step_no")
            if g is not None:
                report_seq_by_global.setdefault(int(g), int(ev["seq"]))
        elif ev["type"] == "scrap":
            uid = payload.get("segment_uid")
            if uid:
                scrap_seqs_by_uid.setdefault(uid, []).append(int(ev["seq"]))
            if (
                payload.get("context") == "forced_joint_decision"
                or payload.get("report_global_step_no") is not None
            ):
                forced_scraps.append((int(ev["seq"]), payload))

    def _attempts() -> dict[int, set[int]]:
        """旧逻辑曾按“别处坐标”写下的续绕起点，按版本号收集。"""
        out: dict[int, set[int]] = {}
        for ev in events:
            payload = json.loads(ev["payload_json"])
            if ev["type"] in ("plan_created", "replan") and payload.get("origin_cm") is not None:
                out.setdefault(int(payload["rev"]), set()).add(int(payload["origin_cm"]))
        return out

    attempted_origins = _attempts()

    shorts: list[tuple[Any, Any]] = []
    for r in reports:
        step = conn.execute(
            "SELECT * FROM steps WHERE order_id=? AND global_step_no=?",
            (oid, r["global_step_no"]),
        ).fetchone()
        if step is None:
            continue
        if r["actual_cm"] < step["planned_cm"]:
            shorts.append((r, step))

    short_seqs = sorted(
        s for s in (report_seq_by_global.get(r["global_step_no"]) for r, _ in shorts) if s is not None
    )

    def _segments_before(report_seq: Optional[int]) -> list[Segment]:
        """按“该次短报发生之前”的报废状态还原段排列（只追加的报废事件可重建）。"""
        return [
            Segment(
                uid=s.uid, ord=s.ord, kind=s.kind, length_cm=s.length_cm,
                start_cm=s.start_cm, end_cm=s.end_cm, name=s.name,
                scrapped=(
                    False if s.kind != SAMPLE else _scrap_segment_before(
                        s.uid, report_seq, scrap_seqs_by_uid, segments
                    )
                ),
            )
            for s in segments
        ]

    out: list[dict] = []
    for r, step in shorts:
        e_cm = int(step["start_cm"]) + int(r["actual_cm"])
        seg_at = locate_segment(e_cm, segments)
        report_seq = report_seq_by_global.get(r["global_step_no"])
        next_seq: Optional[int] = None
        if report_seq is not None:
            next_seq = next((s for s in short_seqs if s > report_seq), None)

        # 待报废试布：用尽点严格落在“当时未报废”的试布内部（不在废边/报废块边界上，
        # 否则该点本身是合规接头位，无需报废）。
        expected = None
        if seg_at is not None and seg_at.kind == SAMPLE:
            seg_before = _segments_before(report_seq)
            if joint_zone_at(e_cm, seg_before) is None:
                expected = seg_at

        rev_after = rev_rows.get(r["rev"] + 1)
        # 只有“按这次短报生成”的下一版单才能当作确认结果：起点必须等于实际用尽点，
        # 或等于该版 replan 事件记录的原始起点（说明表内起点后来被改过）。
        # 若下一版单并不由这次短报生成（起点是另一次短报的用尽点、且无原始事件佐证），
        # 说明这次短报没有结转（旧逻辑下可能出现），不能据此判错，转人工。
        followed_from_this_report = rev_after is not None and (
            int(rev_after["origin_cm"]) == e_cm
            or e_cm in attempted_origins.get(r["rev"] + 1, set())
        )
        if followed_from_this_report:
            confirmed_at: Optional[int] = int(rev_after["origin_cm"])
            documented_at: Optional[int] = None
            if (
                int(rev_after["origin_cm"]) != e_cm
                and e_cm in attempted_origins.get(r["rev"] + 1, set())
            ):
                # 该版续绕单确实是按这次短报的用尽点生成的；表中起点后来被改成了别处，
                # 说明漏绕点来自确认后的错误续绕（而非确认本身），仍按错报位置处理。
                documented_at = int(rev_after["origin_cm"])
                confirmed_at = e_cm
        elif rev_after is not None:
            # 不能确定归属：不把该版起点当成本次确认结果，仅提示人工核对。
            confirmed_at = None
            documented_at = None
            unattributed_position = int(rev_after["origin_cm"])
        else:
            confirmed_at = None
            documented_at = None
            unattributed_position = None

        assoc_scrap: Optional[dict] = None
        for fseq, fpayload in forced_scraps:
            if report_seq is not None and fseq <= report_seq:
                continue
            if next_seq is not None and fseq >= next_seq:
                continue
            rg = fpayload.get("report_global_step_no")
            if rg is not None and int(rg) != int(r["global_step_no"]):
                continue
            assoc_scrap = fpayload
            break

        scrap_uid = assoc_scrap.get("segment_uid") if assoc_scrap else None
        if assoc_scrap is not None and confirmed_at is None:
            confirmed_at = assoc_scrap.get("at_cm")

        cutover = "replanned" if followed_from_this_report else (
            "not_carried_forward" if rev_after is None else "unattributed"
        )

        issues: list[str] = []
        if confirmed_at is not None:
            if int(confirmed_at) != e_cm:
                issues.append("POSITION_MISMATCH")
            if expected is not None:
                if scrap_uid is None:
                    if rev_after is not None and rev_after["reason"] == "report_exhausted":
                        # 机器自动在“合法接头区”用尽并重排：不应要求报废，故只有该版
                        # 说明确认时本应报废却查无报废记录，才算缺报废。
                        issues.append("MISSING_SCRAP")
                elif scrap_uid != expected.uid:
                    issues.append("SCRAP_BLOCK_MISMATCH")
            elif scrap_uid is not None:
                issues.append("WRONGLY_SCRAPPED")
        elif unattributed_position is not None and cutover == "unattributed":
            # 下一版单无法归属到这次短报：只提示人工核对，不自动判错。
            issues.append("UNATTRIBUTED_NEXT_REVISION")

        wrong_pos = documented_at if documented_at is not None else (
            int(confirmed_at) if "POSITION_MISMATCH" in issues else None
        )
        wrong_seg_uid = (
            scrap_uid
            if ("SCRAP_BLOCK_MISMATCH" in issues or "WRONGLY_SCRAPPED" in issues)
            else None
        )
        wrong_seg = next((s for s in segments if s.uid == wrong_seg_uid), None) if wrong_seg_uid else None
        scrap_seg = next((s for s in segments if s.uid == scrap_uid), None) if scrap_uid else None

        summary_parts = [
            f"步骤#{step['seq_in_rev']} 实绕 {r['actual_cm']}/{step['planned_cm']} cm，"
            f"实际用尽点 {e_cm} cm（{seg_at.name if seg_at else '段外'}）"
        ]
        if wrong_pos is not None:
            summary_parts.append(f"确认位置 {wrong_pos} cm 与用尽点不符")
        if wrong_seg is not None:
            summary_parts.append(f"误报废试布「{wrong_seg.name}」")
        if "MISSING_SCRAP" in issues and expected is not None:
            summary_parts.append(f"应报废试布「{expected.name}」却没有报废记录")
        if "UNATTRIBUTED_NEXT_REVISION" in issues:
            summary_parts.append(
                f"下一版起点 {unattributed_position} cm 无法归属到本次短报，需人工核对"
            )

        out.append(
            {
                "report_global_step_no": r["global_step_no"],
                "report_rev": r["rev"],
                "step_no": step["seq_in_rev"],
                "planned_cm": step["planned_cm"],
                "actual_cm": r["actual_cm"],
                "exhaustion_point_cm": e_cm,
                "exhaustion_segment_uid": seg_at.uid if seg_at else None,
                "exhaustion_segment_id": seg_client.get(seg_at.uid) if seg_at else None,
                "exhaustion_segment_name": seg_at.name if seg_at else None,
                "exhaustion_segment_kind": seg_at.kind if seg_at else None,
                "expected_scrap_segment_uid": expected.uid if expected else None,
                "expected_scrap_segment_id": seg_client.get(expected.uid) if expected else None,
                "expected_scrap_segment_name": expected.name if expected else None,
                "confirmed_position_cm": confirmed_at,
                "scrapped_segment_uid": scrap_uid,
                "scrapped_segment_id": seg_client.get(scrap_uid) if scrap_uid else None,
                "scrapped_segment_name": scrap_seg.name if scrap_seg else None,
                "wrong_position_cm": wrong_pos,
                "wrongly_scrapped_segment_uid": wrong_seg_uid,
                "wrongly_scrapped_segment_id": seg_client.get(wrong_seg_uid) if wrong_seg_uid else None,
                "wrongly_scrapped_segment_name": wrong_seg.name if wrong_seg else None,
                "issues": issues,
                "check_result": "mismatch" if issues else ("ok" if confirmed_at is not None else "unconfirmed"),
                "summary": "；".join(summary_parts) + ("。" if issues else ""),
            }
        )
    return out


def audit_legacy_order(conn, order: sqlite3.Row) -> Optional[dict]:  # noqa: F821
    """核对一张工单的全部短报；发现报废块/确认位置不符时标为待核并留档。"""
    oid = order["id"]
    if order["status"] == PENDING_STATUS:
        return _load_review(conn, oid)
    findings = [
        ev
        for ev in _short_report_evidence(conn, oid, _segment_dom(conn, oid), order["status"])
        if ev["issues"]
    ]
    if not findings:
        return None
    _flag_pending_verification(conn, order, findings, now_iso())
    return _load_review(conn, oid)


def audit_all_orders() -> list[str]:
    """启动时核对既有 SQLite 库中的历史工单（含已完工的），返回本次新标待核的工单 id。"""
    conn = db.connect()
    flagged: list[str] = []
    try:
        rows = conn.execute("SELECT * FROM orders ORDER BY created_at").fetchall()
        with conn:
            for row in rows:
                if row["status"] == PENDING_STATUS:
                    continue
                review = audit_legacy_order(conn, row)
                if review is not None:
                    flagged.append(row["id"])
        return flagged
    finally:
        conn.close()


def _audit_if_needed(conn, order_row: sqlite3.Row) -> sqlite3.Row:  # noqa: F821
    """任何读写路径上先核对一次（幂等）：历史脏单在首次访问时即被标待核。

    已在待核的单直接返回；核对无问题则原样返回。返回最新的工单行。
    """
    if order_row is None or order_row["status"] == PENDING_STATUS:
        return order_row
    oid = order_row["id"]
    with conn:
        audit_legacy_order(conn, order_row)
    return conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()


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


def _exhaustion_points(conn, order_id: str) -> list[dict]:
    """实绕台账中全部“短报”（提前用尽）的用尽点，按发生顺序列出。"""
    segments = _segment_dom(conn, order_id)
    rows = conn.execute(
        "SELECT r.*, s.seq_in_rev, s.start_cm, s.end_cm, s.planned_cm, s.cone_ord "
        "FROM reports r JOIN steps s "
        "ON s.order_id=r.order_id AND s.global_step_no=r.global_step_no "
        "WHERE r.order_id=? AND r.actual_cm < s.planned_cm ORDER BY r.id",
        (order_id,),
    ).fetchall()
    seg_client = {
        r["uid"]: r["client_id"]
        for r in conn.execute(
            "SELECT uid, client_id FROM segments WHERE order_id=?", (order_id,)
        ).fetchall()
    }
    out = []
    for r in rows:
        e_cm = r["start_cm"] + r["actual_cm"]
        seg = locate_segment(e_cm, segments)
        zone = joint_zone_at(e_cm, segments)
        out.append(
            {
                "global_step_no": r["global_step_no"],
                "rev": r["rev"],
                "step_no": r["seq_in_rev"],
                "cone_ord": r["cone_ord"],
                "planned_cm": r["planned_cm"],
                "actual_cm": r["actual_cm"],
                "exhaustion_point_cm": e_cm,
                "segment_uid": seg.uid if seg else None,
                "segment_id": seg_client.get(seg.uid) if seg else None,
                "segment_name": seg.name if seg else None,
                "segment_kind": seg.kind if seg else None,
                "joint_zone_uid": zone.uid if zone else None,
                "joint_zone_id": seg_client.get(zone.uid) if zone else None,
                "joint_zone_name": zone.name if zone else None,
                "joint_zone_kind": zone.kind if zone else None,
            }
        )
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
    row = _audit_if_needed(conn, row)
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
    review = _load_review(conn, oid)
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
        "pending_verification": review,
        "exhaustion_points": _exhaustion_points(conn, oid),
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
            # 列表路径同样先核对历史台账，避免脏单被当成正常可办而漏标待核。
            fresh = _audit_if_needed(conn, conn.execute(
                "SELECT * FROM orders WHERE id=?", (r["id"],)
            ).fetchone())
            d = {
                "id": fresh["id"],
                "title": fresh["title"],
                "status": fresh["status"],
                "required_blocks": fresh["required_blocks"],
                "total_cm": fresh["total_cm"],
                "cursor_cm": fresh["cursor_cm"],
                "plan_rev": fresh["plan_rev"],
                "created_at": fresh["created_at"],
                "updated_at": fresh["updated_at"],
                "gap": json.loads(fresh["gap_json"]) if fresh["gap_json"] else None,
            }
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
            order = _audit_if_needed(conn, order)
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

            _ensure_writable(order)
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
                            "report_global_step_no": step["global_step_no"],
                            "expected_segment_uid": (result.gap.details or {}).get("segment_uid"),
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
            order = _audit_if_needed(conn, order)
            _ensure_writable(order)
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
            order = _audit_if_needed(conn, order)
            _ensure_writable(order)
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
            order = _audit_if_needed(conn, order)
            _ensure_writable(order)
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


def _pending_report_evidence(conn, oid: str, order: sqlite3.Row, decision: dict) -> dict:
    """确定本次待确认报废所对应的那次短报，重建其实际用尽点与应报废试布。

    以短报记录为准（不采信请求里的任意坐标）；旧单多次短报时按每笔短报分别核对，
    依靠 decision / 紧急事件 / 上一版续绕单起点把确认与对应短报绑在一起。
    """
    evidence = _short_report_evidence(conn, oid, _segment_dom(conn, oid))
    if not evidence:
        raise ApiError(
            409,
            "NO_PENDING_DECISION",
            "工单没有可核对的短报台账，无法确认报废；原状态与台账保持不变，请人工复核。",
        )

    target_g = decision.get("report_global_step_no")
    picked: Optional[dict] = None
    if target_g is not None:
        picked = next(
            (e for e in evidence if int(e["report_global_step_no"]) == int(target_g)), None
        )
    if picked is None:
        # 兼容旧库：没有 report_global_step_no 时，按决策里记录的用尽点定位对应短报，
        # 再优先选择与当前版本/游标一致的那一笔；绝不使用请求体里传来的任意坐标。
        decision_at = decision.get("at_cm")
        candidates: list[dict] = []
        if decision_at is not None:
            candidates = [
                e for e in evidence if int(e["exhaustion_point_cm"]) == int(decision_at)
            ]
        if candidates:
            same_rev = [e for e in candidates if int(e["report_rev"]) == int(order["plan_rev"])]
            if same_rev:
                candidates = same_rev
            unconfirmed = [e for e in candidates if e["confirmed_position_cm"] is None]
            if unconfirmed:
                candidates = unconfirmed
            picked = candidates[0]
        if picked is None and len(evidence) == 1:
            picked = evidence[0]
    if picked is None:
        raise ApiError(
            409,
            "NO_PENDING_DECISION",
            "无法把本次报废确认对应到任何一笔短报；已保留待确认状态与原台账，请人工复核。",
            {"reports": [e["report_global_step_no"] for e in evidence]},
        )
    return picked


def scrap_decision(order_id: str, body: ScrapIn) -> dict:
    """报废确认：以短报记录的实际用尽点与待报废试布为准，不符的请求原样退回。

    * 未提供 at_cm / segment_id：按短报用尽点照常办理（含旧单的多次短报）；
    * 提供了但和短报对不上：422/409 退回，保留待确认状态、原台账与实绕记录；
    * 确认正确：从实绕点续绕；算不出新单仍保留已确认的报废与缺口（no_solution）。
    """
    conn = db.connect()
    try:
        with conn:
            order = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
            if order is None:
                raise ApiError(404, "ORDER_NOT_FOUND", f"工单 {order_id} 不存在")
            oid = order["id"]
            order = _audit_if_needed(conn, order)
            _ensure_writable(order)
            if order["status"] != "awaiting_decision" or not order["decision_json"]:
                raise ApiError(409, "NO_PENDING_DECISION", "当前没有待处理的接头决策")
            decision = json.loads(order["decision_json"])
            evidence = _pending_report_evidence(conn, oid, order, decision)
            at_cm = int(evidence["exhaustion_point_cm"])
            expected_uid = evidence.get("expected_scrap_segment_uid")

            segments = _segment_dom(conn, oid)
            target_seg = next((s for s in segments if s.uid == expected_uid), None)
            if target_seg is None:
                target_seg = locate_segment(at_cm, segments) if expected_uid is None else None
            if target_seg is None or target_seg.kind != SAMPLE:
                raise ApiError(
                    422,
                    "SCRAP_TARGET_NOT_SAMPLE",
                    f"实际用尽点 {at_cm} cm 处找不到待报废的试布块；已保留待确认状态与原台账。",
                    {
                        "at_cm": at_cm,
                        "report_global_step_no": evidence["report_global_step_no"],
                        "expected_segment_uid": expected_uid,
                    },
                )
            if target_seg.scrapped:
                raise ApiError(
                    409,
                    "ALREADY_SCRAPPED",
                    f"待报废试布「{target_seg.name}」已报废；已保留待确认状态与原台账。",
                    {"segment_uid": target_seg.uid, "at_cm": at_cm},
                )

            # 请求显式给出的值：必须与短报记录一致，否则原样退回（不落账、不改状态）。
            if body.at_cm is not None and int(body.at_cm) != at_cm:
                raise ApiError(
                    422,
                    "SCRAP_POSITION_MISMATCH",
                    (
                        f"报废确认位置 {body.at_cm} cm 与短报记录的实际用尽点 {at_cm} cm 不符；"
                        "已退回，保留待确认状态与原台账，未改动任何报废/实绕记录。"
                    ),
                    {
                        "given_at_cm": int(body.at_cm),
                        "actual_exhaustion_cm": at_cm,
                        "report_global_step_no": evidence["report_global_step_no"],
                        "expected_segment_uid": target_seg.uid,
                        "expected_segment_id": evidence.get("expected_scrap_segment_id"),
                        "exhaustion_segment_uid": evidence.get("exhaustion_segment_uid"),
                    },
                )
            if body.segment_id:
                row = conn.execute(
                    "SELECT * FROM segments WHERE order_id=? AND (uid=? OR client_id=?)",
                    (oid, body.segment_id, body.segment_id),
                ).fetchone()
                if row is None:
                    raise ApiError(
                        422,
                        "SCRAP_TARGET_MISMATCH",
                        f"指定的段 {body.segment_id} 不存在；已退回，保留待确认状态与原台账。",
                        {"given_segment_id": body.segment_id, "expected_segment_uid": target_seg.uid},
                    )
                if row["uid"] != target_seg.uid:
                    raise ApiError(
                        422,
                        "SCRAP_TARGET_MISMATCH",
                        (
                            f"指定报废的试布「{row['name']}」不是用尽点 {at_cm} cm 所在的"
                            f"待报废试布「{target_seg.name}」；已退回，保留待确认状态与原台账。"
                        ),
                        {
                            "given_segment_id": body.segment_id,
                            "given_segment_uid": row["uid"],
                            "expected_segment_uid": target_seg.uid,
                            "expected_segment_id": evidence.get("expected_scrap_segment_id"),
                            "actual_exhaustion_cm": at_cm,
                        },
                    )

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
                "report_global_step_no": evidence["report_global_step_no"],
                "expected_from_report": True,
            })

            # 从实际实绕点继续绕，而不是从请求给出的别处坐标。
            exhausted_ord = int(
                decision.get("exhausted_cone_ord", evidence.get("cone_ord", -1))
            )
            queue = _build_queue(conn, oid, from_cone_ord=exhausted_ord + 1)
            result_info = _finish_recovery_replan(
                conn, oid, order,
                reason="scrap", origin=at_cm, queue=queue, seam_required=True, now=now,
                context={"trigger": "forced_joint_scrap", "at_cm": at_cm,
                         "segment_uid": target_seg.uid,
                         "report_global_step_no": evidence["report_global_step_no"]},
            )

            fresh = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
            detail = _order_detail_from_row(conn, fresh)
            return {
                "outcome": result_info["outcome"],
                "scrap": {"segment_uid": target_seg.uid, "segment_name": target_seg.name,
                          "at_cm": at_cm, "reason": reason,
                          "report_global_step_no": evidence["report_global_step_no"]},
                "verified_from_report": {
                    "report_global_step_no": evidence["report_global_step_no"],
                    "actual_exhaustion_cm": at_cm,
                    "expected_segment_uid": target_seg.uid,
                    "expected_segment_id": evidence.get("expected_scrap_segment_id"),
                },
                "order": detail,
                "replan": result_info["replan"],
                "gap": result_info["gap"],
            }
    finally:
        conn.close()
