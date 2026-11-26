"""把渲染好的测试步骤推送到 Codebeamer。

链路：.robot -> render.RenderCase -> 本模块 -> CB REST v3

安全边界（每一条都对应一次真实事故）：
  * 默认 dry-run，只读不写；--apply 才发写请求。
  * 只写 code-owned 字段，需求追溯 / 优先级 / 评审状态 / 状态机一律不碰。
  * 新建一律 Draft，永不自动 release。
  * 单条失败不中断整批，错误逐条留档；退出码区分「全成功 / 部分失败」。
  * 单次新建量超阈值直接中止（防止误把整个仓库当新用例灌进去）。
  * 永不删除。代码里消失的用例只报告，状态变更交给人。
  * 409 版本冲突不重试：那是「有人在工具里改过」的信号，重试就是覆盖。
"""
from __future__ import annotations

import hashlib
import html
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .cb_client import CBError, CodebeamerClient
from .cb_schema import READONLY_LOGICAL, TrackerSchema
from .render import RenderCase
from .sync import Delta, SyncReport

MARKER_RE = re.compile(r"<!--\s*r2cb:(\{.*?\})\s*-->", re.S)

# 载荷形状的版本号。改写入结构时必须 +1，否则指纹不变、老条目永远不会被重写。
#   v1 = steps 是一段 HTML 表格字符串
#   v2 = steps 是 TableField 的行数组
RENDER_VERSION = 2

# TableField 的写入形状。CB 文档只说「table 用简单的 FieldValue 数组」，但装这个
# 数组的属性名在 value / values 之间随版本摇摆过。与其赌一个，不如按顺序试，
# 第一个不返回 400 的即为真，并缓存进 cb_schema.json 下次直接用。
TABLE_SHAPES = ("value_nested", "values_nested")


