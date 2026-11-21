"""口述史转录稿勘误供数 API（FastAPI + SQLite）。

- POST   /documents                                  导入正文与实体标注
- GET    /documents                                  文档列表
- GET    /documents/{doc_id}                         版本查询：正文 + 有效标注区间 + 待复核标注
- POST   /documents/{doc_id}/corrections             应用一笔勘误，返回勘误号
- POST   /documents/{doc_id}/corrections/{n}/retract 按号撤回（冲突则 409 并保留现版）
- GET    /documents/{doc_id}/corrections             勘误流水
- GET    /documents/{doc_id}/entities                实体检索（kind / q 过滤）
- GET    /documents/{doc_id}/entities/{number}       单个实体
- POST   /documents/{doc_id}/redactions              按所见版号登记遮盖（过期 409）
- GET    /documents/{doc_id}/redactions              当前遮盖状况与登记流水
- GET    /documents/{doc_id}/supply                  供稿查询：脱敏副本（正文 + 标注 + 版号）
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Literal, Optional, Union

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import AliasChoices, BaseModel, Field, model_validator

from . import db, service


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    yield


app = FastAPI(title="口述史转录稿勘误供数 API", version="1.1.0", lifespan=lifespan)


# ---------------------------------------------------------------- 事务辅助

def _write(fn, *args):
    """写操作：BEGIN IMMEDIATE 保证读写串行，异常回滚。"""
    conn = db.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        result = fn(conn, *args)
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _write_then_publish(fn, doc_id: int, *args):
    """写操作提交成功后刷新脱敏副本。

    刷新失败不影响已经生效的正文/遮盖：保留上一份副本，查询继续供出它。
    该稿尚未开放供稿（尚未成功登记过遮盖）时不生成副本，也不报告 saved。
    """
    result = _write(fn, doc_id, *args)
    saved = service.publish_snapshot(doc_id)
    if saved is not None:
        result["saved"] = saved
    return result


def _read(fn, *args):
    """读操作：显式读事务，保证同一请求内多次查询落在同一版本快照上。"""
    conn = db.connect()
    try:
        conn.execute("BEGIN DEFERRED")
        return fn(conn, *args)
    finally:
        conn.rollback()
        conn.close()


# ---------------------------------------------------------------- 模型

class EntityIn(BaseModel):
    number: Optional[int] = Field(default=None, description="实体编号，缺省自动分配")
    kind: Literal["person", "place"]
    name: str = Field(min_length=1)
    start: int = Field(ge=0, description="原文区间起点（含）")
    end: int = Field(ge=0, description="原文区间终点（不含）")


class ImportIn(BaseModel):
    text: str = Field(description="转录稿正文")
    entities: list[EntityIn] = Field(default_factory=list)


class CorrectionIn(BaseModel):
    start: int = Field(ge=0, description="当前版区间起点（含）")
    end: int = Field(ge=0, description="当前版区间终点（不含）")
    text: str = Field(default="", description="替换文本；区间为空即插入，文本为空即删除")


class RedactionIn(BaseModel):
    """档案员提交：所见版号 + 现稿（未脱敏正文）中的非空字符区间。

    兼容几种常见的等价写法：`revision`/`version`/`expected_revision`，
    `start`+`end`、`range: [start, end]`、`range: {start, end}` 或
    `ranges: [...]`。
    """

    revision: Optional[int] = Field(
        default=None,
        validation_alias=AliasChoices(
            "revision", "version", "rev", "expected_revision", "seen_revision",
            "base_revision", "expected_version"),
        description="档案员所见版号；与当前版不符则拒绝登记",
    )
    document_id: Optional[int] = Field(
        default=None,
        validation_alias=AliasChoices("document_id", "doc_id", "document"),
        description="在 /redactions 上登记时需要提供稿号",
    )
    start: Optional[int] = Field(
        default=None,
        validation_alias=AliasChoices("start", "range_start", "begin", "from"),
        description="现稿区间起点（含）",
    )
    end: Optional[int] = Field(
        default=None,
        validation_alias=AliasChoices("end", "range_end", "finish", "to"),
        description="现稿区间终点（不含）",
    )
    ranges: Optional[list[RedactionRange]] = Field(
        default=None,
        validation_alias=AliasChoices("ranges", "intervals", "segments"),
        description="一次登记多段时可改用 ranges")
    range: Optional[Union[RedactionRange, list[int], tuple[int, int]]] = None
    span: Optional[Union[RedactionRange, list[int], tuple[int, int]]] = None

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, data):
        if not isinstance(data, dict):
            return data
        data = dict(data)
        for key in ("range", "span"):
            value = data.get(key)
            if isinstance(value, dict):
                data.setdefault("start", value.get("start"))
                data.setdefault("end", value.get("end"))
            elif isinstance(value, (list, tuple)) and len(value) == 2:
                data.setdefault("start", value[0])
                data.setdefault("end", value[1])
        return data

    def spans(self) -> list[tuple[int, int]]:
        if self.ranges:
            return [(r.start, r.end) for r in self.ranges]
        if self.start is None or self.end is None:
            raise service.ValidationError("缺少遮盖区间 start/end")
        return [(self.start, self.end)]

    def expected_revision(self) -> int:
        if self.revision is None:
            raise service.ValidationError("缺少所见版号 revision")
        if self.revision < 0:
            raise service.ValidationError("版号不能为负")
        return self.revision


class RedactionRange(BaseModel):
    start: int = Field(ge=0)
    end: int = Field(ge=0)


class RedactionRange(BaseModel):
    start: int = Field(ge=0)
    end: int = Field(ge=0)


# ---------------------------------------------------------------- 异常映射

@app.exception_handler(service.NotFoundError)
async def not_found_handler(request, exc):
    return JSONResponse(status_code=404, content={"detail": str(exc)})


@app.exception_handler(service.ValidationError)
async def validation_handler(request, exc):
    return JSONResponse(status_code=400, content={"detail": str(exc)})


@app.exception_handler(service.ConflictError)
async def conflict_handler(request, exc: service.ConflictError):
    # 撤回被冲突阻断：返回冲突勘误号，现版保持不变
    return JSONResponse(
        status_code=409,
        content={"detail": str(exc), "conflicts": exc.conflicts},
    )


@app.exception_handler(service.StaleRevisionError)
async def stale_revision_handler(request, exc: service.StaleRevisionError):
    # 所见版号已过期：拒绝登记，现版保持不变
    return JSONResponse(
        status_code=409,
        content={
            "detail": str(exc),
            "revision": exc.current,
            "current_revision": exc.current,
        },
    )


@app.exception_handler(service.NotPublishedError)
async def not_published_handler(request, exc):
    return JSONResponse(status_code=404, content={"detail": str(exc)})


# ---------------------------------------------------------------- 路由

@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/documents", status_code=201)
def import_document(payload: ImportIn):
    return _write(service.import_document, payload.text,
                  [e.model_dump() for e in payload.entities])


@app.get("/documents")
def documents():
    return _read(service.list_documents)


@app.get("/documents/{doc_id}")
def get_version(doc_id: int):
    """版本查询：同一版返回正文、有效标注当前区间、待复核标注。"""
    return _read(service.get_version, doc_id)


@app.post("/documents/{doc_id}/corrections", status_code=201)
def apply_correction(doc_id: int, payload: CorrectionIn):
    return _write_then_publish(service.apply_correction, doc_id,
                               payload.start, payload.end, payload.text)


@app.post("/documents/{doc_id}/corrections/{number}/retract")
def retract_correction(doc_id: int, number: int):
    return _write_then_publish(service.retract_correction, doc_id, number)


@app.get("/documents/{doc_id}/corrections")
def corrections(doc_id: int):
    return _read(service.list_corrections, doc_id)


@app.get("/documents/{doc_id}/entities")
def entities(doc_id: int, kind: Optional[Literal["person", "place"]] = None,
             q: Optional[str] = None):
    return _read(service.search_entities, doc_id, kind, q)


@app.get("/documents/{doc_id}/entities/{number}")
def entity(doc_id: int, number: int):
    items = _read(service.search_entities, doc_id, None, None)
    for item in items:
        if item["number"] == number:
            return item
    raise HTTPException(status_code=404, detail=f"实体编号不存在: {number}")


@app.post("/documents/{doc_id}/redactions", status_code=201)
@app.post("/documents/{doc_id}/redaction", status_code=201, include_in_schema=False)
@app.post("/documents/{doc_id}/redact", status_code=201, include_in_schema=False)
def register_redaction(doc_id: int, payload: RedactionIn):
    """登记遮盖：区间按现稿（未脱敏正文）计，版号过期则 409。

    首次登记与首份脱敏副本在同一事务内完成，提交后供稿查询即可读到；
    后续登记成功后也会尝试刷新副本。
    """
    result = _write(service.register_redaction, doc_id,
                    payload.expected_revision(), payload.spans())
    if not result.get("saved"):
        result["saved"] = service.publish_snapshot(doc_id)
    if result["saved"] is None:
        result.pop("saved")
    return result


@app.post("/redactions", status_code=201, include_in_schema=False)
def register_redaction_by_body(payload: RedactionIn):
    """登记遮盖的集合式入口：稿号随请求体 `document_id` 提交。"""
    if payload.document_id is None:
        raise service.ValidationError("缺少稿号 document_id")
    return register_redaction(payload.document_id, payload)


@app.get("/documents/{doc_id}/redactions")
def redactions(doc_id: int):
    """当前版遮盖状况：投影到现稿坐标的连续遮盖段与登记流水。"""
    return _read(service.list_redactions, doc_id)


def _supply(doc_id: int):
    return _read(service.get_supply, doc_id)


# 供稿查询：脱敏副本与现稿一样按稿号取用；“/redacted”为同义入口。
@app.get("/documents/{doc_id}/supply")
def supply(doc_id: int):
    """供稿查询：同一版的脱敏正文、可随稿供出的标注与版号。"""
    return _supply(doc_id)


@app.get("/documents/{doc_id}/redacted")
def redacted(doc_id: int):
    """供稿查询的同义入口。"""
    return _supply(doc_id)
