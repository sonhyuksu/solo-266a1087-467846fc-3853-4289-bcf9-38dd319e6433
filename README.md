# 口述史转录稿勘误供数 API

FastAPI + SQLite 实现的转录稿勘误版本管理服务。支持：导入正文与带编号的人名/
地名标注、按当前版应用勘误（左闭右开区间替换，含插入与删除）、按勘误号撤回
（带冲突检测）、标注待复核跟踪、实体检索、同一版本的一致性查询，以及**遮盖
登记与按稿号取脱敏副本**。

## 启动

```bash
docker compose up --build
# API 位于 http://localhost:8000 ，交互文档 http://localhost:8000/docs
```

SQLite 数据文件落在命名卷 `app_data`（容器内 `/data/app.db`）。

本地开发（无需 Docker）：

```bash
pip install -r requirements-dev.txt
DB_PATH=./app.db uvicorn app.main:app --reload
python3 -m pytest tests/          # 全部测试
python3 -m unittest discover -s tests -p 'test_engine.py'   # 仅引擎（零依赖）
```

## 核心概念

- **勘误**：把当前版的 `[start, end)` 左闭右开区间替换为 `text`。
  `start == end` 为纯插入，`text` 为空为纯删除，其余为替换。应用后返回
  文档内递增的**勘误号**。
- **撤回**：按勘误号撤回。若仍生效的后续勘误存在以下任一情况，撤回被拒绝，
  返回 `409` 与冲突勘误号列表，**现版保持不变**：
  1. 改删了该笔写入的文字；
  2. 在该笔写入的文字中插字；
  3. 该笔为纯删除时，在其留下的接缝上插字，或跨缝改删。
  
  否则只还原这一笔，其他勘误（包括更晚的）的成果原样保留。冲突勘误本身
  撤回后，原勘误即可撤回。
- **标注待复核**：勘误改删了某标注区间内的文字，或在其中插字，该标注即转为
  待复核；影响它的勘误全部撤回后自动恢复有效。落在标注边界上的插入不算。
- **版本查询**：正文、有效标注的当前字符区间、待复核标注在同一次读事务中
  返回，并附单调递增的 `revision`，保证三者来自同一版。
- **遮盖登记**：档案员提交所见版号与现稿中的非空左闭右开字符区间。版号与
  当前版不符即拒绝登记（`409`）。登记成功后版号递增，**首次登记成功后才开放
  该稿的供稿查询**。
- **脱敏副本**：每段连续遮盖文字用一个 `[隐去]` 替代。只有完全避开遮盖段的
  有效人/地名随稿供出，其字符区间按**脱敏正文**计算。查询返回同一版的脱敏
  正文、标注与版号；保存失败时继续供出上次保存的版本。

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/documents` | 导入正文与实体标注 |
| GET | `/documents` | 文档列表 |
| GET | `/documents/{doc}` | 版本查询：正文 + 有效标注区间 + 待复核标注 |
| POST | `/documents/{doc}/corrections` | 应用勘误，返回勘误号 |
| POST | `/documents/{doc}/corrections/{n}/retract` | 按号撤回（冲突 409） |
| GET | `/documents/{doc}/corrections` | 勘误流水（含状态与触及关系） |
| GET | `/documents/{doc}/entities?kind=&q=` | 实体检索（按人名/地名、名称子串） |
| GET | `/documents/{doc}/entities/{number}` | 单个实体 |
| POST | `/documents/{doc}/redactions` | 按所见版号登记遮盖（过期 409） |
| GET | `/documents/{doc}/redactions` | 当前遮盖段与登记流水 |
| GET | `/documents/{doc}/supply` | **供稿查询**：脱敏正文 + 标注 + 版号 || GET | `/documents/{doc}/redacted` | 供稿查询的同义入口 |


## 示例

```bash
# 1. 导入正文与标注（人名“张三”[0,2)，地名“北京市”[4,7)）
curl -X POST localhost:8000/documents -H 'Content-Type: application/json' -d '{
  "text": "张三住在北京市东城区。",
  "entities": [
    {"number": 1, "kind": "person", "name": "张三", "start": 0, "end": 2},
    {"number": 2, "kind": "place", "name": "北京市", "start": 4, "end": 7}
  ]}'
# => {"document_id": 1, "revision": 0, "entity_count": 2}

# 2. 应用勘误：把“京”改为“津”（触及地名标注）
curl -X POST localhost:8000/documents/1/corrections \
  -H 'Content-Type: application/json' \
  -d '{"start": 5, "end": 6, "text": "津"}'
