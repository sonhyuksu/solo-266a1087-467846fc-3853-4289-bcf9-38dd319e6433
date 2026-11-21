"""SQLite 存储层（仅标准库）。

每份转录稿（document）独立维护：原文、实体标注、勘误流水、片段表、
标注受影响关系。勘误号在文档内从 1 开始递增，撤回后号码保留、状态置为
retracted，不复用。
"""

from __future__ import annotations

import json
import os
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    original_text TEXT NOT NULL,
    revision      INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS entities (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id INTEGER NOT NULL REFERENCES documents(id),
    number      INTEGER NOT NULL,
    kind        TEXT NOT NULL CHECK (kind IN ('person', 'place')),
    name        TEXT NOT NULL,
    start       INTEGER NOT NULL,
    "end"       INTEGER NOT NULL,
    UNIQUE (document_id, number)
);
CREATE TABLE IF NOT EXISTS corrections (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id    INTEGER NOT NULL REFERENCES documents(id),
    number         INTEGER NOT NULL,
    kind           TEXT NOT NULL CHECK (kind IN ('insert', 'delete', 'replace')),
    text           TEXT NOT NULL,            -- 本笔写入的文本（纯删除为空串）
    range_start    INTEGER NOT NULL,         -- 应用时在当期版本上的区间（审计用）
    range_end      INTEGER NOT NULL,
    deleted_text   TEXT NOT NULL DEFAULT '', -- 本笔删掉的文本（审计用）
    deleted_pieces TEXT NOT NULL,            -- JSON，撤回时据此还原
    status         TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'retracted')),
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (document_id, number)
);
CREATE TABLE IF NOT EXISTS correction_conflicts (
    document_id       INTEGER NOT NULL,
    correction_number INTEGER NOT NULL,  -- 后发生的勘误
    target_number     INTEGER NOT NULL,  -- 被它触及的更早勘误
    PRIMARY KEY (document_id, correction_number, target_number)
);
CREATE TABLE IF NOT EXISTS pieces (
    document_id INTEGER NOT NULL,
    seq         INTEGER NOT NULL,
    kind        TEXT NOT NULL CHECK (kind IN ('orig', 'ins', 'seam')),
    src         INTEGER,                   -- ins/seam 对应的勘误号
    a           INTEGER NOT NULL,
    b           INTEGER NOT NULL,
    PRIMARY KEY (document_id, seq)
);
CREATE TABLE IF NOT EXISTS entity_effects (
    document_id       INTEGER NOT NULL,
    entity_id         INTEGER NOT NULL,
    correction_number INTEGER NOT NULL,  -- 影响该标注的仍生效勘误
    PRIMARY KEY (document_id, entity_id, correction_number)
);
CREATE TABLE IF NOT EXISTS redaction_marks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id INTEGER NOT NULL REFERENCES documents(id),
    origin      TEXT NOT NULL CHECK (origin IN ('manual', 'auto')),
    target      TEXT NOT NULL CHECK (target IN ('orig', 'ins')),
    src         INTEGER,                   -- target = 'ins' 时为勘误号
    a           INTEGER NOT NULL,          -- 源文本坐标（原文或该勘误写入文本）
    b           INTEGER NOT NULL,
    created_by  INTEGER,                   -- origin = 'auto' 时为触发自动遮盖的勘误号
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_redaction_marks_document
    ON redaction_marks (document_id, target, src);
