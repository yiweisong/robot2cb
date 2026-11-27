"""robot2cb sync —— 把渲染好的测试步骤同步到 Codebeamer。

  python -m robot2cb schema  --tracker 12345
  python -m robot2cb fetch   --tracker 12345
  python -m robot2cb plan    --repo /path/to/repo --tracker 12345
  python -m robot2cb push    --repo /path/to/repo --tracker 12345 --apply
  python -m robot2cb verify  --tracker 12345
  python -m robot2cb status

地址与凭据走环境变量：CB_URL / CB_USER / CB_PASSWORD / CB_TOKEN / CB_INSECURE
默认 dry-run，只有 --apply 才发写请求。
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

from .cb_client import CBConfig, CBError, CodebeamerClient
from .cb_schema import TrackerSchema, merge_details, needs_detail
from .publish import (Outcome, Publisher, Snapshot, build_payload, content_hash,
                      parse_marker, plan, result_markdown)
from .render import collect
from .sync import load_state, report_markdown, save_state


def _git_commit() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"],
                                       stderr=subprocess.DEVNULL, text=True).strip()
    except Exception:
        return ""


def _client(args, dry_run: bool) -> CodebeamerClient:
    cfg = CBConfig.from_env(base_url=args.url, username=args.user,
                            password=args.password, timeout=args.timeout,
                            ca_bundle=getattr(args, "ca_bundle", None))
    if args.insecure:
        cfg.verify_ssl = False
    return CodebeamerClient(cfg, dry_run=dry_run,
                            audit_path=Path(args.out) / "audit.jsonl")


def _raw_fields(args, client: CodebeamerClient) -> list:
    """拿字段定义。/fields 给的是引用，真正的 type / valueModel / columns 要逐个补。

    少这一步的后果不是报错，是静默判错：TableField 被当成普通文本字段，
    写进去的 HTML 表格 CB 会照单全收，界面里显示成一坨。
    """
    raw = client.get_tracker_fields(args.tracker)
    todo = needs_detail(raw)
    if not todo:
        return raw
    print(f"字段列表只给了引用（type=FieldReference），补详情 {len(todo)} 个 …",
          file=sys.stderr)
    details, failed = [], []
    for i, fid in enumerate(todo, 1):
        try:
            details.append(client.get_tracker_field(args.tracker, fid))
        except CBError as e:
            failed.append((fid, e.message))
        if i % 10 == 0:
            print(f"  … {i}/{len(todo)}", file=sys.stderr)
    for fid, msg in failed:
        print(f"  ! 字段 {fid} 详情取不到：{msg}", file=sys.stderr)
    return merge_details(raw, details)


def _schema(args, client: CodebeamerClient) -> TrackerSchema:
    path = Path(args.out) / "cb_schema.json"
    if args.cached and path.exists():
        sch = TrackerSchema.load(path)
        if sch:
            return sch
    sch = TrackerSchema.resolve_from(args.tracker, _raw_fields(args, client))
    sch.save(path)
    return sch


def _snapshot(args, client: CodebeamerClient, sch: TrackerSchema) -> Snapshot:
    items = client.list_items(args.tracker, limit=args.max_items)
    snap = Snapshot.from_items(items, sch)
    payload = {
        "tracker_id": args.tracker,
        "fetched_at": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
        "count": len(snap.items),
        "items": snap.items,
    }
    path = Path(args.out) / "cb_snapshot.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return snap


def _cases(args):
    root = Path(args.repo).expanduser().resolve()
    cases = collect(root, args.dirs)
    usable = [c for c in cases if c.tcid]
    dups = {k for k, v in Counter(c.tcid for c in usable).items() if v > 1}
    if dups:
        print(f"!! TestCaseID 重复，已排除 {len(dups)} 个：{sorted(dups)[:8]}", file=sys.stderr)
        usable = [c for c in usable if c.tcid not in dups]
    blocked = [c for c in usable if c.blocked or not c.steps]
    with_steps = [c for c in usable if not c.blocked and c.steps]
    ready = [c for c in with_steps if c.renderable]
    partial = [c for c in with_steps if not c.renderable]
    if getattr(args, "include_partial", False):
        ready = with_steps
    return cases, ready, partial, blocked, dups


# --------------------------------------------------------------------------- 子命令
def cmd_schema(args) -> int:
    client = _client(args, dry_run=True)
    try:
        raw = _raw_fields(args, client)
    except ValueError as e:
        print(f"\n[配置错误] {e}", file=sys.stderr)
        return 2
    except CBError as e:
        print(f"读取 tracker 字段失败：{e.message}", file=sys.stderr)
        return 2
    sch = TrackerSchema.resolve_from(args.tracker, raw)
    sch.save(Path(args.out) / "cb_schema.json")
    (Path(args.out) / "field_map.md").write_text(sch.markdown() + "\n", encoding="utf-8")
    print(sch.markdown())
    for w in sch.warnings():
        print("WARN", w)
    blockers = sch.blockers()
    for b in blockers:
        print("BLOCK", b)
    print(f"\n共 {len(sch.fields)} 个字段，解析成功 {len(sch.resolved)} 个")
    return 2 if blockers else 0


def cmd_fetch(args) -> int:
    client = _client(args, dry_run=True)
    sch = _schema(args, client)
    snap = _snapshot(args, client, sch)
    print(f"拉到 {len(snap.items)} 条带 TestCaseID 的记录 → {Path(args.out) / 'cb_snapshot.json'}")
    return 0


def cmd_plan(args) -> int:
    client = _client(args, dry_run=True)
    sch = _schema(args, client)
    blockers = sch.blockers()
    for b in blockers:
        print("BLOCK", b, file=sys.stderr)
    snap = _snapshot(args, client, sch) if args.tracker else Snapshot()
    _, ready, partial, blocked, dups = _cases(args)
    state = load_state(Path(args.state))
    rep = plan(ready, state, snap)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    sample = [build_payload(c, sch, args.commit, include_status=True) for c in ready[:3]]
    (out / "plan_payload_sample.json").write_text(
        json.dumps(sample, ensure_ascii=False, indent=2), encoding="utf-8")
    md = report_markdown(rep, [])
    md += (f"\n## 可同步用例\n\n"
           f"- 完全可渲染（默认同步范围）：{len(ready)} 条\n"
           f"- 部分可渲染（预期结果待补写，需 --include-partial）：{len(partial)} 条\n"
           f"- 无法同步（控制流 / 无步骤 / 无 TestCaseID / 重复）：{len(blocked) + len(dups)} 条\n"
           f"- 本轮计划创建 {len(rep.new)}，更新 {len(rep.changed_in_code)}\n")
    (out / "sync_report.md").write_text(md, encoding="utf-8")
    print(rep.summary())
    print(f"报告 → {out / 'sync_report.md'}")
    return 2 if blockers else 0


def cmd_push(args) -> int:
    apply = bool(args.apply)
    client = _client(args, dry_run=not apply)
    sch = _schema(args, client)
    blockers = sch.blockers()
    if blockers:
        print("字段映射不完整，或存在未覆盖的必填字段：", file=sys.stderr)
        for b in blockers:
            print("  -", b, file=sys.stderr)
        print("先跑 `schema` 修好 field_map，再推送。", file=sys.stderr)
        return 2

    snap = _snapshot(args, client, sch)
    cases, ready, partial, blocked, dups = _cases(args)
    state = load_state(Path(args.state))
    rep = plan(ready, state, snap)

    print(rep.summary())
    # 阈值只针对「本次真的会新建的条数」：--limit 1 时不该因为计划总量 81 被拦下
    will_new = len(rep.new) if not args.limit else min(len(rep.new), args.limit)
    if will_new > args.max_new and not args.force:
        print(f"\n中止：本次要新建 {will_new} 条（计划共 {len(rep.new)} 条），"
              f"超过阈值 {args.max_new}。", file=sys.stderr)
        print("这类量级通常意味着 TestCaseID 不稳或目录选错了。确认无误后加 --force。", file=sys.stderr)
        return 3
    if not apply:
        print("\n[DRY-RUN] 没有写任何数据。确认无误后加 --apply。")

    publisher = Publisher(client, sch, args.tracker, state,
                          Path(args.state), Path(args.out) / "journal.jsonl",
                          commit=args.commit, dry_run=not apply, snapshot=snap,
                          new_status=args.new_status or "")
    only = args.only.split(",") if args.only else None
    outcomes: list[Outcome] = publisher.run(rep, limit=args.limit, only=only,
                                            no_resume=args.no_resume)

    md = result_markdown(rep, outcomes, sch, client.stats.as_dict(), dry_run=not apply)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "sync_result.md").write_text(md, encoding="utf-8")
    if apply:
        save_state(Path(args.state), state)

    written = [o for o in outcomes if o.ok and not o.skipped and o.op != "adopt"]
    adopted = [o for o in outcomes if o.ok and o.op == "adopt"]
    resumed = [o for o in outcomes if o.skipped]
    failed = [o for o in outcomes if not o.ok]
    print(f"\n{'模拟' if not apply else '实际'}写入 {len(written)} 条 · "
          f"接管 {len(adopted)} 条 · 续跑跳过 {len(resumed)} 条 · 失败 {len(failed)} 条")
    total = publisher.todo_total
    if total > len(outcomes):
        why = f"（--limit {args.limit}）" if args.limit else "（--only）"
        print(f"注意：本轮只处理 {len(outcomes)}/{total} 条{why}，其余留到下次。")
    if publisher.ignored_journal:
        print(f"提示：journal 里有 {publisher.ignored_journal} 条记录不可信"
              f"（dry-run 或没有 item_id），已忽略并重新纳入本轮。")
    if publisher.dropped:
        print(f"跳过不可写字段：{', '.join(sorted(publisher.dropped))} "
              f"— 这些字段的值是引用/选项，需要人工填。")
    if apply and resumed and not written and not adopted and not failed:
        print("提示：本轮全部命中「续跑跳过」，一条都没写。"
              "若确认这些条目并未真正落库，加 --no-resume 重跑一次。")
    for o in failed[:10]:
        print(f"  FAIL {o.tcid} [{o.op}] {o.detail}")
    print(f"请求 {client.stats.requests} 次（重试 {client.stats.retries}，"
          f"限流 {client.stats.throttled}）")
    print(f"结果 → {out / 'sync_result.md'}")
    return 1 if failed else 0


def cmd_verify(args) -> int:
    client = _client(args, dry_run=True)
    sch = _schema(args, client)
    snap = _snapshot(args, client, sch)
    state = load_state(Path(args.state))
    _, ready, _, _, _ = _cases(args) if args.repo else (None, [], [], [], set())
    drift, missing = [], []
    for c in ready:
        entry = state.get("items", {}).get(c.tcid)
        if not entry:
            continue
        tool = snap.get(c.tcid)
        if not tool:
            missing.append(c.tcid)
        elif tool.get("version") != entry.get("version") or \
                (tool.get("hash") and tool["hash"] != entry.get("hash")):
            drift.append((c.tcid, entry.get("version"), tool.get("version"),
                          entry.get("hash"), tool.get("hash")))
    print(f"校验 {len(ready)} 条：一致 {len(ready) - len(drift) - len(missing)} · "
          f"漂移 {len(drift)} · 缺失 {len(missing)}")
    for row in drift[:20]:
        print(f"  DRIFT {row[0]} 基线 v{row[1]}/{row[3]} → 工具 v{row[2]}/{row[4]}")
    for s in missing[:20]:
        print(f"  MISSING {s}")
    return 1 if (drift or missing) else 0


def cmd_status(args) -> int:
    state = load_state(Path(args.state))
    items = state.get("items", {})
    print(f"基线：{len(items)} 条 → {args.state}")
    journal = Path(args.out) / "journal.jsonl"
    if journal.exists():
        recs = [json.loads(x) for x in journal.read_text(encoding="utf-8").splitlines() if x.strip()]
        print(f"日志：{len(recs)} 条，最近：")
        for r in recs[-5:]:
            print(f"  {r.get('ts')} {r.get('op'):<7} {r.get('tcid'):<14} "
                  f"v{r.get('version')} ok={r.get('ok')}")
    return 0


# --------------------------------------------------------------------------- 入口
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="robot2cb", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="out", help="输出目录（默认 out）")
    ap.add_argument("--state", default=None, help="基线状态文件（默认 <out>/state.json）")
    ap.add_argument("--url", default=None, help="CB 地址，如 https://cb.example.com/cb")
    ap.add_argument("--user", default=None)
    ap.add_argument("--password", default=None)
    ap.add_argument("--insecure", action="store_true",
                    help="跳过 TLS 校验（自签名证书；仅内网调试用）")
    ap.add_argument("--ca-bundle", default=None,
                    help="自签名证书的 PEM 路径，配合完整校验使用（等价 CB_CA_BUNDLE）")
    ap.add_argument("--timeout", type=float, default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p, need_tracker=True):
        if need_tracker:
            p.add_argument("--tracker", type=int, required=True, help="Codebeamer tracker id")
        p.add_argument("--repo", required=True, help="测试代码仓库根目录")
        p.add_argument("--dirs", nargs="*", help="用例目录，默认 CAN/UART/Manual")
        p.add_argument("--commit", default=None)
        p.add_argument("--max-items", type=int, default=20000)
        p.add_argument("--cached", action="store_true", default=True, help="复用已缓存的字段表")

    p = sub.add_parser("schema", help="解析 tracker 字段并生成 field_map.md")
    p.add_argument("--tracker", type=int, required=True)
    p.set_defaults(func=cmd_schema)

    p = sub.add_parser("fetch", help="拉取工具侧现状做快照")
    p.add_argument("--tracker", type=int, required=True)
    p.add_argument("--max-items", type=int, default=20000)
    p.add_argument("--cached", action="store_true", default=True, help="复用已缓存的字段表")
    p.set_defaults(func=cmd_fetch)

    p = sub.add_parser("plan", help="只算差异，不写")
    common(p)
    p.add_argument("--include-partial", action="store_true")
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("push", help="推送（默认 dry-run）")
    common(p)
    p.add_argument("--apply", action="store_true", help="真正写入 Codebeamer")
    p.add_argument("--limit", type=int, default=None, help="本次最多处理多少条")
    p.add_argument("--only", default=None, help="只处理这些 TestCaseID，逗号分隔")
    p.add_argument("--max-new", type=int, default=100, help="单次新建上限，超过中止")
    p.add_argument("--include-partial", action="store_true",
                   help="同时推送预期结果待补写的用例")
    p.add_argument("--force", action="store_true", help="忽略新建量阈值")
    p.add_argument("--no-resume", action="store_true",
                   help="忽略 journal，全部重做（怀疑续跑误判时用）")
    p.add_argument("--new-status", default=None,
                   help="新建条目时置为指定状态（默认不发，交给 CB 的默认状态）")
    p.set_defaults(func=cmd_push)

    p = sub.add_parser("verify", help="写入后回读校验")
    p.add_argument("--tracker", type=int, required=True)
    p.add_argument("--repo", default=".")
    p.add_argument("--dirs", nargs="*")
    p.add_argument("--max-items", type=int, default=20000)
    p.add_argument("--cached", action="store_true", default=True, help="复用已缓存的字段表")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("status", help="查看基线与日志")
    p.set_defaults(func=cmd_status)
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if not args.state:
        args.state = str(Path(args.out) / "state.json")
    if hasattr(args, "commit"):
        args.commit = getattr(args, "commit", None) or _git_commit()
    try:
        return args.func(args)
    except ValueError as e:
        print(f"\n[配置错误] {e}", file=sys.stderr)
        return 2
    except CBError as e:
        if e.status == 0 or e.is_auth():
            # 连不上 / TLS 不过 / 认证被拒：还没进入业务，属于阻塞
            print(f"\n[阻塞] {e.message}", file=sys.stderr)
            if e.url:
                print(f"       目标: {e.url}", file=sys.stderr)
            return 2
        raise


if __name__ == "__main__":
    sys.exit(main())