# => {"correction_number": 1, "kind": "replace", "revision": 1}

# 3. 版本查询：正文已更新，地名标注转为待复核
curl localhost:8000/documents/1
# => {"text": "张三住在津市东城区。", ...,
#     "valid_entities": [{"number": 1, ...}],
#     "pending_entities": [{"number": 2, "affecting_corrections": [1], ...}]}

# 4. 撤回勘误 1：无冲突，只还原这一笔，标注恢复有效
curl -X POST localhost:8000/documents/1/corrections/1/retract
# => {"retracted": 1, "revision": 2}

# 5. 实体检索
curl 'localhost:8000/documents/1/entities?kind=place&q=北京'
```

冲突示例：勘误 1 插入 `XYZ`，勘误 2 改掉了其中的 `Y`，此时撤回勘误 1：

```bash
curl -X POST localhost:8000/documents/1/corrections/1/retract
# => 409 {"detail": "存在仍生效的冲突后续勘误，保留现版", "conflicts": [2]}
```

## 遮盖与供稿

```bash
# 6. 登记遮盖：所见版号 2，现稿 [7,10)（“东城区”里部分文字）
curl -X POST localhost:8000/documents/1/redactions \
  -H 'Content-Type: application/json' \
  -d '{"revision": 2, "start": 7, "end": 9}'
# => {"document_id": 1, "revision": 3, "start": 7, "end": 9,
#     "ranges": [{"start": 7, "end": 9}], "redaction_runs": 1, "saved": true}

# 版号过期则拒绝，现版不变
curl -X POST localhost:8000/documents/1/redactions \
  -H 'Content-Type: application/json' -d '{"revision": 2, "start": 0, "end": 1}'
# => 409 {"detail": "版号已过期…", "revision": 3, "current_revision": 3}

# 7. 供稿查询：脱敏正文 + 完全避开遮盖的标注（区间按脱敏正文计）+ 同一版版号
curl localhost:8000/documents/1/supply
# => {"document_id": 1, "revision": 3,
#     "text": "张三住在北京市[隐去]区。",
#     "entities": [{"number": 1, "kind": "person", "name": "张三",
#                   "start": 0, "end": 2, ...}],
#     "redactions": [{"start": 7, "end": 11}]}
```

一次登记多段时可用 `ranges: [{"start":…, "end":…}, …]`。稿号未做过任何成功
登记时，供稿查询返回 `404`。

遮盖联动的规则：

- **替换删到遮盖文字，或在两个遮盖字之间插字**：本次新增的字全部遮盖。
  落在遮盖段边界上的插入不触发。
- **撤回**：该笔勘误触发的自动遮盖撤销；被还原的字恢复原有遮盖。
- **人工登记遮盖了某笔勘误写入的任一字**：该笔撤回时，整段还原文字也按
  人工登记遮盖处理。
- 登记、勘误与撤回成功时，正文和遮盖与递增后的版号一并生效；每次成功写
  操作都会尝试刷新脱敏副本，刷新失败只记日志，供稿查询继续供出上次保存
  的版本（响应中以 `saved: false` 提示）。

## 实现要点

当前版正文用**片段表**表示：每个片段引用原文的一段、某笔勘误写入文本的一
段，或纯删除勘误留下的零长**接缝**标记。应用勘误时在片段表上切分/替换，
并记录本笔删掉的片段（供撤回还原）与触及的更早勘误（供冲突检测）。冲突
规则保证：一笔勘误可撤回时，它写入的片段必然完整连续、接缝必然在位，因此
撤回是精确的整体还原，不影响其他勘误的成果。标注区间按原文坐标存储，查询
时经片段表映射到当前版坐标。

遮盖登记同样锚定在**源坐标**上——原文区间，或“某勘误号 + 该笔写入文本的
区间”。因此勘误和撤回只需增删片段，遮盖会随片段表投影自动跟随；撤回后被
还原的文字也自然恢复原有遮盖。脱敏副本由当前版正文与遮盖段投影生成，保存
在 `redaction_copies` 表，供稿查询只读这份快照。

```
app/
  engine.py   # 片段表核心算法 + 遮盖投影/脱敏（纯 Python，零依赖）
  db.py       # SQLite 模式与存取（含遮盖登记与脱敏副本）
  service.py  # 业务操作（导入/勘误/撤回/查询/检索/遮盖/供稿）
  main.py     # FastAPI 路由与事务
tests/
  test_engine.py     # 引擎单元测试（标准库即可运行）
  test_api.py        # API 集成测试
  test_redaction.py  # 遮盖登记与脱敏供稿测试
```