CREATE TABLE IF NOT EXISTS redaction_registrations (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id INTEGER NOT NULL REFERENCES documents(id),
    revision    INTEGER NOT NULL,          -- 登记生效后的版号
    start       INTEGER NOT NULL,           -- 所见的现稿区间（脱敏前）
    "end"       INTEGER NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS redaction_copies (
    document_id INTEGER PRIMARY KEY REFERENCES documents(id),
    revision    INTEGER NOT NULL,
    text        TEXT NOT NULL,             -- 已保存的脱敏正文
    entities    TEXT NOT NULL,             -- JSON，脱敏坐标下的有效标注
    redactions  TEXT NOT NULL DEFAULT '[]',-- JSON，脱敏正文中的遮盖段
    saved_at    TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def db_path() -> str:
    return os.environ.get("DB_PATH", "app.db")


def init_db() -> None:
    path = db_path()
    if path != ":memory:":
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
    conn = connect()
    conn.executescript(SCHEMA)
    conn.commit()
    conn.close()


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(db_path(), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    if db_path() != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    return conn


# ---- 片段表 ----

def load_pieces(conn: sqlite3.Connection, doc_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT kind, src, a, b FROM pieces WHERE document_id = ? ORDER BY seq",
        (doc_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def save_pieces(conn: sqlite3.Connection, doc_id: int, pieces: list[dict]) -> None:
    conn.execute("DELETE FROM pieces WHERE document_id = ?", (doc_id,))
    conn.executemany(
        "INSERT INTO pieces (document_id, seq, kind, src, a, b) VALUES (?, ?, ?, ?, ?, ?)",
        [(doc_id, i, p["kind"], p["src"], p["a"], p["b"]) for i, p in enumerate(pieces)],
    )


# ---- 勘误 ----

def correction_texts(conn: sqlite3.Connection, doc_id: int) -> dict[int, str]:
    rows = conn.execute(
        "SELECT number, text FROM corrections WHERE document_id = ?", (doc_id,)
    ).fetchall()
    return {r["number"]: r["text"] for r in rows}


def next_correction_number(conn: sqlite3.Connection, doc_id: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(number), 0) + 1 AS n FROM corrections WHERE document_id = ?",
        (doc_id,),
    ).fetchone()
    return row["n"]


def active_conflicts_against(conn: sqlite3.Connection, doc_id: int, number: int) -> list[int]:
    """仍生效、且与编号 number 的勘误冲突的后续勘误号。"""
    rows = conn.execute(
        """
        SELECT cc.correction_number AS n
        FROM correction_conflicts cc
        JOIN corrections c
          ON c.document_id = cc.document_id AND c.number = cc.correction_number
        WHERE cc.document_id = ? AND cc.target_number = ? AND c.status = 'active'
        ORDER BY cc.correction_number
        """,
        (doc_id, number),
    ).fetchall()
    return [r["n"] for r in rows]


# ---- 遮盖 ----

def load_marks(conn: sqlite3.Connection, doc_id: int
               ) -> tuple[list[tuple[int, int]], dict[int, list[tuple[int, int]]]]:
    """读取遮盖登记，返回 (原文坐标区间, 勘误号 -> 写入文本坐标区间)。"""
    rows = conn.execute(
        "SELECT origin, target, src, a, b FROM redaction_marks"
        " WHERE document_id = ? ORDER BY id",
        (doc_id,),
    ).fetchall()
    orig: list[tuple[int, int]] = []
    ins: dict[int, list[tuple[int, int]]] = {}
    for r in rows:
        if r["target"] == "orig":
            orig.append((r["a"], r["b"]))
        else:
            ins.setdefault(r["src"], []).append((r["a"], r["b"]))
    return orig, ins


def insert_marks(conn: sqlite3.Connection, doc_id: int, origin: str,
                 target: str, src: int | None,
                 spans: list[tuple[int, int]], created_by: int | None = None) -> None:
    conn.executemany(
        "INSERT INTO redaction_marks"
        " (document_id, origin, target, src, a, b, created_by)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        [(doc_id, origin, target, src, a, b, created_by) for a, b in spans],
    )


def drop_marks(conn: sqlite3.Connection, doc_id: int, target: str,
               src: int | None) -> None:
    """撤销锚定到某笔勘误写入文本上的全部遮盖（该笔已撤回，文字不复存在）。"""
    conn.execute(
        "DELETE FROM redaction_marks WHERE document_id = ?"
        " AND target = ? AND src IS ?",
        (doc_id, target, src),
    )


def has_marks(conn: sqlite3.Connection, doc_id: int, target: str, src: int | None,
              origin: str | None = None) -> bool:
    sql = ("SELECT 1 FROM redaction_marks WHERE document_id = ?"
           " AND target = ? AND src IS ?")
    args: list = [doc_id, target, src]
    if origin is not None:
        sql += " AND origin = ?"
        args.append(origin)
    return conn.execute(sql + " LIMIT 1", args).fetchone() is not None


# ---- 登记流水 ----

def record_registration(conn: sqlite3.Connection, doc_id: int, revision: int,
                        s: int, e: int) -> None:
    conn.execute(
        'INSERT INTO redaction_registrations (document_id, revision, start, "end")'
        " VALUES (?, ?, ?, ?)",
        (doc_id, revision, s, e),
    )


def list_registrations(conn: sqlite3.Connection, doc_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        'SELECT revision, start, "end", created_at FROM redaction_registrations'
        " WHERE document_id = ? ORDER BY id",
        (doc_id,),
    ).fetchall()


def registration_count(conn: sqlite3.Connection, doc_id: int) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM redaction_registrations WHERE document_id = ?",
        (doc_id,),
    ).fetchone()
    return row["n"]


# ---- 脱敏副本 ----

def load_copy(conn: sqlite3.Connection, doc_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT revision, text, entities, redactions FROM redaction_copies"
        " WHERE document_id = ?",
        (doc_id,),
    ).fetchone()


def save_copy(conn: sqlite3.Connection, doc_id: int, revision: int,
              text: str, entities: list[dict],
              redactions: list[dict]) -> None:
    # 并发刷新时只允许前进：绝不用较旧的快照覆盖较新的副本。
    conn.execute(
        "INSERT INTO redaction_copies"
        " (document_id, revision, text, entities, redactions)"
        " VALUES (?, ?, ?, ?, ?)"
        " ON CONFLICT(document_id) DO UPDATE SET"
        " revision = excluded.revision, text = excluded.text,"
        " entities = excluded.entities, redactions = excluded.redactions,"
        " saved_at = datetime('now')"
        " WHERE excluded.revision >= redaction_copies.revision",
        (doc_id, revision, text, json.dumps(entities, ensure_ascii=False),
         json.dumps(redactions, ensure_ascii=False)),
    )


# ---- JSON 序列化 ----

def dumps_pieces(pieces: list[dict]) -> str:
    return json.dumps(pieces, ensure_ascii=False)


def loads_pieces(payload: str) -> list[dict]:
    return json.loads(payload)
