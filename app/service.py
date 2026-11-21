"""业务操作层（框架无关）：导入、勘误、撤回、版本查询、实体检索、遮盖与供稿。

所有写操作在单个事务内完成；版本查询在一次读事务内取正文与标注，
保证“从同一版返回”。

遮盖用“源坐标”锚定：每条遮盖登记都记为原文坐标（target='orig'）或
某笔勘误写入文本的坐标（target='ins', src=勘误号）。这样勘误/撤回只
需要增删片段，遮盖会随片段表的投影自动跟随，撤回时被还原的文字自然
恢复原有遮盖。

供稿查询读取 `redaction_copies` 中最近一次成功保存的脱敏副本；每次成功
的登记/勘误/撤回都会（在状态提交之后）尝试刷新该副本，刷新失败只记录
日志并保留上一份，因此查询永远返回同一版的“正文 + 标注 + 版号”。
"""

from __future__ import annotations

import json
import logging
import sqlite3

from . import db, engine

log = logging.getLogger(__name__)


class NotFoundError(Exception):
    pass


class ValidationError(Exception):
    pass


class ConflictError(Exception):
    def __init__(self, message: str, conflicts: list[int]):
        super().__init__(message)
        self.conflicts = conflicts


class StaleRevisionError(Exception):
    """档案员所见版号已过期（登记必须基于当前版）。"""

    def __init__(self, message: str, current: int):
        super().__init__(message)
        self.current = current


class NotPublishedError(Exception):
    """该稿尚未开放供稿（尚无成功的遮盖登记与脱敏副本）。"""


# ---------------------------------------------------------------- 导入

def import_document(conn: sqlite3.Connection, text: str, entities: list[dict]) -> dict:
    """导入正文及带编号、按字符区间标出的人名/地名。"""
    used: set[int] = set()
    for ent in entities:
        n = ent.get("number")
        if n is not None:
            if n in used:
                raise ValidationError(f"实体编号重复: {n}")
            used.add(n)

    assigned: list[dict] = []
    next_n = 1
    for ent in entities:
        ent = dict(ent)
        if ent.get("number") is None:
            while next_n in used:
                next_n += 1
            ent["number"] = next_n
            used.add(next_n)
        s, t = ent["start"], ent["end"]
        if not (0 <= s < t <= len(text)):
            raise ValidationError(
                f"实体 {ent['number']} 区间 [{s}, {t}) 超出正文范围或为空")
        assigned.append(ent)

    cur = conn.execute(
        "INSERT INTO documents (original_text) VALUES (?)", (text,))
    doc_id = cur.lastrowid
    conn.executemany(
        'INSERT INTO entities (document_id, number, kind, name, start, "end")'
        " VALUES (?, ?, ?, ?, ?, ?)",
        [(doc_id, e["number"], e["kind"], e["name"], e["start"], e["end"])
         for e in assigned],
    )
    db.save_pieces(conn, doc_id, [engine.piece("orig", None, 0, len(text))])
    return {"document_id": doc_id, "revision": 0, "entity_count": len(assigned)}


# ---------------------------------------------------------------- 勘误

