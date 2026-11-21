"""遮盖登记与脱敏供稿查询测试。

运行：python3 -m pytest tests/test_redaction.py
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as c:
        yield c


def import_doc(client, text, entities=None):
    r = client.post("/documents", json={"text": text, "entities": entities or []})
    assert r.status_code == 201, r.text
    return r.json()["document_id"]


def register(client, doc, revision, start, end):
    return client.post(f"/documents/{doc}/redactions",
                       json={"revision": revision, "start": start, "end": end})


def correct(client, doc, start, end, text=""):
    r = client.post(f"/documents/{doc}/corrections",
                    json={"start": start, "end": end, "text": text})
    assert r.status_code == 201, r.text
    return r.json()["correction_number"]


def retract(client, doc, number):
    return client.post(f"/documents/{doc}/corrections/{number}/retract")


def supply(client, doc):
    r = client.get(f"/documents/{doc}/supply")
    assert r.status_code == 200, r.text
    return r.json()


def full(client, doc):
    return client.get(f"/documents/{doc}").json()


# ---------------------------------------------------------------- 登记

def test_supply_closed_until_first_registration(client):
    doc = import_doc(client, "ABCDEFG")
    assert client.get(f"/documents/{doc}/supply").status_code == 404
    assert register(client, doc, 0, 2, 4).status_code == 201
    s = supply(client, doc)
    assert s["text"] == "AB[隐去]EFG"
    assert s["revision"] == 1


def test_stale_revision_rejected_and_version_unchanged(client):
    doc = import_doc(client, "ABCDEFG")
    assert register(client, doc, 0, 1, 2).status_code == 201
    r = register(client, doc, 0, 3, 4)          # 所见版号已过期
    assert r.status_code == 409
    assert r.json()["revision"] == 1
    assert full(client, doc)["revision"] == 1
    assert supply(client, doc)["text"] == "A[隐去]CDEFG"


def test_empty_or_out_of_range_registration_rejected(client):
    doc = import_doc(client, "ABCDEFG")
    assert register(client, doc, 0, 2, 2).status_code == 400
    assert register(client, doc, 0, 3, 2).status_code == 400
    assert register(client, doc, 0, 5, 9).status_code == 400
    assert client.get(f"/documents/{doc}/supply").status_code == 404


def test_adjacent_registrations_merge_into_one_placeholder(client):
    doc = import_doc(client, "ABCDEFGH")
    assert register(client, doc, 0, 1, 3).status_code == 201
    assert register(client, doc, 1, 3, 5).status_code == 201
    s = supply(client, doc)
    assert s["text"] == "A[隐去]FGH"
    assert s["redactions"] == [{"start": 1, "end": 5}]


def test_disjoint_registrations_each_get_placeholder(client):
    doc = import_doc(client, "ABCDEFGH")
    register(client, doc, 0, 1, 2)
    register(client, doc, 1, 4, 6)
    s = supply(client, doc)
    assert s["text"] == "A[隐去]CD[隐去]GH"
    assert s["redactions"] == [{"start": 1, "end": 5}, {"start": 7, "end": 11}]


# ---------------------------------------------------------------- 标注

def test_only_entities_fully_clear_of_redactions_are_supplied(client):
    doc = import_doc(client, "张三住在北京市东城区。", [
        {"number": 1, "kind": "person", "name": "张三", "start": 0, "end": 2},
        {"number": 2, "kind": "place", "name": "北京市", "start": 4, "end": 7},
        {"number": 3, "kind": "place", "name": "东城区", "start": 7, "end": 10},
    ])
    register(client, doc, 0, 6, 8)              # 部分压住“北京市”
    s = supply(client, doc)
    assert s["text"] == "张三住在北京[隐去]城区。"
    assert [e["number"] for e in s["entities"]] == [1]
    assert s["entities"][0]["start"] == 0 and s["entities"][0]["end"] == 2


def test_entity_ranges_use_redacted_text_coordinates(client):
    doc = import_doc(client, "甲乙丙丁戊己庚辛", [
        {"number": 1, "kind": "person", "name": "戊己", "start": 4, "end": 6},
        {"number": 2, "kind": "person", "name": "甲", "start": 0, "end": 1},
    ])
    register(client, doc, 0, 1, 3)              # 丙丁 -> [隐去]（3 字 -> 4 字）
    s = supply(client, doc)
    assert s["text"] == "甲[隐去]丁戊己庚辛"
    rng = {e["number"]: (e["start"], e["end"]) for e in s["entities"]}
    assert rng[2] == (0, 1)
    assert rng[1] == (6, 8)                     # 脱敏正文坐标
    assert s["text"][6:8] == "戊己"


def test_boundary_touching_entity_is_supplied(client):
    doc = import_doc(client, "甲乙丙丁戊", [
        {"number": 1, "kind": "person", "name": "丁戊", "start": 3, "end": 5},
    ])
    register(client, doc, 0, 1, 3)              # 乙丙，止于标注起点
    s = supply(client, doc)
    assert [e["number"] for e in s["entities"]] == [1]
    assert (s["entities"][0]["start"], s["entities"][0]["end"]) == (5, 7)


# ---------------------------------------------------------------- 勘误联动

def test_replacing_redacted_text_automatically_redacts_new_text(client):
    doc = import_doc(client, "ABCDEFG")
    register(client, doc, 0, 2, 4)              # CD
    correct(client, doc, 2, 4, "XY")            # 替换到遮盖文字
    s = supply(client, doc)
    assert s["text"] == "AB[隐去]EFG"
    assert full(client, doc)["text"] == "ABXYEFG"


def test_insert_between_two_redacted_chars_redacts_all_new_chars(client):
    doc = import_doc(client, "ABCDEFG")
    register(client, doc, 0, 2, 4)              # CD，插点在两字之间
    correct(client, doc, 3, 3, "ZZ")            # AB C ZZ D EFG
    s = supply(client, doc)
    assert s["text"] == "AB[隐去]EFG"
    assert full(client, doc)["text"] == "ABCZZDEFG"


def test_insert_at_redaction_boundary_is_not_redacted(client):
    doc = import_doc(client, "ABCDEFG")
    register(client, doc, 0, 2, 4)
    correct(client, doc, 2, 2, "Q")             # 紧贴遮盖段起点
    s = supply(client, doc)
    assert s["text"] == "ABQ[隐去]EFG"


def test_insert_outside_redaction_is_not_redacted(client):
    doc = import_doc(client, "ABCDEFG")
    register(client, doc, 0, 2, 4)
    correct(client, doc, 6, 6, "Q")
    assert supply(client, doc)["text"] == "AB[隐去]EFQG"


def test_retract_restores_original_redaction(client):
    doc = import_doc(client, "ABCDEFG")
    register(client, doc, 0, 2, 4)
    correct(client, doc, 2, 4, "XY")            # 覆盖遮盖章
    correct(client, doc, 2, 4, "PQ")            # 再次覆盖（勘误 2 与 1 冲突）
    assert retract(client, doc, 1).status_code == 409
    assert retract(client, doc, 2).status_code == 200
    assert supply(client, doc)["text"] == "AB[隐去]EFG"

    # 修正覆盖的勘误被撤回后，原遮盖仍按原文位置生效
    assert retract(client, doc, 1).status_code == 200
    assert supply(client, doc)["text"] == "AB[隐去]EFG"


def test_retracting_correction_that_added_redaction_clears_it(client):
    doc = import_doc(client, "ABCDEFG")
    register(client, doc, 0, 2, 4)
    correct(client, doc, 2, 4, "XY")            # 自动遮盖 XY
    assert retract(client, doc, 1).status_code == 200
    assert supply(client, doc)["text"] == "AB[隐去]EFG"


def test_manual_redaction_of_written_char_redacts_whole_restored_run(client):
    doc = import_doc(client, "甲乙丙丁戊")
    correct(client, doc, 1, 3, "WXYZ")          # 甲WXYZ丁戊，勘误 1 写入 WXYZ
    # 人工登记只遮盖其中一字
    assert register(client, doc, 1, 2, 3).status_code == 201
    assert supply(client, doc)["text"] == "甲W[隐去]YZ丁戊"

    assert retract(client, doc, 1).status_code == 200
    s = supply(client, doc)
    # 整段还原文字“乙丙”都按人工遮盖处理
    assert full(client, doc)["text"] == "甲乙丙丁戊"
    assert s["text"] == "甲[隐去]丁戊"


def test_manual_redaction_of_written_char_survives_later_corrections(client):
    doc = import_doc(client, "甲乙丙丁戊")
    correct(client, doc, 1, 3, "WXYZ")          # 1
    register(client, doc, 1, 2, 3)              # 遮盖 X
    correct(client, doc, 0, 0, "序")            # 2: 文首插入
    assert supply(client, doc)["text"] == "序甲W[隐去]YZ丁戊"


# ---------------------------------------------------------------- 一致性 / 回退

def test_supply_returns_same_revision_each_time(client):
    doc = import_doc(client, "ABCDEFG")
    register(client, doc, 0, 2, 4)
    first = supply(client, doc)
    assert first["revision"] == 1
    assert supply(client, doc) == first
    assert full(client, doc)["revision"] == 1


def test_supply_keeps_last_saved_copy_when_save_fails(client, monkeypatch):
    from app import service

    doc = import_doc(client, "ABCDEFG")
    register(client, doc, 0, 2, 4)
    good = supply(client, doc)

    def boom(conn, doc_id):
        raise RuntimeError("disk full")

    original = service._build_copy
    monkeypatch.setattr(service, "_build_copy", boom)
    r = client.post(f"/documents/{doc}/corrections",
                    json={"start": 0, "end": 1, "text": "Z"})
    assert r.status_code == 201
    assert r.json()["saved"] is False
    # 正文已生效，但供稿仍返回上次成功保存的版本
    assert full(client, doc)["text"] == "ZBCDEFG"
    assert full(client, doc)["revision"] == 2
    assert supply(client, doc) == good

    monkeypatch.setattr(service, "_build_copy", original)
    r = client.post(f"/documents/{doc}/corrections",
                    json={"start": 0, "end": 0, "text": "Q"})
    assert r.json()["saved"] is True
    assert full(client, doc)["revision"] == 3 == supply(client, doc)["revision"]


def test_correction_and_retraction_response_revision_matches_state(client):
    doc = import_doc(client, "ABCDEFG")
    register(client, doc, 0, 2, 4)
    r = client.post(f"/documents/{doc}/corrections",
                    json={"start": 0, "end": 1, "text": "Z"})
    assert r.json()["revision"] == 2
    assert supply(client, doc)["revision"] == 2
    r = retract(client, doc, 1)
    assert r.json()["revision"] == 3
    assert supply(client, doc)["revision"] == 3


def test_supply_on_missing_document_is_404(client):
    assert client.get("/documents/999/supply").status_code == 404
    assert register(client, 999, 0, 0, 1).status_code == 404
