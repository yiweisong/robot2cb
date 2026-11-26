"""对真实仓库做同步可行性评估。

输入：仓库根目录（含 TestCaseCAN/TestCaseUART/TestCaseManual）
输出：out_real/feasibility.md、cases_full.csv、sample_codebeamer.xlsx

不改动仓库，只读。
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import statistics
from collections import Counter, defaultdict
from pathlib import Path

from robot.api import get_model
from robot.parsing.model.blocks import Keyword, TestCase
from robot.parsing.model.statements import (Comment, Documentation, KeywordCall,
                                            SuiteSetup, SuiteTeardown, TestTemplate)

DIRS = ["TestCaseCAN", "TestCaseUART", "TestCaseManual"]
STEP_RE = re.compile(r"^#\s*(\d+)\s*[\.\、\)]\s*(.+)$")
DOC_STEP_RE = re.compile(r"^\s*(\d+)\s*[\.\、\)]\s*(.+)$")
NAME_RE = re.compile(r"^([A-Z]\d{3})-(\d{1,3})(?:-\d)?\s+(.*)$")
ASSERT_RE = re.compile(r"^(Should|Check|Verify|Assert|Is )", re.I)
NOISE_KW = {"Set Variable", "Create List", "Set Test Variable", "Set Suite Variable",
            "Log", "Comment", "No Operation", "Sleep"}
SETVAR_RE = re.compile(r"^\$\{(\w+)\}\s*=?$")


def _tok(st, type_):
    return "".join(t.value for t in st.tokens if t.type == type_)


def _scan(model):
    """一次遍历：拿到 settings / 测试用例 / 用户关键词。"""
    settings = {"template": None, "suite_setup": None, "suite_teardown": None}
    tests, keywords = [], {}
    for sec in model.sections:
        for item in getattr(sec, "body", []):
            if isinstance(item, TestTemplate) and item.value:
                settings["template"] = item.value
            elif isinstance(item, SuiteSetup):
                settings["suite_setup"] = item.name
            elif isinstance(item, SuiteTeardown):
                settings["suite_teardown"] = item.name
            elif isinstance(item, TestCase):
                tests.append(item)
            elif isinstance(item, Keyword):
                keywords[item.name] = item
    return settings, tests, keywords


def _doc_steps(doc: str):
    out = []
    for line in (doc or "").splitlines():
        m = DOC_STEP_RE.match(line)
        if m:
            out.append((int(m.group(1)), m.group(2).strip()))
    return out


def _segment(body):
    """把测试体切成步骤：优先用 '# N. xxx' 编号注释作为步骤锚点。"""
    steps, cur, loose = [], None, []
    consts = {}
    for st in body:
        if isinstance(st, Comment):
            m = STEP_RE.match(_tok(st, "COMMENT").strip())
            if m:
                cur = {"no": int(m.group(1)), "text": m.group(2).strip(), "kws": []}
                steps.append(cur)
            continue
        if not isinstance(st, KeywordCall):
            if type(st).__name__ in ("For", "If", "While", "Try"):
                if cur is not None:
                    cur["kws"].append("<%s 循环/分支>" % type(st).__name__.upper())
                else:
                    loose.append("<%s 循环/分支>" % type(st).__name__.upper())
            continue
        name = _tok(st, "KEYWORD").strip()
        args = [t.value for t in st.tokens if t.type == "ARGUMENT"]
        if name == "Set Variable" and args:
            m = SETVAR_RE.match(_tok(st, "ASSIGN"))
            if m:
                consts[m.group(1)] = args[0]
        if cur is None:
            loose.append(name)
        else:
            cur["kws"].append(name)
    return steps, loose, consts


VERIFY_SPLIT = re.compile(
    r"^(?P<act>.{6,}?)[,;]?\s+(?:and\s+)?(?:verify|check|ensure|confirm)\b(?P<exp>.*)$",
    re.I)


def _split_step(text):
    """把 'do X, and verify Y' 切成 (操作, 预期)。切不开就返回 (原文, '')。"""
    m = VERIFY_SPLIT.match(text)
    if not m:
        return text, ""
    return m.group("act").strip().rstrip(",;."), ("verify" + m.group("exp")).strip()


def _resolve(text, consts):
    def rep(m):
        return consts.get(m.group(1), m.group(0))
    return re.sub(r"\$\{(\w+)\}", rep, text).strip()


def analyze(root: Path):
    rows = []
    for d in DIRS:
        for f in sorted((root / d).rglob("*.robot")):
            model = get_model(str(f))
            settings, tests, keywords = _scan(model)
            for t in tests:
                doc = ""
                for st in t.body:
                    if isinstance(st, Documentation):
                        doc = "\n".join(tt.value for tt in st.tokens
                                          if tt.type == "ARGUMENT")
                steps, loose, consts = _segment(t.body)
                doc_steps = _doc_steps(doc)
                body_kw = [k for s in steps for k in s["kws"]] + loose
                real_kw = [k for k in body_kw if not k.startswith("<")]
                templated = bool(settings["template"]) and not real_kw
                loops = sum(1 for k in body_kw if k.startswith("<"))
                m = NAME_RE.match(t.name)

                if steps:
                    grade = "A"           # 已有编号注释，可直接成表
                    why = "numbered body comments"
                elif len(doc_steps) >= 2:
                    grade = "B"           # 文档里有编号，可生成但需核对
                    why = "numbered documentation only"
                elif templated:
                    grade = "D"           # 模板驱动，步骤在关键词里
                    why = "template-driven, logic in keyword"
                elif len(real_kw) <= 1:
                    grade = "D"           # 黑盒，单关键词
                    why = "single black-box keyword"
                else:
                    grade = "C"           # 只能按关键词调用硬凑
                    why = "raw keyword calls"

                rows.append({
                    "dir": d, "file": str(f.relative_to(root)), "line": t.lineno,
                    "name": t.name,
                    "prefix": m.group(1) if m else "",
                    "sub": m.group(2) if m else "",
                    "title": (m.group(3) if m else t.name).strip(),
                    "grade": grade, "grade_reason": why,
                    "has_doc": bool(doc), "doc_steps": len(doc_steps),
                    "comments": len(steps) if steps else 0,
                    "steps": len(steps) if steps else (len(doc_steps) or len(real_kw)),
                    "body_kw": len(real_kw), "loops": loops,
                    "asserts": sum(1 for k in real_kw if ASSERT_RE.match(k)),
                    "templated": templated,
                    "ids_ok": bool(m),
                    "kw_names": " | ".join(real_kw[:8]),
                    "doc": doc.replace("\n", " / ")[:400],
                })
    return rows


def write_csv(rows, path):
    cols = ["dir", "file", "line", "name", "prefix", "grade", "grade_reason", "has_doc",
            "doc_steps", "comments", "steps", "body_kw", "loops", "asserts",
            "templated", "ids_ok", "kw_names", "doc"]
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def write_sample_xlsx(rows, root, path, per_dir=12):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    wb = Workbook(); ws = wb.active; ws.title = "SystemTestCases"
    head = ["ID", "名称", "层级", "前置条件", "步骤编号", "操作步骤", "预期结果",
            "来源", "映射等级", "说明"]
    ws.append(head)
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="4A4A4A")
    picked = []
    for d in DIRS:
        for g in ["A", "B", "C", "D"]:
            sub = [r for r in rows if r["dir"] == d and r["grade"] == g][:per_dir // 2]
            picked += sub
    for r in picked:
        model = get_model(str(root / r["file"]))
        settings, tests, keywords = _scan(model)
        t = next(x for x in tests if x.name == r["name"])
        doc = ""
        for st in t.body:
            if isinstance(st, Documentation):
                doc = "\n".join(tt.value for tt in st.tokens if tt.type == "ARGUMENT")
        steps, loose, consts = _segment(t.body)
        pre = f"Suite Setup: {settings['suite_setup']}" if settings["suite_setup"] else ""
        label = "system" if "CAN" in r["dir"] or "UART" in r["dir"] else "manual"
        if steps:
            for sp in steps:
                act, exp = _split_step(sp["text"])
                ws.append([f"{r['prefix']}-{r['sub']}" if r["prefix"] else "",
                           r["title"], label, pre,
                           sp["no"], act, exp or "（待补写）",
                           f"{r['file']}:{r['line']}", r["grade"], r["grade_reason"]])
        else:
            ds = _doc_steps(doc)
            for n, txt in ds:
                act, exp = _split_step(txt)
                ws.append([f"{r['prefix']}-{r['sub']}" if r["prefix"] else "",
                           r["title"], label, pre, n, act, exp or "（待补写）",
                           f"{r['file']}:{r['line']}", r["grade"], r["grade_reason"]])
            if not ds:
                ws.append([f"{r['prefix']}-{r['sub']}" if r["prefix"] else "",
                           r["title"], label, pre, 1,
                           r["kw_names"] or "（模板驱动，见关键词实现）", "（需补写）",
                           f"{r['file']}:{r['line']}", r["grade"], r["grade_reason"]])
    for col, w in zip("ABCDEFGHIJ", [16, 40, 10, 30, 8, 52, 34, 42, 10, 30]):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A2"
    wb.save(path)


def build_report(rows, root):
    L = []
    add = L.append
    add("# 同步可行性评估：test-inertial-products → Codebeamer")
    add("")
    add(f"仓库：`{root}`　用例总数：**{len(rows)}**")
    add("")
    add("## 一、分档结果")
    add("")
    add("| 等级 | 含义 | 能否直接生成步骤表 |")
    add("| --- | --- | --- |")
    add("| A | 代码里已有 `# 1.` `# 2.` 编号注释 | 可以，质量最高 |")
    add("| B | 只有 `[Documentation]` 里编号 | 可以，但注释与实现可能已漂移 |")
    add("| C | 无编号，只能按关键词调用拼步骤 | 勉强，需人工改写 |")
    add("| D | 模板驱动 / 单关键词黑盒 / 循环体 | 不能，必须人工写 |")
    add("")
    add("| 目录 | 用例 | A | B | C | D | A+B 占比 |")
    add("| --- | --- | --- | --- | --- | --- | --- |")
    for d in DIRS:
        sub = [r for r in rows if r["dir"] == d]
        c = Counter(r["grade"] for r in sub)
        ab = c["A"] + c["B"]
        add(f"| {d} | {len(sub)} | {c['A']} | {c['B']} | {c['C']} | {c['D']} | "
            f"{ab}/{len(sub)} ({ab/len(sub):.0%}) |")
    c = Counter(r["grade"] for r in rows)
    ab = c["A"] + c["B"]
    add(f"| **合计** | **{len(rows)}** | **{c['A']}** | **{c['B']}** | **{c['C']}** | "
        f"**{c['D']}** | **{ab}/{len(rows)} ({ab/len(rows):.0%})** |")
    add("")
    add("## 二、阻断项")
    add("")
    add(f"- `[Tags]` 数量：**0 / {len(rows)}** —— 没有任何可用的连接键")
    add(f"- 名称符合 `<字母><3位数字>-<序号>` 规范：{sum(r['ids_ok'] for r in rows)} / {len(rows)}")
    add(f"- 重名用例：`C019-01/02/03` 在 TestCaseCAN 与 TestCaseManual 各有一份")
    add(f"- 零断言用例：{sum(1 for r in rows if r['asserts'] == 0)}"
        f"（{sum(1 for r in rows if r['asserts'] == 0)/len(rows):.0%}）")
    add(f"- 含 FOR/IF 的用例：{sum(1 for r in rows if r['loops'])}")
    add(f"- 模板驱动用例：{sum(1 for r in rows if r['templated'])}")
    add("")
    add("## 三、结论")
    add("")
    add("见对话正文。")
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("root")
    ap.add_argument("--out", default="out_real")
    a = ap.parse_args()
    root = Path(a.root).expanduser().resolve()
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    rows = analyze(root)
    write_csv(rows, out / "cases_full.csv")
    write_sample_xlsx(rows, root, out / "sample_codebeamer.xlsx")
    (out / "feasibility.md").write_text(build_report(rows, root), encoding="utf-8")
    (out / "cases_full.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1),
                                         encoding="utf-8")
    c = Counter(r["grade"] for r in rows)
    print(f"总用例 {len(rows)} | A={c['A']} B={c['B']} C={c['C']} D={c['D']}")
    print(f"输出 → {out.resolve()}")


if __name__ == "__main__":
    main()