def apply_correction(conn: sqlite3.Connection, doc_id: int,
                     s: int, e: int, text: str) -> dict:
    """按当前版把 [s, e) 替换为 text，返回勘误号。

    若本次编辑改删到遮盖文字，或在两个遮盖字之间插字，则新增的每个字符
    都登记为本次勘误的自动遮盖，使其在脱敏正文中一并被隐去。
    """
    doc = _get_document(conn, doc_id)
    pieces = db.load_pieces(conn, doc_id)
    total = engine.total_length(pieces)
    if not (0 <= s <= e <= total):
        raise ValidationError(f"区间 [{s}, {e}) 超出当前版长度 {total}")
    if s == e and not text:
        raise ValidationError("空操作：区间为空且未提供替换文本")

    number = db.next_correction_number(conn, doc_id)
    kind = "insert" if s == e else ("delete" if not text else "replace")

    orig_marks, ins_marks = db.load_marks(conn, doc_id)
    runs = engine.redacted_runs(pieces, orig_marks, ins_marks)
    touches_redaction = engine.redaction_touched(s, e, bool(text), runs)

    new_pieces, deleted, conflicts = engine.apply_edit(pieces, s, e, text, number)
    deleted_text = engine.render(deleted, doc["original_text"],
                                 db.correction_texts(conn, doc_id))

    # 标注受影响判定：用应用前的片段表（与 [s, e) 同一坐标系）
    effects = []
    for ent in _entities(conn, doc_id):
        ca, cb = engine.current_range(pieces, ent["start"], ent["end"])
        if engine.edit_touches_span(s, e, bool(text), ca, cb):
            effects.append(ent["id"])

    conn.execute(
        "INSERT INTO corrections"
        " (document_id, number, kind, text, range_start, range_end,"
        "  deleted_text, deleted_pieces)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (doc_id, number, kind, text, s, e, deleted_text, db.dumps_pieces(deleted)),
    )
    conn.executemany(
        "INSERT INTO correction_conflicts (document_id, correction_number, target_number)"
        " VALUES (?, ?, ?)",
        [(doc_id, number, t) for t in sorted(conflicts)],
    )
    conn.executemany(
        "INSERT INTO entity_effects (document_id, entity_id, correction_number)"
        " VALUES (?, ?, ?)",
        [(doc_id, ent_id, number) for ent_id in effects],
    )
    db.save_pieces(conn, doc_id, new_pieces)

    if touches_redaction and text:
        # 本次新增的每一个字符都遮盖：登记为该笔勘误写入文本的自动遮盖。
        db.insert_marks(conn, doc_id, "auto", "ins", number,
                        [(0, len(text))], created_by=number)

    revision = _bump_revision(conn, doc_id)
    return {"correction_number": number, "kind": kind, "revision": revision}


def retract_correction(conn: sqlite3.Connection, doc_id: int, number: int) -> dict:
    """按号撤回一笔勘误。

    若仍生效的后续勘误改删了该笔写入的文字、在其中插字，或在该笔纯删除
    留下的接缝插字/跨缝改删，则抛出 ConflictError（携带冲突勘误号），
    当前版保持不变；否则只还原这一笔。

    撤回时：该笔触发的自动遮盖撤销，被还原的文字恢复其原有（人工/自动）
    遮盖；若档案员曾人工登记遮盖该笔写入的任一字，则整段还原文字也登记
    为人工遮盖。
    """
    _get_document(conn, doc_id)
    row = conn.execute(
        "SELECT * FROM corrections WHERE document_id = ? AND number = ?",
        (doc_id, number),
    ).fetchone()
    if row is None:
        raise NotFoundError(f"勘误号不存在: {number}")
    if row["status"] == "retracted":
        raise ValidationError(f"勘误 {number} 已撤回")

    conflicts = db.active_conflicts_against(conn, doc_id, number)
    if conflicts:
        raise ConflictError("存在仍生效的冲突后续勘误，保留现版", conflicts)

    pieces = db.load_pieces(conn, doc_id)
    deleted = db.loads_pieces(row["deleted_pieces"])

    # “整段还原文字也按人工登记遮盖处理”：只要该笔写入的文字曾被人工
    # 登记遮盖，撤回后还原的整段文字都补上人工遮盖。
    restore_redacted = db.has_marks(conn, doc_id, "ins", number, origin="manual")

    new_pieces = engine.revert_edit(pieces, deleted, number, row["kind"])
    db.save_pieces(conn, doc_id, new_pieces)
    conn.execute(
        "UPDATE corrections SET status = 'retracted'"
        " WHERE document_id = ? AND number = ?",
        (doc_id, number),
    )
    # 该笔不再生效：它对标注的影响随之解除
    conn.execute(
        "DELETE FROM entity_effects WHERE document_id = ? AND correction_number = ?",
        (doc_id, number),
    )

    if restore_redacted:
        orig_spans: list[tuple[int, int]] = []
        ins_spans: dict[int, list[tuple[int, int]]] = {}
        for p in deleted:
            if p["kind"] == "orig":
                orig_spans.append((p["a"], p["b"]))
            elif p["kind"] == "ins":
                ins_spans.setdefault(p["src"], []).append((p["a"], p["b"]))
        if orig_spans:
            db.insert_marks(conn, doc_id, "manual", "orig", None, orig_spans)
        for src, group in ins_spans.items():
            db.insert_marks(conn, doc_id, "manual", "ins", src, group)

    # 该笔写入的文字已不存在：撤销它的全部遮盖登记。
    db.drop_marks(conn, doc_id, "ins", number)

    revision = _bump_revision(conn, doc_id)
    return {"retracted": number, "revision": revision}


