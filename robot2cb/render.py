"""断言驱动的步骤渲染器：不依赖任何注释与 [Documentation]。

从 .robot 的关键词调用推导「测试步骤 / 预期结果」，供 Codebeamer 同步使用。

切分规则：
  构造类关键词（Set Variable / Create List ...） -> 只更新符号表，不进表
  动作关键词                                    -> 开一个新步骤
  断言关键词                                    -> 挂到当前步骤的「预期结果」
  FOR / IF / WHILE                              -> 该用例标记为不可线性映射

变量来源（符号表）三层：本文件 *** Variables *** > 全仓库 *.robot > Python 模块级常量。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from robot.api import get_model
from robot.parsing.model.blocks import TestCase, VariableSection
from robot.parsing.model.statements import KeywordCall, Tags, TestTemplate, Documentation


DEFAULT_DIRS = ["TestCaseCAN", "TestCaseUART", "TestCaseManual"]

HELPERS = {"Set Variable", "Create List", "Combine Lists", "Catenate", "Evaluate",
           "Set Test Variable", "Set Suite Variable", "Set Global Variable",
           "Log", "Log Many", "Comment", "No Operation", "Sleep"}
ASSERT_HEADS = ("Should", "Verify", "Check", "Assert")

# 断言语义表：关键词 -> (关系描述, 期望值取哪个参数)
ASSERT_SPEC = {
    "Should Be Equal": ("等于", "last"),
    "Should Be Equal As Integers": ("等于", "last"),
    "Should Be Equal As Strings": ("等于", "last"),
    "Should Not Be Equal": ("不等于", "last"),
    "Should Not Be Empty": ("非空", None),
    "Should Be Empty": ("为空", None),
    "Should Contain": ("包含", "last"),
    "Should Not Contain": ("不包含", "last"),
    "Should Match Regexp": ("匹配正则", "last"),
    "Should Be True": ("满足", "expr"),
    "Should Be Within": ("处于区间", "last"),
    "Should Be In Range": ("处于区间", "last"),
}
CMP = re.compile(r"(<=|>=|<|>|==|!=|not in|in)\s*")
VAR = re.compile(r"\$\{([^}]+)\}")
SETVAR = re.compile(r"^\$\{([^}]+)\}\s*=?$")
NUM_RE = re.compile(r"^\s*[+-]?(0[xX][0-9a-fA-F]+|\d+(\.\d+)?)\s*$")
TCID_RE = re.compile(r"^([A-Z]\d{3}-\d{1,3})(?:-\d+)?\s+(.+)$")


@dataclass
class RenderStep:
    no: int
    action: str
    expected: str = ""
    source_kw: str = ""
    ok: bool = True
    reason: str = ""


@dataclass
class RenderCase:
    path: str
    name: str
    tcid: str = ""
    title: str = ""
    steps: List[RenderStep] = field(default_factory=list)
    blocked: str = ""
    line: int = 0
    setup: str = ""
    teardown: str = ""
    tags: List[str] = field(default_factory=list)
    requirements: List[str] = field(default_factory=list)
    priority: str = ""
    category: str = ""
    test_type: str = ""
    level: str = "system"
    doc: str = ""

    @property
    def rows(self):
        return [(s.no, s.action, s.expected) for s in self.steps]

    @property
    def renderable(self) -> bool:
        """可以进 Codebeamer 的最低标准：每一步都有操作、且都有预期结果。

        只要有一行缺预期结果，评审时这一条就会被退回。所以默认只推全齐的，
        其余用 --include-partial 单独处理，不要混在第一批里。
        """
        return (not self.blocked and bool(self.steps)
                and all(s.ok and s.expected for s in self.steps))

    def to_dict(self) -> dict:
        d = asdict(self)
        d["renderable"] = self.renderable
        return d


def _kw_name(st) -> str:
    return "".join(t.value for t in st.tokens if t.type == "KEYWORD").strip()


def _args(st) -> List[str]:
    return [t.value for t in st.tokens if t.type == "ARGUMENT"]


def classify(name: str) -> str:
    base = name.split(".")[-1]
    if base in HELPERS or name in HELPERS:
        return "helper"
    if base.startswith(ASSERT_HEADS) or name.startswith(ASSERT_HEADS):
        return "assert"
    return "action"


def _render_value(expr: str, consts: dict) -> Optional[str]:
    """把参数渲染成人话；解析不出来就返回 None。"""
    if "${{" in expr:
        return None
    m = re.fullmatch(r"\$\{([^}]+)\}", expr.strip())
    if m and NUM_RE.match(m.group(1)):
        return m.group(1).strip()

    def human(key):
        name = re.sub(r"_(CANID|CAN_ID|FID|ID)$", "", key)
        name = name.replace("_", " ").title()
        val = consts[key]
        if re.fullmatch(r"[-+]?\d+", val) and 255 < abs(int(val)):
            try:
                return f"{name} [0x{int(val):X}]"
            except ValueError:
                return name
        if len(name) > 28:
            return name
        return f"{name} [{val}]" if val != name else name

    def sub(m):
        key = m.group(1)
        if key in consts:
            return human(key) if key.isupper() and len(key) > 3 else consts[key]
        return m.group(0)

    out = VAR.sub(sub, expr)
    if VAR.search(out):
        return None
    return out.strip()


def _render_assert(name: str, args: List[str], consts: dict):
    base = name.split(".")[-1]
    spec = ASSERT_SPEC.get(base)
    if spec is None:
        return None, f"未登记断言关键词: {base}"
    rel, which = spec
    if which is None:
        return rel, ""
    if which == "expr":
        expr = " ".join(args)
        if not CMP.search(expr):
            return None, f"无比较关系，无法判定: {base}({expr})"
        vals = [_render_value(v, consts) for v in VAR.findall(expr)]
        if any(v is None for v in vals):
            return None, "表达式含内联 Python 或未定义变量"

        def sub(m):
            return consts.get(m.group(1), m.group(0))

        return VAR.sub(sub, expr).strip(), ""
    if not args:
        return None, f"{base} 无参数"
    val = _render_value(args[-1], consts)
    if val is None:
        return None, f"期望值不可解析: {args[-1]}"
    return val, ""


def render_case(t: TestCase, tmpl: str, suite_consts: dict) -> RenderCase:
    rc = RenderCase(path="", name=t.name, line=getattr(t, "lineno", 0) or 0)
    consts = dict(suite_consts)
    steps: List[RenderStep] = []
    cur = None
    for st in t.body:
        n = type(st).__name__
        if n in ("For", "If", "While", "Try"):
            rc.blocked = "含控制流（FOR/IF），无法线性映射"
            return rc
        if isinstance(st, Documentation):
            rc.doc = getattr(st, "value", "")
            continue
        if not isinstance(st, KeywordCall):
            continue
        name = _kw_name(st)
        args = _args(st)
        kind = classify(name)
        if kind == "helper":
            if name in ("Set Variable", "Create List") and args:
                m = SETVAR.match("".join(x.value for x in st.tokens if x.type == "ASSIGN"))
                if m:
                    if name == "Create List":
                        vals = [_render_value(x, consts) for x in args]
                        if all(v is not None for v in vals):
                            consts[m.group(1)] = "[" + ", ".join(vals) + "]"
                    else:
                        v = _render_value(args[0], consts)
                        if v is not None:
                            consts[m.group(1)] = v
            continue
        if kind == "assert":
            exp, why = _render_assert(name, args, consts)
            if cur is None:
                rc.blocked = f"断言出现在动作之前: {name}"
                return rc
            if exp is None:
                cur.ok = False
                cur.reason = why
            else:
                cur.expected = (cur.expected + "；" + exp) if cur.expected else exp
            continue
        rendered = " ".join([name] + [_render_value(a, consts) or a for a in args]).strip()
        cur = RenderStep(no=len(steps) + 1, action=rendered, source_kw=name)
        steps.append(cur)
    if not steps:
        rc.blocked = "没有动作关键词" + ("（模板驱动）" if tmpl else "")
        return rc
    rc.steps = steps
    return rc


def _global_vars(root: Path) -> dict:
    """全仓库 *** Variables *** 汇总，解决跨文件常量（含 TestResourse）。"""
    g = {}
    for f in sorted(root.rglob("*.robot")):
        try:
            model = get_model(str(f))
        except Exception:
            continue
        for sec in model.sections:
            if not isinstance(sec, VariableSection):
                continue
            for st in sec.body:
                nm, vals = getattr(st, "name", None), getattr(st, "value", None)
                if nm and vals and str(nm).startswith("${"):
                    g.setdefault(str(nm).strip("${}"), str(vals))
    return g


def _py_consts(root: Path) -> dict:
    """静态扫描 Python 模块级常量（Profile / Protocol 里藏着大量语义）。"""
    import ast
    out = {}
    for f in root.rglob("*.py"):
        if ".venv" in f.parts or "__pycache__" in f.parts:
            continue
        try:
            tree = ast.parse(f.read_text(encoding="utf-8", errors="ignore"))
        except SyntaxError:
            continue
        for node in tree.body:
            if not isinstance(node, ast.Assign) or len(node.targets) != 1:
                continue
            tgt = node.targets[0]
            if not isinstance(tgt, ast.Name) or not tgt.id.isupper():
                continue
            v = node.value
            if isinstance(v, ast.Constant) and isinstance(v.value, (int, float, str)):
                out.setdefault(tgt.id, str(v.value))
            elif isinstance(v, (ast.List, ast.Tuple)):
                try:
                    out.setdefault(tgt.id, str(ast.literal_eval(v)))
                except (ValueError, SyntaxError):
                    pass
    return out


def _strip_tcid(case: RenderCase) -> None:
    m = TCID_RE.match(case.name)
    if m:
        case.tcid, case.title = m.group(1), m.group(2).strip()
    else:
        case.title = case.name.strip()


def collect(root: Path, dirs: Optional[List[str]] = None) -> List[RenderCase]:
    dirs = dirs or [d for d in DEFAULT_DIRS if (root / d).is_dir()] or ["."]
    globals_ = _global_vars(root)
    globals_.update(_py_consts(root))
    out: List[RenderCase] = []
    for d in dirs:
        for f in sorted((root / d).rglob("*.robot")):
            tmpl = ""
            suite_setup = suite_teardown = ""
            suite_consts = dict(globals_)
            tests = []
            for sec in get_model(str(f)).sections:
                for it in getattr(sec, "body", []):
                    cls = type(it).__name__
                    if isinstance(it, TestTemplate) and it.value:
                        tmpl = it.value
                    elif cls == "SuiteSetup":
                        suite_setup = getattr(it, "name", "") or ""
                    elif cls == "SuiteTeardown":
                        suite_teardown = getattr(it, "name", "") or ""
                    elif isinstance(it, VariableSection):
                        for st in it.body:
                            nm, vals = getattr(st, "name", None), getattr(st, "value", None)
                            if nm and vals:
                                suite_consts[str(nm).strip("${}")] = str(vals)
                    elif isinstance(it, TestCase):
                        tests.append(it)
            for t in tests:
                rc = render_case(t, tmpl, suite_consts)
                rc.path = str(f.relative_to(root))
                _strip_tcid(rc)
                rc.setup = suite_setup
                rc.teardown = suite_teardown
                # raw_tags = []
                # for st in t.body:
                #     if isinstance(st, Tags):
                #         raw_tags += [tt.value.strip() for tt in st.tokens if tt.type == "ARGUMENT"]
                #rc.tags = raw_tags
                # meta = _split_tags(raw_tags)
                # rc.requirements = sorted(set(meta["req"]))
                # rc.priority = meta["priority"] or ""
                # rc.test_type = meta["type"] or ""
                # rc.level = (meta["level"] or "system").lower()
                # if meta["tcid"]:
                #     rc.tcid = meta["tcid"]
                out.append(rc)
    return out


def score(cases: List[RenderCase]) -> Counter:
    st = Counter()
    for c in cases:
        if c.blocked:
            st["控制流" if "控制流" in c.blocked else "无动作/模板"] += 1
            continue
        bad = [s for s in c.steps if not s.ok]
        if bad:
            st["有步骤但预期结果不可渲染"] += 1
            st["__why:" + bad[0].reason.split(":")[0]] += 1
        elif len(c.steps) == 1 and not c.steps[0].expected:
            st["单步无断言"] += 1
        else:
            st["完全可渲染"] += 1
    return st


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="render_steps", description=__doc__)
    ap.add_argument("root")
    ap.add_argument("--out")
    ap.add_argument("--json", help="把渲染结果写成 JSON，供同步工具消费")
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--dirs", nargs="*", help="用例目录（默认 CAN/UART/Manual）")
    a = ap.parse_args(argv)
    root = Path(a.root).expanduser().resolve()
    cases = collect(root, a.dirs)
    st = score(cases)
    print(f"用例总数 {len(cases)}")
    for k, v in st.most_common():
        if k.startswith("__why"):
            print(f"      └ {k[6:]:<22} {v}")
        else:
            print(f"  {k:<24} {v:>4}  ({v / len(cases):.0%})")

    if a.json:
        Path(a.json).parent.mkdir(parents=True, exist_ok=True)
        Path(a.json).write_text(
            json.dumps([c.to_dict() for c in cases], ensure_ascii=False, indent=1),
            encoding="utf-8")
        print(f"JSON → {a.json}")

    if a.stats or not a.out:
        return 0

    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    wb = Workbook(); ws = wb.active; ws.title = "Rendered"
    ws.append(["用例", "TestCaseID", "步骤", "操作", "预期结果", "状态", "阻断原因", "来源关键词"])
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF"); c.fill = PatternFill("solid", fgColor="4A4A4A")
    for c in cases:
        if c.blocked:
            ws.append([c.name, c.tcid, "", "", "", "阻断", c.blocked, c.path]); continue
        for s in c.steps:
            ws.append([c.name, c.tcid, s.no, s.action, s.expected or "（待补写）",
                       "OK" if s.ok else "待补写", s.reason, s.source_kw])
    for col, w in zip("ABCDEFGH", [46, 14, 6, 56, 42, 8, 40, 30]):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A2"
    wb.save(a.out)
    print(f"XLSX → {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