# --------------------------------------------------------------------------- 指纹
def content_hash(case: RenderCase) -> str:
    payload = {
        "v": RENDER_VERSION,
        "tcid": case.tcid,
        "title": case.title,
        "steps": [[s.action, s.expected] for s in case.steps],
        "preconditions": [case.setup] if case.setup else [],
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def marker(h: str, case: RenderCase, commit: str = "") -> str:
    meta = {"hash": h, "src": f"{case.path}:{case.line}"}
    if commit:
        meta["commit"] = commit[:8]
    return "<!-- r2cb:" + json.dumps(meta, ensure_ascii=False) + " -->"


def parse_marker(description: str) -> dict:
    m = MARKER_RE.search(description or "")
    if not m:
        return {}
    try:
        return json.loads(m.group(1))
    except json.JSONDecodeError:
        return {}


# --------------------------------------------------------------------------- 载荷
def wiki_cell(text: str) -> str:
    """单元格是单行 Wiki 文本：折叠换行与多余空白，别把表格撑成多行。

    刻意不做 HTML 转义 —— 关键字里出现 &lt; / &amp; 的概率远低于正常的断言文本，
    而 WikiTextField 会渲染行内标记，转义反而让操作步骤变成一串实体。
    """
    return " ".join((text or "").split())


# 字段类型 -> 值模型。customFields 里的 "type" 必须写**值模型**，不是字段类型：
#   {"type": "WikiTextField"}   错，CB 会说无法识别该 FieldValue
#   {"type": "WikiTextFieldValue"} 对
# 表字段同理，必须是 TableFieldValue 而不是 TableField。
VALUE_MODEL = {
    "WikiTextField": "WikiTextFieldValue",
    "TextField": "TextFieldValue",
    "BoolField": "BoolFieldValue",
    "IntegerField": "IntegerFieldValue",
    "DecimalField": "DecimalFieldValue",
    "DateField": "DateFieldValue",
    "DurationField": "DurationFieldValue",
    "UrlField": "UrlFieldValue",
    "TableField": "TableFieldValue",
    "OptionChoiceField": "ChoiceFieldValue",
    "FieldReference": "FieldReference",
    "UserField": "UserFieldValue",
}

# 这些类型的值不是「一段文本」，塞字符串只会 400
NON_TEXT_MODELS = {"FieldReference", "ChoiceFieldValue", "UserFieldValue"}


def value_model_of(meta) -> str:
    if meta is None:
        return ""
    if getattr(meta, "value_model", ""):
        return meta.value_model
    return VALUE_MODEL.get(getattr(meta, "type", "") or "", "")


def _cell(col, value) -> dict:
    """一个单元格 = 一个 FieldValue。type 用值模型，缺了或写错都会 400。"""
    vm = col.value_model or VALUE_MODEL.get(col.type or "", "WikiTextFieldValue")
    return {"fieldId": col.id, "name": col.name, "type": vm, "value": value}


def step_rows(case: RenderCase, schema: TrackerSchema) -> List[List[dict]]:
    """把渲染好的步骤铺成表的行。行内顺序必须与 schema 里列的顺序无关 —— CB 按
    fieldId 认列，但保持 action→expected→critical 的自然顺序更好读。"""
    cols = schema.step_columns()
    action = cols.get("action")
    if not action:
        raise ValueError("steps 是表字段但没有 Action 列，无法写入")
    rows: List[List[dict]] = []
    for s in case.steps:
        row = [_cell(action, wiki_cell(s.action))]
        if cols.get("expected"):
            row.append(_cell(cols["expected"], wiki_cell(s.expected or "（待补写）")))
        if cols.get("critical"):
            # 关键步骤标记是人的判断，生成器不猜，一律 False
            row.append(_cell(cols["critical"], False))
        rows.append(row)
    return rows


def table_field_value(schema: TrackerSchema, rows: List[List[dict]],
                      shape: str = TABLE_SHAPES[0]) -> dict:
    f = schema.steps_field()
    key = "values" if shape.startswith("values") else "value"
    vm = f.value_model or VALUE_MODEL.get(f.type or "", "TableFieldValue")
    return {"fieldId": f.id, "name": f.name, "type": vm, key: rows}


def steps_table_html(case: RenderCase, with_expected: bool = True) -> str:
    head = ("<tr><th>#</th><th>操作</th><th>预期结果</th></tr>" if with_expected
            else "<tr><th>#</th><th>操作</th></tr>")
    rows = []
    for s in case.steps:
        if with_expected:
            rows.append(f"<tr><td>{s.no}</td><td>{html.escape(s.action)}</td>"
                        f"<td>{html.escape(s.expected or '（待补写）')}</td></tr>")
        else:
            rows.append(f"<tr><td>{s.no}</td><td>{html.escape(s.action)}</td></tr>")
    return f"<table border='1'>{head}{''.join(rows)}</table>"


def description_html(case: RenderCase, with_table: bool = True) -> str:
    return case.doc or ""
    # parts = [f"<p>{html.escape(case.title)}</p>"]
    # if case.setup:
    #     parts.append(f"<p><b>前置条件</b><br/>{html.escape(case.setup)}</p>")
    # if with_table:
    #     parts.append("<p><b>测试步骤</b></p>" + steps_table_html(case))
    # if case.teardown:
    #     parts.append(f"<p><b>清理</b><br/>{html.escape(case.teardown)}</p>")
    # return "".join(parts)


def expected_text(case: RenderCase) -> str:
    vals = [f"{s.no}. {s.expected}" for s in case.steps if s.expected]
    return "\n".join(vals)


def build_payload(case: RenderCase, schema: TrackerSchema, commit: str = "",
                  include_status: bool = True,
                  table_shape: Optional[str] = None,
                  inline_table: bool = True,
                  new_status: str = "",
                  dropped: Optional[set] = None) -> dict:
    """只组装 code-owned 字段。tool-owned 字段一个都不出现，这是硬规则。

    steps：schema 里是 TableField 就写行数组（table_shape=None 表示这张表由调用方
    用专用端点单独写，载荷里先不带）；不是表字段就退回 v1 的 HTML 字符串，
    兼容还没改成表字段的 tracker。
    """
    h = content_hash(case)
    is_table = schema.steps_is_table()
    as_table = is_table and inline_table          # 三态：内联写 / 留给专用端点 / 退化成 HTML
    if as_table and table_shape is None and schema.table_shape:
        # 已经探明过形状就不必再试错
        table_shape = schema.table_shape
    src = f"{case.path}:{case.line}"
    cf: List[dict] = []

    def put(logical: str, value) -> None:
        if value in (None, "", []):
            return
        fid = schema.id_of(logical)
        if not fid:
            return
        meta = schema.meta_of(logical)
        vm = value_model_of(meta)
        if vm in NON_TEXT_MODELS:
            # 引用 / 选项 / 人员字段：值是对象引用，塞字符串必 400。
            # 这些字段本来也该由人维护，生成器不该碰。
            if dropped is not None:
                dropped.add(f"{logical}({vm})")
            return
        item = {"fieldId": fid}
        if meta and meta.name:
            item["name"] = meta.name
        if vm:
            item["type"] = vm
        item["value"] = value
        cf.append(item)

    # name 由 body 的顶层字段写入（CustomField 3 = Summary），不再重复塞 customFields：
    # 重复事小，撞上只读校验就整条 400。
    put("category", getattr(case, "category", ""))
    put("preconditions", case.setup)
    put("cleanup", case.teardown)
    if is_table:
        if as_table and table_shape:
            cf.append(table_field_value(schema, step_rows(case, schema), table_shape))
        # inline_table=False：这张表由专用端点写，载荷里先空着
    else:
        put("steps", steps_table_html(case))
    put("tcid", case.tcid)
    # 步骤进了表字段，description 里就不该再贴一份 —— 两份迟早不一致
    put("description", description_html(case, with_table=not schema.steps_is_table()))
    put("content_hash", h)

    body = {
        "name": f"{case.tcid} {case.title}".strip(),
        "description": description_html(case, with_table=not schema.steps_is_table()) + marker(h, case, commit),
        "customFields": cf,
    }
    if include_status and new_status:
        # 只有显式指定才发。默认不发 —— 各 tracker 的状态机不同，
        # 写死 "Draft" 在「New/In Design/Awaiting approval」这种流程里直接 400。
        body["status"] = {"name": new_status}
    return body


# --------------------------------------------------------------------------- 计划
@dataclass
class Snapshot:
    """工具侧现状：一条记录一个版本号 + 我们自己写进去的指纹。"""
    items: Dict[str, dict] = field(default_factory=dict)

    def get(self, tcid: str) -> Optional[dict]:
        return self.items.get(tcid)

    @classmethod
    def from_items(cls, items: List[dict], schema: TrackerSchema) -> "Snapshot":
        tcid_fid = schema.id_of("tcid")
        snap = cls()
        for it in items:
            tcid = _field_value(it, tcid_fid)
            if not tcid:
                name = str(it.get("name") or "")
                m = re.match(r"^([A-Z]\d{3}-\d{1,3})", name)
                tcid = m.group(1) if m else ""
            if not tcid:
                continue
            meta = parse_marker(str(it.get("description") or ""))
            snap.items[tcid.strip()] = {
                "item_id": it.get("id"),
                "version": it.get("version"),
                "hash": meta.get("hash", ""),
                "name": it.get("name", ""),
                "status": (it.get("status") or {}).get("name", ""),
            }
        return snap


def _field_value(item: dict, field_id: Optional[int]):
    if field_id is None:
        return None
    for key in ("customFields", "fields"):
        for f in item.get(key) or []:
            if int(f.get("fieldId", -1)) == int(field_id):
                v = f.get("value", f.get("values"))
                if isinstance(v, list) and v and isinstance(v[0], dict):
                    return v[0].get("name") or v[0].get("value")
                return v
    return None


def plan(cases: List[RenderCase], state: dict, snap: Snapshot) -> SyncReport:
    """五态判定。比单纯 hash 比对多一维 version，能区分「改过又改回来」。"""
    rep = SyncReport()
    items = state.get("items", {})
    known = set()
    for c in cases:
        if not c.tcid:
            continue
        known.add(c.tcid)
        h = content_hash(c)
        entry = items.get(c.tcid)
        if entry and not entry.get("cb_id"):
            # 历史遗留的幽灵基线（dry-run 写进来的），当作没有
            entry = None
        tool = snap.get(c.tcid)
        if entry is None:
            if tool:
                rep.new.append(Delta("new", c.tcid, c.title,
                                     f"工具中已存在（id={tool['item_id']}），将接管", c))
            else:
                rep.new.append(Delta("new", c.tcid, c.title, "首次创建", c))
            continue
        code_moved = entry.get("hash") != h
        tool_moved = bool(tool) and (
            (entry.get("version") is not None and tool.get("version") != entry.get("version"))
            or (tool.get("hash") and tool["hash"] != entry.get("hash")))
        if not tool:
            rep.new.append(Delta("new", c.tcid, c.title, "基线有、工具中已不存在，将重建", c))
        elif code_moved and tool_moved:
            rep.conflict.append(Delta("conflict", c.tcid, c.title,
                                      f"v{entry.get('version')}→v{tool.get('version')} 且代码已改", c))
        elif code_moved:
            rep.changed_in_code.append(Delta("changed", c.tcid, c.title,
                                             f"{entry.get('hash')} → {h}", c))
        elif tool_moved:
            rep.changed_in_tool.append(Delta("tool", c.tcid, c.title,
                                             f"工具侧已编辑（v{tool.get('version')}），跳过", c))
        else:
            rep.unchanged += 1

    for tcid, entry in items.items():
        if tcid not in known:
            rep.missing_in_code.append(Delta("missing", tcid, entry.get("title", ""),
                                             f"上次同步 {entry.get('synced_at', '?')}", None))
    return rep


# --------------------------------------------------------------------------- 执行
@dataclass
class Outcome:
    tcid: str
    op: str
    ok: bool
    item_id: Optional[int] = None
    version: Optional[int] = None
    detail: str = ""
    skipped: bool = False


class Publisher:
    def __init__(self, client: CodebeamerClient, schema: TrackerSchema,
                 tracker_id: int, state: dict, state_path: Path,
                 journal_path: Path, commit: str = "", dry_run: bool = True,
                 snapshot: Optional[Snapshot] = None, new_status: str = ""):
        self.client = client
        self.schema = schema
        self.tracker_id = tracker_id
        self.state = state
        self.state_path = Path(state_path)
        # 形状缓存写在 schema 旁边，与 synccli 的 --out 目录一致
        self.schema_path = self.state_path.parent / "cb_schema.json"
        self.journal_path = Path(journal_path)
        self.commit = commit
        self.dry_run = dry_run
        self.snapshot = snapshot or Snapshot()
        self.outcomes: List[Outcome] = []
        self._journal: List[dict] = []
        self.new_status = new_status
        self.todo_total = 0
        # 类型不可直接写文本、被跳过的字段（category 之类）
        self.dropped: set = set()
        # 日志里被判定为「不可信」而忽略的记录数（dry-run / 无 item_id）
        self.ignored_journal = 0

    # ------------------------------------------------------------ 断点续跑
    def _done(self) -> Dict[Tuple[str, str], dict]:
        done = {}
        if not self.journal_path.exists():
            return done
        for line in self.journal_path.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            # 只有「真的写成功」的记录才能跳过：
            #   dry_run   —— 上一次只是模拟，一个字节都没落库
            #   item_id 空 —— 连条目都不存在，凭什么说写过了
            if not rec.get("ok"):
                continue
            if rec.get("dry_run") or not rec.get("item_id"):
                self.ignored_journal += 1
                continue
            done[(rec.get("tcid", ""), rec.get("hash", ""))] = rec
        return done

    def _journal_write(self, rec: dict) -> None:
        if self.dry_run:
            # dry-run 不写日志：日志的语义是「已落库，可跳过」，模拟不满足
            return
        self.journal_path.parent.mkdir(parents=True, exist_ok=True)
        with self.journal_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self._journal.append(rec)

    # ------------------------------------------------------------ 主流程
    def run(self, rep: SyncReport, limit: Optional[int] = None,
            only: Optional[List[str]] = None, no_resume: bool = False) -> List[Outcome]:
        done = {} if no_resume else self._done()
        todo: List[Tuple[str, Delta]] = ([("create", d) for d in rep.new]
                                         + [("update", d) for d in rep.changed_in_code])
        if only:
            todo = [(op, d) for op, d in todo if d.tcid in only]
        self.todo_total = len(todo)
        if limit:
            todo = todo[:limit]

        for i, (op, delta) in enumerate(todo, 1):
            case = delta.case
            h = content_hash(case)
            key = (case.tcid, h)
            if key in done and done[key].get("op") == op:
                rec = done[key]
                self.outcomes.append(Outcome(
                    case.tcid, op, True, rec.get("item_id"), rec.get("version"),
                    f"断点续跑：{rec.get('ts', '?')} 已写入 item {rec.get('item_id')}",
                    skipped=True))
                # 日志里有、基线里没有（比如 state 被删过）：顺手补登记
                if case.tcid not in self.state.get("items", {}):
                    self._remember(case, h, rec.get("item_id"), rec.get("version"))
                continue
            try:
                if op == "create":
                    self._create(case, h)
                else:
                    self._update(case, h, rep, delta)
            except CBError as e:
                if e.is_conflict():
                    self.outcomes.append(Outcome(case.tcid, op, False,
                                                 detail="版本冲突（工具侧已改），需人工合并"))
                elif e.is_auth():
                    self.outcomes.append(Outcome(case.tcid, op, False,
                                                 detail=f"鉴权失败：{e.message}"))
                    self.save()
                    raise
                else:
                    self.outcomes.append(Outcome(case.tcid, op, False,
                                                 detail=f"HTTP {e.status}: {e.message}"))
            if i % 10 == 0:
                self.save()
        self.save()
        return self.outcomes

    def _shapes(self) -> List[str]:
        """已探明的形状排最前，其余按默认顺序兜底。"""
        known = self.schema.table_shape
        order = list(TABLE_SHAPES)
        if known in order:
            order.remove(known)
            order.insert(0, known)
        return order

    def _learn_shape(self, shape: str) -> None:
        if shape and self.schema.table_shape != shape:
            self.schema.table_shape = shape
            try:
                self.schema.save(self.schema_path)
            except Exception:
                pass  # 缓存写不进去不影响同步本身

    def _write(self, case: RenderCase, create: bool, item_id=None,
               version=None, status=True) -> dict:
        """写入一条用例，按「内联 × 形状」梯度尝试，成功后记住形状。

        梯度顺序不是拍脑袋：CB 官方说法是表字段用 FieldValue 数组，但属性名在
        value / values 之间变过，而且部分版本要求走 /fields/tables/{id} 专用端点。
        先试最可能的，再退到「先写其它字段，再单独写表」——两步虽多一次请求，
        但能把 400 的排查范围缩到只能是表形状本身。
        """
        table = self.schema.steps_field() if self.schema.steps_is_table() else None
        errors: List[str] = []

        for inline in ((True, False) if table else (True,)):
            for shape in (self._shapes() if table else ("",)):
                payload = build_payload(case, self.schema, self.commit,
                                        include_status=(create and status),
                                        table_shape=shape, inline_table=inline,
                                        new_status=self.new_status,
                                        dropped=self.dropped)
                try:
                    if create:
                        resp = self.client.create_item(self.tracker_id, payload)
                        new_id = resp.get("id")
                    else:
                        resp = self.client.update_item(item_id, payload, version=version)
                        new_id = item_id
                    if table and not inline:
                        rows = step_rows(case, self.schema)
                        tail = self.client.update_table_field(new_id, table.id, rows)
                        resp = {**resp, **tail,
                                "version": tail.get("version", resp.get("version"))}
                    # 只有内联成功才证明了属性名；专用端点与属性名无关
                    self._learn_shape(shape if inline else "")
                    return resp
                except CBError as e:
                    if not e.is_validation():
                        raise          # 409 / 401 / 网络错误：换形状毫无意义
                    errors.append(f"{'inline' if inline else 'table-endpoint'}/{shape}: "
                                  f"{e.message[:120]}")
        raise CBError(400, "表字段写入被拒，已试过所有形状 —— " + " ‖ ".join(errors), "")

    def _create(self, case: RenderCase, h: str) -> None:
        tool = self.snapshot.get(case.tcid)
        if tool and tool.get("item_id"):
            # 基线丢了但工具里有：接管，绝不新建重复条目
            self._adopt(case, h, tool)
            return
        resp = self._write(case, create=True)
        item_id = resp.get("id")
        version = resp.get("version")
        self.outcomes.append(Outcome(case.tcid, "create", True, item_id, version,
                                     "(dry-run) 未实际创建" if self.dry_run else "已创建为 Draft"))
        self._journal_write({"ts": _now(), "tcid": case.tcid, "hash": h, "op": "create",
                             "ok": True, "item_id": item_id, "version": version,
                             "dry_run": self.dry_run})
        self._remember(case, h, item_id, version)

    def _adopt(self, case: RenderCase, h: str, tool: dict) -> None:
        """工具里已有这条记录：内容一致就只登记基线，不一致才更新。"""
        item_id, version = tool.get("item_id"), tool.get("version")
        if tool.get("hash") == h:
            self.outcomes.append(Outcome(case.tcid, "adopt", True, item_id, version,
                                         "工具侧内容一致，仅登记基线，未写入"))
            self._journal_write({"ts": _now(), "tcid": case.tcid, "hash": h,
                                 "op": "adopt", "ok": True, "item_id": item_id,
                                 "version": version, "dry_run": self.dry_run})
            self._remember(case, h, item_id, version)
            return
        resp = self._write(case, create=False, item_id=item_id, version=version)
        new_version = resp.get("version", (version or 0) + 1)
        self.outcomes.append(Outcome(case.tcid, "adopt", True, item_id, new_version,
                                     "接管已有记录并更新内容"))
        self._journal_write({"ts": _now(), "tcid": case.tcid, "hash": h, "op": "adopt",
                             "ok": True, "item_id": item_id, "version": new_version,
                             "dry_run": self.dry_run})
        self._remember(case, h, item_id, new_version)

    def _update(self, case: RenderCase, h: str, rep: SyncReport, delta: Delta) -> None:
        tool = self._tool_state(case.tcid)
        item_id = (tool or {}).get("item_id")
        version = (tool or {}).get("version")
        if not item_id:
            # 基线有但工具里没有（被删了）：重建比强行 update 更符合预期
            self._create(case, h)
            return
        resp = self._write(case, create=False, item_id=item_id, version=version)
        new_version = resp.get("version", (version or 0) + 1)
        self.outcomes.append(Outcome(case.tcid, "update", True, item_id, new_version,
                                     "(dry-run) 未实际更新" if self.dry_run else "已更新"))
        self._journal_write({"ts": _now(), "tcid": case.tcid, "hash": h, "op": "update",
                             "ok": True, "item_id": item_id, "version": new_version,
                             "old_version": version, "dry_run": self.dry_run})
        self._remember(case, h, item_id, new_version)

    def _tool_state(self, tcid: str) -> dict:
        return self.snapshot.get(tcid) or {}

    def _remember(self, case: RenderCase, h: str, item_id, version) -> None:
        if self.dry_run:
            # 模拟没有落库，就不要动基线 —— 否则基线里留下 cb_id=null 的幽灵条目，
            # 下一次 plan 会以为「同步过但工具里没了」，一路歪下去。
            return
        entry = self.state.setdefault("items", {}).setdefault(case.tcid, {})
        entry.update({"hash": h, "title": case.title, "synced_at": _now(),
                      "cb_id": item_id, "version": version})

    def save(self) -> None:
        if self.dry_run:
            return          # 模拟不该产生任何持久化副作用
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(self.state, ensure_ascii=False, indent=2),
                                   encoding="utf-8")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- 报告