# ---------------------------------------------------------------- 遮盖登记

def register_redaction(conn: sqlite3.Connection, doc_id: int, revision: int,
                       ranges: list[tuple[int, int]]) -> dict:
    """档案员按所见版号登记若干段遮盖。

    区间是现稿（未脱敏全文）中的非空左闭右开字符区间。版号与当前版不符
    即拒绝。登记成功后递增版号，并在提交后刷新脱敏副本、开放供稿查询。
    """
    doc = _get_document(conn, doc_id)
    if revision != doc["revision"]:
        raise StaleRevisionError(
            f"版号已过期：所见版号 {revision}，当前版号 {doc['revision']}",
            doc["revision"])
    if not ranges:
        raise ValidationError("缺少遮盖区间")

    first_registration = db.registration_count(conn, doc_id) == 0
    pieces = db.load_pieces(conn, doc_id)
    total = engine.total_length(pieces)

    orig_spans: list[tuple[int, int]] = []
    ins_spans: dict[int, list[tuple[int, int]]] = {}
    for s, e in ranges:
        if not (0 <= s < e):
            raise ValidationError(f"遮盖区间 [{s}, {e}) 必须非空且起点不大于终点")
        if e > total:
            raise ValidationError(f"区间 [{s}, {e}) 超出当前版长度 {total}")
        spans, _ = engine.range_to_source(pieces, s, e)
        orig_spans.extend((a, b) for src, a, b in spans if src is None)
        for src, a, b in spans:
            if src is not None:
                # 命中某笔勘误写入的文字：登记在该笔写入文本的坐标上。
                # 撤回时据此判定“整段还原文字也按人工登记遮盖处理”。
                ins_spans.setdefault(src, []).append((a, b))

    if orig_spans:
        db.insert_marks(conn, doc_id, "manual", "orig", None, orig_spans)
    for src, group in ins_spans.items():
        db.insert_marks(conn, doc_id, "manual", "ins", src, group)

    new_revision = _bump_revision(conn, doc_id)
    for s, e in ranges:
        db.record_registration(conn, doc_id, new_revision, s, e)

    # 首次登记成功即开放供稿：在同一事务内建立脱敏副本，提交后即可查到。
    # 副本保存失败不影响登记本身生效（正文、遮盖与版号照常提交），此时
    # 保留上一份副本，供稿查询继续供出它。
    saved: bool | None = None
    if first_registration:
        try:
            payload = _build_copy(conn, doc_id)
            db.save_copy(conn, doc_id, payload["revision"], payload["text"],
                         payload["entities"], payload["redactions"])
            saved = True
        except Exception:
            log.exception("首次登记后保存文档 %s 的脱敏副本失败，保留上一份副本", doc_id)
            saved = False

    orig_marks, ins_marks = db.load_marks(conn, doc_id)
    new_pieces = db.load_pieces(conn, doc_id)
    runs = engine.redacted_runs(new_pieces, orig_marks, ins_marks)
    return {
        "document_id": doc_id,
        "revision": new_revision,
        "start": ranges[0][0],
        "end": ranges[0][1],
        "ranges": [{"start": s, "end": e} for s, e in ranges],
        "redaction_runs": len(runs),
        "saved": saved,
    }


def list_redactions(conn: sqlite3.Connection, doc_id: int) -> dict:
    """当前版遮盖状况：登记流水与投影到现稿坐标的连续遮盖段。"""
    doc = _get_document(conn, doc_id)
    pieces = db.load_pieces(conn, doc_id)
    orig_marks, ins_marks = db.load_marks(conn, doc_id)
    runs = engine.redacted_runs(pieces, orig_marks, ins_marks)
    return {
        "document_id": doc_id,
        "revision": doc["revision"],
        "redactions": [{"start": a, "end": b} for a, b in runs],
        "registrations": [
            {"revision": r["revision"], "start": r["start"], "end": r["end"],
             "created_at": r["created_at"]}
            for r in db.list_registrations(conn, doc_id)
        ],
    }


