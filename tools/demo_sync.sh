#!/usr/bin/env bash
# 端到端演练：本地假 Codebeamer + 真实仓库副本。
#   bash tools/demo_sync.sh            # 全流程
# 依赖：.venv 里有 robotframework / openpyxl
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
REPO="${REPO:-/tmp/r2cb_demo/repo}"
OUT="${OUT:-/tmp/r2cb_cb}"
PORT="${PORT:-8765}"
export CB_URL="http://127.0.0.1:${PORT}/cb/api" CB_USER=mock CB_PASSWORD=mock
PY="$ROOT/.venv/bin/python"
CB="$PY -m robot2cb --out $OUT"

say() { printf "\n\033[1m== %s ==\033[0m\n" "$*"; }

say "0. 起假服务 + 重置"
pkill -f "tools/mock_codebeamer.py" 2>/dev/null
sleep 0.3
"$PY" "$ROOT/tools/mock_codebeamer.py" --port "$PORT" >/tmp/mock.log 2>&1 &
sleep 1
rm -rf "$OUT"
[ -d "$REPO" ] || { echo "缺少仓库副本：$REPO"; exit 1; }

say "1. 解析 tracker 字段"
$CB schema --tracker 42 | tail -6

say "2. 计划（只读）"
$CB plan --repo "$REPO" --tracker 42 2>&1 | tail -3

say "3. 首次推送（默认阈值会拦，这里放开）"
$CB push --repo "$REPO" --tracker 42 --apply --max-new 300 2>&1 | tail -4

say "3.5 步骤确实进了 TableField（不是一段富文本）"
$PY - "$PORT" <<'PY'
import base64, json, sys, urllib.request
port = sys.argv[1]
req = urllib.request.Request(f"http://127.0.0.1:{port}/cb/api/v3/items/5000")
req.add_header("Authorization", "Basic " + base64.b64encode(b"mock:mock").decode())
it = json.load(urllib.request.urlopen(req))
tbl = [f for f in it["customFields"] if f["fieldId"] == 1000000]
if not tbl:
    print("  !! 没有表字段"); sys.exit(1)
rows = tbl[0].get("values") or tbl[0].get("value") or []
print(f"  {it['name']}  行数={len(rows)}")
for r in rows[:3]:
    c = {x["fieldId"]: x["value"] for x in r}
    print(f"    action={c.get(1000001)!r}  expected={c.get(1000002)!r}  critical={c.get(1000003)}")
print("  description 里还有 HTML 表:", "<table" in it["description"])
PY

say "4. 幂等：原样再推一次"
$CB push --repo "$REPO" --tracker 42 --apply --max-new 300 2>&1 | tail -4

say "5. 制造四种状态：代码改了 / 工具里被改 / 双侧都改 / 代码里删了"
$PY - "$REPO" <<'PY'
import sys
from pathlib import Path
f = Path(sys.argv[1]) / "TestCaseCAN/C001-DefaultValueTest.robot"
s = f.read_text(encoding="utf-8")
s = s.replace("value is 0x01.\n    ${expected}    Set Variable    ${0x01}",
              "value is 0x02.\n    ${expected}    Set Variable    ${0x02}")
s = s.replace("value is 0x19.\n    ${expected}=    Set Variable    ${0x19}",
              "value is 0x1A.\n    ${expected}=    Set Variable    ${0x1A}")
f.write_text(s, encoding="utf-8")
PY
curl -s -X POST "http://127.0.0.1:${PORT}/__control" -d '{"touch":"C001-02"}' >/dev/null
curl -s -X POST "http://127.0.0.1:${PORT}/__control" -d '{"touch":"C001-03"}' >/dev/null
mv "$REPO/TestCaseUART/U012-Sampling Counter Test.robot" /tmp/r2cb_removed/ 2>/dev/null
$CB plan --repo "$REPO" --tracker 42 2>&1 | tail -2

say "6. 带着限流推送：429 由客户端退避重试"
curl -s -X POST "http://127.0.0.1:${PORT}/__control" -d '{"fail_next":2,"status":429,"retry_after":1}' >/dev/null
$CB push --repo "$REPO" --tracker 42 --apply --max-new 300 2>&1 | tail -5

say "7. 写入瞬间被同事改过：409 不重试、不覆盖"
$PY - "$REPO" <<'PY'
import sys
from pathlib import Path
f = Path(sys.argv[1]) / "TestCaseCAN/C001-DefaultValueTest.robot"
s = f.read_text(encoding="utf-8").replace("value is 0x02.\n    ${expected}    Set Variable    ${0x02}",
                                          "value is 0x03.\n    ${expected}    Set Variable    ${0x03}")
f.write_text(s, encoding="utf-8")
PY
curl -s -X POST "http://127.0.0.1:${PORT}/__control" -d '{"conflict_next":true}' >/dev/null
set -o pipefail
$CB push --repo "$REPO" --tracker 42 --apply --max-new 300 2>&1 | tail -5
echo "退出码：${PIPESTATUS[0]}（1 表示有失败项，CI 可直接用这个卡门）"
set +o pipefail

say "8. 基线丢失时会「接管」而不是造重复条目"
$PY - "$OUT" <<'PY'
import json, sys
from pathlib import Path
out = Path(sys.argv[1])
p = out / "state.json"
d = json.loads(p.read_text(encoding="utf-8"))
d["items"].pop("C021-001", None)          # 模拟基线丢了这条
p.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
j = out / "journal.jsonl"                 # 连日志也一起丢（真实场景里是同目录一起丢）
lines = [l for l in j.read_text(encoding="utf-8").splitlines() if '"C021-001"' not in l]
j.write_text("\n".join(lines) + "\n", encoding="utf-8")
PY
$CB push --repo "$REPO" --tracker 42 --apply --max-new 300 --only C021-001 2>&1 | tail -4
echo "adopt 日志条数：$(grep -c '"op": "adopt"' "$OUT/journal.jsonl" || true)"

say "9. 回读校验：报出工具侧被改过的那几条"
$CB verify --repo "$REPO" --tracker 42 2>&1 | head -4

say "10. 最终状态"
$CB status | head -6

# 曾经的 bug：dry-run 也往 journal 里记一条 ok=true，导致随后的 --apply 认为
# 「已写入过」直接跳过，表现为「计划 81 条、实际写入 0 条」。
say "11. 回归：dry-run 不写日志，随后的 --apply 必须真的写"
curl -s -X POST "http://127.0.0.1:${PORT}/__control" -d '{"reset":true}' >/dev/null
OUT2=/tmp/r2cb_cb_regress
rm -rf "$OUT2"
CB2="$PY -m robot2cb --out $OUT2"
$CB2 push --repo "$REPO" --tracker 42 --limit 1 --force 2>&1 | tail -3
echo "  dry-run 之后 journal 行数：$(cat "$OUT2/journal.jsonl" 2>/dev/null | wc -l | tr -d ' ')（应为 0）"
W=$($CB2 push --repo "$REPO" --tracker 42 --limit 1 --apply --force 2>&1 | tee /tmp/regress.log | grep "实际写入")
echo "  $W"
case "$W" in
  *"实际写入 1 条"*) echo "  ✓ 通过：--apply 真的写了 1 条" ;;
  *) echo "  !! 回归失败：--apply 没写任何东西"; exit 1 ;;
esac

pkill -f "tools/mock_codebeamer.py" 2>/dev/null
