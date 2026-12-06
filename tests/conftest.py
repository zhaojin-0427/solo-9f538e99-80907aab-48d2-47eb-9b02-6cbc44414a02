"""测试夹具：每个测试会话使用独立 SQLite 文件 + FastAPI TestClient。"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

# 必须在导入 app.db 之前设置数据库路径。
_TMP = Path(tempfile.mkdtemp(prefix="weaving-test-"))
os.environ["WEAVING_DB"] = str(_TMP / "weaving_test.db")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.main import create_app  # noqa: E402


@pytest.fixture(scope="session")
def app():
    application = create_app()
    yield application


@pytest.fixture()
def client(app):
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def db_path() -> str:
    return os.environ["WEAVING_DB"]


def base_payload(**overrides) -> dict:
    """标准演示排列：W0-20 / S1-100 / W1-20 / S2-100 / W2-20 = 260cm。"""
    payload = {
        "title": "试布批次-自测",
        "required_blocks": 2,
        "segments": [
            {"id": "w0", "kind": "waste", "name": "头道废边", "length_cm": 20},
            {"id": "s1", "kind": "sample", "name": "试布A", "length_cm": 100},
            {"id": "w1", "kind": "waste", "name": "间隔废边", "length_cm": 20},
            {"id": "s2", "kind": "sample", "name": "试布B", "length_cm": 100},
            {"id": "w2", "kind": "waste", "name": "尾废边", "length_cm": 20},
        ],
        "cones": [
            {"id": "c1", "length_cm": 160, "label": "余纱筒1"},
            {"id": "c2", "length_cm": 160, "label": "余纱筒2"},
        ],
    }
    payload.update(overrides)
    return payload


def legal_sheet_check(order: dict) -> None:
    """校验当前续绕单：覆盖区间、筒容约束、所有接头合规。"""
    from app.planner import Segment, joint_zone_at

    segs = [
        Segment(
            uid=s["uid"], ord=i, kind=s["kind"], length_cm=s["length_cm"],
            start_cm=s["start_cm"], end_cm=s["end_cm"], name=s["name"],
            scrapped=s["scrapped"],
        )
        for i, s in enumerate(order["segments"])
    ]
    sheet = order["current_sheet"]
    assert sheet is not None
    prev_end = sheet["origin_cm"]
    cone_by_uid = {c["uid"]: c for c in order["cones"]}
    for st in sheet["steps"]:
        assert st["start_cm"] == prev_end
        assert st["end_cm"] > st["start_cm"]
        assert st["planned_cm"] == st["end_cm"] - st["start_cm"]
        cone = cone_by_uid[st["cone_uid"]]
        assert st["planned_cm"] <= cone["declared_cm"]
        if st["joint"]:
            zone = joint_zone_at(st["joint"]["position_cm"], segs)
            assert zone is not None, f"接头 {st['joint']['position_cm']} 不在合规区"
            assert st["joint"]["position_cm"] == st["end_cm"]
        prev_end = st["end_cm"]
    assert prev_end == order["total_cm"]
    if sheet["origin_joint"]:
        assert joint_zone_at(sheet["origin_joint"]["position_cm"], segs) is not None