# ---------------------------------------------------------------- 供稿查询

def get_supply(conn: sqlite3.Connection, doc_id: int) -> dict:
    """按稿号取脱敏副本：同一版的脱敏正文、可随稿供出的标注与版号。

    只读取最近一次成功保存的副本；若保存失败则继续供出上次保存的版本。
    尚未有成功的遮盖登记（或尚无已保存副本）时拒绝。
    """
    _get_document(conn, doc_id)
    if not db.registration_count(conn, doc_id):
        raise NotPublishedError(f"文档 {doc_id} 尚未开放供稿")
    row = db.load_copy(conn, doc_id)
    if row is None:
        raise NotPublishedError(f"文档 {doc_id} 尚未开放供稿")
    entities = json.loads(row["entities"])
    supply_entities = [
        {
            "number": e["number"],
            "kind": e["kind"],
            "name": e["name"],
            "start": e["start"],
            "end": e["end"],
            "original_start": e.get("original_start", e["start"]),
            "original_end": e.get("original_end", e["end"]),
        }
        for e in entities
    ]
    return {
        "document_id": doc_id,
        "revision": row["revision"],
        "version": row["revision"],
        "text": row["text"],
        "redacted_text": row["text"],
        "entities": supply_entities,
        "annotations": supply_entities,
        "valid_entities": supply_entities,
        "redactions": json.loads(row["redactions"]),
    }


def publish_snapshot(doc_id: int) -> bool | None:
    """在状态提交后刷新脱敏副本。

    保存失败不应影响已经生效的正文/遮盖；此时保留上一份副本，记录日志。
    返回是否成功保存；该稿尚未开放供稿（尚无成功登记）时返回 None。
    """
    try:
        conn = db.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if not db.registration_count(conn, doc_id):
                conn.rollback()
                return None
            payload = _build_copy(conn, doc_id)
            db.save_copy(conn, doc_id, payload["revision"], payload["text"],
                         payload["entities"], payload["redactions"])
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    except Exception:
        log.exception("保存文档 %s 的脱敏副本失败，继续供出上次保存的版本", doc_id)
        return False


def _build_copy(conn: sqlite3.Connection, doc_id: int) -> dict:
    """由当前版正文、遮盖与有效标注构建脱敏副本。"""
    doc = _get_document(conn, doc_id)
    pieces = db.load_pieces(conn, doc_id)
    text = engine.render(pieces, doc["original_text"],
                         db.correction_texts(conn, doc_id))
    orig_marks, ins_marks = db.load_marks(conn, doc_id)
    runs = engine.redacted_runs(pieces, orig_marks, ins_marks)

    redacted = engine.render_redacted(text, runs)
    effects = _effects_map(conn, doc_id)

    out_entities = []
    for ent in _entities(conn, doc_id):
        if effects.get(ent["id"]):
            continue  # 待复核标注不随稿供出
        cs, ce = engine.current_range(pieces, ent["start"], ent["end"])
        if any(max(cs, a) < min(ce, b) for a, b in runs):
            continue  # 与遮盖段有交叠：不完全避开，不供出
        out_entities.append({
            "number": ent["number"],
            "kind": ent["kind"],
            "name": ent["name"],
            "start": engine.redacted_offset(cs, runs),
            "end": engine.redacted_offset(ce, runs),
            "original_start": ent["start"],
            "original_end": ent["end"],
        })

    redactions = []
    for a, b in runs:
        rs = engine.redacted_offset(a, runs)
        redactions.append({"start": rs, "end": rs + len(engine.PLACEHOLDER)})

    return {
        "revision": doc["revision"],
        "text": redacted,
        "entities": out_entities,
        "redactions": redactions,
    }


# ---------------------------------------------------------------- 查询

def get_version(conn: sqlite3.Connection, doc_id: int) -> dict:
    """从同一版返回正文、有效标注的当前字符区间及待复核标注。"""
    doc = _get_document(conn, doc_id)
    pieces = db.load_pieces(conn, doc_id)
    text = engine.render(pieces, doc["original_text"],
                         db.correction_texts(conn, doc_id))
    valid, pending = [], []
    for ent in _entities(conn, doc_id):
        item = _entity_view(pieces, ent, _effects_map(conn, doc_id))
        (pending if item["affecting_corrections"] else valid).append(item)
    return {
        "document_id": doc_id,
        "revision": doc["revision"],
        "text": text,
        "valid_entities": valid,
        "pending_entities": pending,
    }


