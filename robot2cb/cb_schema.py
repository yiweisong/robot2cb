"""Tracker schema：按字段名解析 fieldId，并在写入前做「必填字段」预检。

为什么不让用户手填 fieldId：
  Codebeamer 的 fieldId 是 CustomField 编号 + 10000 之类算出来的，跨项目不同、
  迁移会变。按名字解析既好配置，也能在字段被改名时立刻报错，而不是静默写空。

为什么要把 TableField 的列也解析出来：
  「测试步骤」在 CB 里通常不是一段富文本，而是一张表（TableField），每行有
  Action / Expected result / Critical 等列，列本身也是独立 fieldId。往这种字段里
  塞 HTML 表格字符串不会报错，但界面里会显示成一坨文本 —— 必须按行按列写。
  列的 fieldId 同样跨项目不同，所以列也要按 legacyRestName / 名字解析。

为什么要在写之前预检必填：
  缺必填字段时 CB 返回 400，而且往往只说一句 "Validation failed"。
  批量写入时每一条都 400 一轮，几百次请求就白烧了。预检一次省下全部。
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

# 逻辑字段 -> 可能的字段名（按顺序匹配，第一个命中的生效）
DEFAULT_FIELD_MAP: Dict[str, List[str]] = {
    "category": ["Category", "类别"],
    "priority": ["Priority", "优先级"],
    "name": ["Name", "名称"],
    "preconditions": ["Pre-Action"],
    "cleanup": ["Post-Action"],
    "steps": ["Test Steps", "Test Procedure", "测试步骤", "步骤"],
    "tcid": ["TestCaseID", "Test Case ID", "TC ID", "测试编号", "用例编号"],
    "description": ["Description", "测试描述"],
    "content_hash": ["Content Hash", "内容指纹", "Fingerprint"],
}

# 生成器永远不写的字段（人要维护 / CI 推导）
READONLY_LOGICAL = ("priority", "test_type")

# 步骤表的列：逻辑名 -> legacyRestName 候选 / 显示名候选。
# legacyRestName 是 CB 内部稳定的驼峰名（action / expectedResult / critical），
# 优先于显示名匹配 —— 显示名会被本地化改成「操作」「预期结果」。
STEP_COLUMN_MAP: Dict[str, Dict[str, List[str]]] = {
    "action": {"legacy": ["action"], "name": ["Action", "操作", "步骤"]},
    "expected": {"legacy": ["expectedResult"],
                 "name": ["Expected result", "Expected Result", "预期结果", "期望结果"]},
    "critical": {"legacy": ["critical"], "name": ["Critical", "关键"]},
    "row_id": {"legacy": ["id"], "name": ["Id", "ID", "序号"]},
}

# 列缺失时的严重度：action 是硬阻塞（空行没意义），其余只是能力降级
REQUIRED_COLUMNS = ("action",)


def is_reference(raw: dict) -> bool:
    """这一条是不是「只有 id/name 的引用」而不是完整字段定义。

    实测：GET /v3/trackers/{id}/fields 返回的每一条 type 都是字符串
    "FieldReference"，没有 valueModel、没有 columns、mandatoryInStatuses 也是空的。
    把这种记录当字段定义用，会得出「steps 是普通字段」的错误结论，
    于是往 TableField 里写一段 HTML —— CB 收下了，界面显示成一坨文本。
    """
    if not isinstance(raw, dict):
        return False
    if str(raw.get("type") or "") in ("", "FieldReference"):
        return True
    return not (raw.get("valueModel") or raw.get("columns"))


def needs_detail(raw_fields: List[dict]) -> List[int]:
    """需要补详情的 fieldId 列表。"""
    return [int(f["id"]) for f in raw_fields
            if isinstance(f, dict) and "id" in f and is_reference(f)]


def merge_details(raw_fields: List[dict], details: List[dict]) -> List[dict]:
    """用详情覆盖引用。详情拿不到时保留引用（至少 id/name 还能解析）。"""
    by_id = {int(d["id"]): d for d in details if isinstance(d, dict) and "id" in d}
    out: List[dict] = []
    for f in raw_fields:
        if not isinstance(f, dict):
            continue
        out.append(by_id.get(int(f.get("id", -1)), f))
    return out


@dataclass
class ColumnMeta:
    """TableField 的一列。列也是字段，也有自己的 fieldId。"""
    id: int
    name: str = ""
    type: str = ""
    value_model: str = ""
    legacy: str = ""
    hidden: bool = False
    mandatory: bool = False

    @property
    def is_bool(self) -> bool:
        return "Bool" in self.type or "Bool" in self.value_model

    @property
    def is_wiki(self) -> bool:
        return "Wiki" in self.type


@dataclass
class FieldMeta:
    id: int
    name: str = ""
    type: str = ""
    mandatory: bool = False
    multiple: bool = False
    value_model: str = ""
    legacy: str = ""
    columns: List[ColumnMeta] = field(default_factory=list)

    @property
    def is_table(self) -> bool:
        return "Table" in self.type or "Table" in self.value_model

    @property
    def is_rich(self) -> bool:
        return "Wiki" in self.type or "Markup" in self.type or "Text" in self.type

    def column(self, logical: str) -> Optional[ColumnMeta]:
        """按 legacyRestName 精确匹配，退化到显示名（忽略大小写）。"""
        spec = STEP_COLUMN_MAP.get(logical)
        if not spec:
            return None
        for cand in spec["legacy"]:
            for c in self.columns:
                if c.legacy and c.legacy == cand:
                    return c
        low = {n.strip().lower() for n in spec["name"]}
        for c in self.columns:
            if c.name.strip().lower() in low:
                return c
        return None


def _parse_columns(raw: dict) -> List[ColumnMeta]:
    out: List[ColumnMeta] = []
    for c in raw.get("columns") or []:
        if not isinstance(c, dict) or "id" not in c:
            continue
        out.append(ColumnMeta(
            id=int(c["id"]),
            name=str(c.get("name") or ""),
            type=str(c.get("type") or ""),
            value_model=str(c.get("valueModel") or ""),
            legacy=str(c.get("legacyRestName") or ""),
            hidden=bool(c.get("hidden")),
            # 列级必填是「在某状态下必填」，列表非空即视为必填
            mandatory=bool(c.get("mandatoryInStatuses")),
        ))
    return out


@dataclass
class TrackerSchema:
    tracker_id: int
    fields: List[FieldMeta] = field(default_factory=list)
    resolved: Dict[str, int] = field(default_factory=dict)
    unresolved: List[str] = field(default_factory=list)
    builtin: Dict[str, bool] = field(default_factory=dict)
    # 表字段写入形状，由真实写入结果反推后缓存（见 publish.TABLE_SHAPES）
    table_shape: str = ""

    # ---------------------------------------------------------------- 解析
    def by_name(self, name: str) -> Optional[FieldMeta]:
        low = name.strip().lower()
        for f in self.fields:
            if f.name.strip().lower() == low:
                return f
        return None

    def by_id(self, fid: int) -> Optional[FieldMeta]:
        return next((f for f in self.fields if f.id == fid), None)

    def id_of(self, logical: str) -> Optional[int]:
        return self.resolved.get(logical)

    def meta_of(self, logical: str) -> Optional[FieldMeta]:
        fid = self.resolved.get(logical)
        return self.by_id(fid) if fid else None

    def steps_field(self) -> Optional[FieldMeta]:
        return self.meta_of("steps")

    def steps_is_table(self) -> bool:
        f = self.steps_field()
        return bool(f and f.is_table)

    def step_column(self, logical: str) -> Optional[ColumnMeta]:
        f = self.steps_field()
        return f.column(logical) if f else None

    def step_columns(self) -> Dict[str, ColumnMeta]:
        f = self.steps_field()
        if not f:
            return {}
        return {k: c for k in STEP_COLUMN_MAP if (c := f.column(k))}

    @classmethod
    def resolve_from(cls, tracker_id: int, raw_fields: List[dict],
                     field_map: Dict[str, List[str]] = None) -> "TrackerSchema":
        field_map = field_map or DEFAULT_FIELD_MAP
        metas: List[FieldMeta] = []
        for f in raw_fields:
            if not isinstance(f, dict) or "id" not in f:
                continue
            metas.append(FieldMeta(
                id=int(f["id"]),
                name=str(f.get("name") or f.get("label") or ""),
                type=str(f.get("type") or f.get("valueModel") or ""),
                mandatory=bool(f.get("mandatory") or f.get("required")),
                multiple=bool(f.get("multipleValues")),
                value_model=str(f.get("valueModel") or ""),
                legacy=str(f.get("legacyRestName") or ""),
                columns=_parse_columns(f),
            ))
        sch = cls(tracker_id=tracker_id, fields=metas)
        for logical, candidates in field_map.items():
            hit = None
            for cand in candidates:
                hit = sch.by_name(cand)
                if hit:
                    break
            if hit:
                sch.resolved[logical] = hit.id
            else:
                sch.unresolved.append(logical)
        # 内建字段（name / description）不受 customFields 约束
        sch.builtin = {"name": bool(sch.by_name("Summary") or sch.by_name("Name")),
                       "description": True}
        return sch

    # ---------------------------------------------------------------- 预检
    def blockers(self) -> List[str]:
        """写入前必须解决的问题，空列表才允许 --apply。"""
        out = []
        for logical in ("tcid", "steps"):
            if self.id_of(logical) is None:
                out.append(f"必需字段未解析到：{logical}（候选名 {DEFAULT_FIELD_MAP[logical]}）")
        for msg in self.table_blockers():
            out.append(msg)
        covered = set(self.resolved.values())
        for f in self.fields:
            if f.mandatory and f.id not in covered and f.name.strip().lower() not in (
                    "summary", "name", "description", "status"):
                out.append(f"必填字段未被生成器覆盖：{f.name} (id={f.id}) "
                           f"— 在 field_map 里加一条映射，或改为非必填")
        return out

    def table_blockers(self) -> List[str]:
        """steps 是 TableField 时的列级阻塞。"""
        f = self.steps_field()
        if not f or not f.is_table:
            return []
        out = []
        if not f.columns:
            out.append(f"steps 字段 {f.name!r} 是 {f.type}，但没解析到 columns —— "
                       f"确认 /v3/trackers/{{id}}/fields 返回了列定义")
            return out
        if not f.column("action"):
            have = [f"{c.name}({c.legacy or '-'})" for c in f.columns]
            out.append(f"steps 表里未解析到 Action 列（现有列：{have}）— "
                       f"在 STEP_COLUMN_MAP['action'] 里补候选名")
        return out

    def table_warnings(self) -> List[str]:
        f = self.steps_field()
        if not f or not f.is_table:
            return []
        out = []
        if not f.column("expected"):
            out.append("steps 表里没有 Expected result 列 —— 预期结果将只写在 description 里")
        if not f.column("critical"):
            out.append("steps 表里没有 Critical 列（正常，可忽略）")
        return out

    def warnings(self) -> List[str]:
        return [f"字段缺失，将跳过：{k}" for k in self.unresolved
                if k not in ("content_hash", "cleanup")] + self.table_warnings()

    # ---------------------------------------------------------------- 持久化
    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"tracker_id": self.tracker_id,
                   "resolved": self.resolved,
                   "table_shape": self.table_shape,
                   "fields": [asdict(f) for f in self.fields],   # 列也要能落盘
                   "fetched_at": __import__("datetime").datetime.now().isoformat(timespec="seconds")}
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> Optional["TrackerSchema"]:
        if not path.exists():
            return None
        d = json.loads(path.read_text(encoding="utf-8"))
        fields = []
        for f in d.get("fields", []):
            cols = [ColumnMeta(**c) for c in f.pop("columns", []) or []]
            fields.append(FieldMeta(columns=cols, **f))
        sch = cls(tracker_id=d.get("tracker_id", 0), fields=fields,
                  table_shape=d.get("table_shape", ""))
        sch.resolved = {k: int(v) for k, v in d.get("resolved", {}).items()}
        sch.unresolved = [k for k in DEFAULT_FIELD_MAP if k not in sch.resolved]
        return sch

    def markdown(self) -> str:
        lines = [f"# Tracker {self.tracker_id} 字段解析结果", "",
                 "| 逻辑名 | fieldId | 字段名 | 类型 | 必填 | 归属 |",
                 "| --- | --- | --- | --- | --- | --- |"]
        for logical in DEFAULT_FIELD_MAP:
            fid = self.resolved.get(logical)
            if fid is None:
                lines.append(f"| {logical} | — | （未找到） | — | — | — |")
                continue
            m = self.by_id(fid)
            owner = "只读" if logical in READONLY_LOGICAL else "code"
            lines.append(f"| {logical} | {fid} | {m.name if m else '?'} | "
                         f"{m.type if m else '?'} | {'是' if m and m.mandatory else '否'} | {owner} |")
        f = self.steps_field()
        if f and f.is_table:
            cols = self.step_columns()
            lines += ["", f"## steps 是表字段（{f.type} / {f.value_model}），按行写入", "",
                      "| 列逻辑名 | 列 fieldId | 列名 | 类型 | legacyRestName | 隐藏 |",
                      "| --- | --- | --- | --- | --- | --- |"]
            for c in f.columns:
                logical = next((k for k, v in cols.items() if v.id == c.id), "")
                lines.append(f"| {logical or '—'} | {c.id} | {c.name} | {c.type} | "
                             f"{c.legacy or '—'} | {'是' if c.hidden else '否'} |")
            missing = [k for k in REQUIRED_COLUMNS if k not in cols]
            if missing:
                lines += ["", f"**阻塞**：缺列 {missing}"]
            if self.table_shape:
                lines += ["", f"已探明的写入形状：`{self.table_shape}`"]
        return "\n".join(lines)