def result_markdown(rep: SyncReport, outcomes: List[Outcome], schema: TrackerSchema,
                    stats: dict, dry_run: bool) -> str:
    ok = [o for o in outcomes if o.ok and not o.skipped and o.op != "adopt"]
    adopted = [o for o in outcomes if o.ok and o.op == "adopt"]
    skipped = [o for o in outcomes if o.skipped]
    failed = [o for o in outcomes if not o.ok]
    L = ["# Codebeamer 同步结果", "",
         f"- 模式：{'**dry-run（未写任何数据）**' if dry_run else '**已实际写入**'}",
         f"- 计划：{rep.summary()}",
         f"- 执行：写入 {len(ok)} · 接管 {len(adopted)} · 续跑跳过 {len(skipped)} · 失败 {len(failed)}",
         f"- 请求：{stats.get('requests')} 次（重试 {stats.get('retries')}，"
         f"被限流 {stats.get('throttled')}）", ""]
    if failed:
        L += ["## 失败明细（需人工处理）", "",
              "| tcid | 操作 | 原因 |", "| --- | --- | --- |"]
        L += [f"| `{o.tcid}` | {o.op} | {o.detail} |" for o in failed]
        L.append("")
    if ok or adopted:
        L += ["## 已处理", "", "| tcid | 操作 | itemId | 版本 | 说明 |",
              "| --- | --- | --- | --- | --- |"]
        L += [f"| `{o.tcid}` | {o.op} | {o.item_id} | {o.version} | {o.detail} |"
              for o in (ok + adopted)[:200]]
        L.append("")
    blocked = rep.conflict + rep.changed_in_tool + rep.missing_in_code
    if blocked:
        L += ["## 未处理（按策略跳过）", "",
              "| tcid | 类别 | 说明 |", "| --- | --- | --- |"]
        L += [f"| `{d.tcid}` | {d.kind} | {d.detail} |" for d in blocked]
        L.append("")
    L += ["## 字段映射", "", schema.markdown(), ""]
    return "\n".join(L)