def search_entities(conn: sqlite3.Connection, doc_id: int,
                    kind: str | None = None, q: str | None = None) -> list[dict]:
    """实体检索：按类型（人名/地名）和名称子串过滤，返回当前区间与状态。"""
    _get_document(conn, doc_id)
    pieces = db.load_pieces(conn, doc_id)
    effects = _effects_map(conn, doc_id)
    out = []
    for ent in _entities(conn, doc_id):
        if kind and ent["kind"] != kind:
            continue
        if q and q not in ent["name"]:
            continue
        out.append(_entity_view(pieces, ent, effects))
    return out


def list_corrections(conn: sqlite3.Connection, doc_id: int) -> list[dict]:
    _get_document(conn, doc_id)
    rows = conn.execute(
        "SELECT * FROM corrections WHERE document_id = ? ORDER BY number", (doc_id,)
    ).fetchall()
    conflicts = conn.execute(
        "SELECT correction_number, target_number FROM correction_conflicts"
        " WHERE document_id = ? ORDER BY correction_number, target_number",
        (doc_id,),
    ).fetchall()
    cmap: dict[int, list[int]] = {}
    for c in conflicts:
        cmap.setdefault(c["correction_number"], []).append(c["target_number"])
    return [
        {
            "number": r["number"],
            "kind": r["kind"],
            "text": r["text"],
            "range_start": r["range_start"],
            "range_end": r["range_end"],
            "deleted_text": r["deleted_text"],
            "status": r["status"],
            "touches_corrections": cmap.get(r["number"], []),
            "created_at": r["created_at"],
        }
        for r in rows
    ]


def list_documents(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        """
        SELECT d.id, d.revision, d.created_at,
               length(d.original_text) AS original_length,
               (SELECT COUNT(*) FROM entities e WHERE e.document_id = d.id) AS entity_count,
               (SELECT COUNT(*) FROM corrections c
                 WHERE c.document_id = d.id AND c.status = 'active') AS active_corrections,
               (SELECT COUNT(*) FROM redaction_registrations r
                 WHERE r.document_id = d.id) AS redaction_registrations
        FROM documents d ORDER BY d.id
        """
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- 内部

def _get_document(conn: sqlite3.Connection, doc_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
    if row is None:
        raise NotFoundError(f"文档不存在: {doc_id}")
    return row


def _entities(conn: sqlite3.Connection, doc_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        'SELECT id, number, kind, name, start, "end" FROM entities'
        " WHERE document_id = ? ORDER BY number",
        (doc_id,),
    ).fetchall()


def _effects_map(conn: sqlite3.Connection, doc_id: int) -> dict[int, list[int]]:
    rows = conn.execute(
        "SELECT entity_id, correction_number FROM entity_effects"
        " WHERE document_id = ? ORDER BY correction_number",
        (doc_id,),
    ).fetchall()
    out: dict[int, list[int]] = {}
    for r in rows:
        out.setdefault(r["entity_id"], []).append(r["correction_number"])
    return out


def _entity_view(pieces: list[dict], ent: sqlite3.Row,
                 effects: dict[int, list[int]]) -> dict:
    cs, ce = engine.current_range(pieces, ent["start"], ent["end"])
    affecting = effects.get(ent["id"], [])
    return {
        "number": ent["number"],
        "kind": ent["kind"],
        "name": ent["name"],
        "start": cs,
        "end": ce,
        "status": "pending_review" if affecting else "valid",
        "affecting_corrections": affecting,
        "original_start": ent["start"],
        "original_end": ent["end"],
    }


def _bump_revision(conn: sqlite3.Connection, doc_id: int) -> int:
    conn.execute("UPDATE documents SET revision = revision + 1 WHERE id = ?", (doc_id,))
    return conn.execute(
        "SELECT revision FROM documents WHERE id = ?", (doc_id,)).fetchone()["revision"]
