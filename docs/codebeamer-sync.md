# 同步到 Codebeamer：runbook

把 `.robot` 渲染出的测试步骤写进 Codebeamer 的 Tracker: System Integration Test。
默认只读，`--apply` 才写；任何一次写入都留审计记录、可断点续跑、可回读校验。

```
.robot ──render──▶ 步骤/预期结果 ──plan──▶ 五态差异 ──push──▶ CB REST v3
                                      ▲                  │
                                 state.json ◀──────journal.jsonl
```

---

## 1. 六十秒上手（不需要真实 Codebeamer）

```bash
bash tools/demo_sync.sh        # 起假服务 → 建全量 → 幂等 → 四种漂移 → 429 → 409 → 接管 → 续跑回归
```

它会打印每一步的实际输出。假服务在 `tools/mock_codebeamer.py`，能注入 429、409、必填缺失，
用来在碰生产之前把流程和权限问题先排掉。

接真实实例：

```bash
export CB_URL=https://cb.example.com/cb/api     # 注意结尾是 /cb/api
export CB_USER='svc-robot2cb'                   # 该账号要在 Codebeamer 的 API User 组里
export CB_PASSWORD='...'
# 或者用 token：export CB_TOKEN='...'

python -m robot2cb schema --tracker 12345          # 解析字段，出 field_map.md
python -m robot2cb plan   --repo /path/to/repo --tracker 12345
python -m robot2cb push   --repo /path/to/repo --tracker 12345            # dry-run
python -m robot2cb push   --repo /path/to/repo --tracker 12345 --apply    # 真写
python -m robot2cb verify --repo /path/to/repo --tracker 12345
```

---

## 2. 子命令

| 命令 | 作用 | 写远端 |
| --- | --- | --- |
| `schema` | 拉 tracker 字段，按名字解析 fieldId，检查必填是否被覆盖 | 否 |
| `fetch` | 拉整表做快照（TestCaseID / 版本 / 我们写进去的指纹） | 否 |
| `plan` | 只算差异，输出 `sync_report.md` 和 3 条载荷样例 | 否 |
| `push` | 计划 + 执行，默认 dry-run | 仅 `--apply` |
| `verify` | 回读比对：版本或指纹不一致就报漂移 | 否 |
| `status` | 看基线条数与最近日志 | 否 |

常用参数：`--limit N`（这次只处理多少条）、`--only C001-01,C002-03`（白名单）、
`--max-new 50`（单次新建上限，只算本次真的会新建的）、`--include-partial`（连预期结果待补写的也推）、
`--cached`（复用字段缓存，离线跑 plan）、`--no-resume`（忽略 journal 全部重做）、
`--new-status "New"`（新建时置为指定状态；不给就用 CB 默认状态，别写死 `Draft`）。

`schema` 与 `push` 会先查 `/fields` 拿引用，再逐个查 `/fields/{fieldId}` 拿完整定义
（见 §3.2）。字段多时这一步要十几秒，之后 `--cached` 就不用了。

退出码：`0` 全部成功；`1` 有失败项（CI 可直接卡门）；`2` 字段映射/必填不满足；`3` 新建量超阈值被拦。

---

## 3. 字段怎么对上

`robot2cb/cb_schema.py` 里的 `DEFAULT_FIELD_MAP` 是唯一的配置点：逻辑名 → 候选字段名，按顺序匹配。

```python
"tcid":      ["TestCaseID", "Test Case ID", "TC ID", "测试编号", "用例编号"],
"steps":      ["Test Steps", "Test Procedure", "测试步骤", "步骤"],
...
```

`schema` 命令会把结果写成 `field_map.md`，一眼能看出哪个逻辑字段没匹配上、哪个必填字段没被覆盖。
**字段被改名时这里会直接报 BLOCK，而不是静默写空。**

只读字段（`需求追溯 / 优先级 / 测试类型 / 测试层级`）**永远不出现在载荷里**。
它们是人签过字的，写一次就把审计证据变成不可信数据。

新建时的状态名固定写 `Draft`。如果你们的 workflow 用的是别的名字（`New` / `Submitted`），
改 `publish.build_payload()` 里 `body["status"]` 一处；**不要**改成任何「已评审」状态。

### 3.1 steps 是 TableField 时

「测试步骤」在 CB 里通常是**表字段**（`TableField`），不是富文本。往这种字段里塞 HTML
不会报错，但界面会显示成一坨文本 —— 必须按行、按列写。

`cb_schema.py` 会连列一起解析：`STEP_COLUMN_MAP` 定义 4 个列逻辑名，先按
`legacyRestName` 精确匹配（`action` / `expectedResult` / `critical`），再退化到显示名。
`legacyRestName` 优先，因为显示名会被本地化成「操作」「预期结果」。

| 列逻辑名 | 典型 legacyRestName | 写入内容 |
| --- | --- | --- |
| `action` | `action` | 该步骤的关键字调用文本（**必填列，缺了直接 BLOCK**） |
| `expected` | `expectedResult` | 断言推导出的预期结果；为空写「（待补写）」 |
| `critical` | `critical` | 一律 `false` —— 是否关键步骤是人的判断，生成器不猜 |
| `row_id` | `id` | 不写（多为隐藏列，由 CB 自己维护） |

载荷形态：表字段的值是**行数组**，每行是若干 `FieldValue`，每格都要带 `fieldId` + `type`：

```json
{"fieldId": 1000000, "name": "Test Steps", "type": "TableFieldValue", "value": [
  [{"fieldId": 1000001, "name": "Action",          "type": "WikiTextFieldValue", "value": "上电"},
   {"fieldId": 1000002, "name": "Expected result", "type": "WikiTextFieldValue", "value": "指示灯变绿"},
   {"fieldId": 1000003, "name": "Critical",        "type": "BoolFieldValue",    "value": false}]
]}
```

**`type` 必须写值模型，不是字段类型。** 这是最容易踩的一脚：

| 位置 | 错 | 对 |
| --- | --- | --- |
| 表字段本身 | `"type": "TableField"` | `"type": "TableFieldValue"` |
| 文本单元格 | `"type": "WikiTextField"` | `"type": "WikiTextFieldValue"` |
| 布尔单元格 | `"type": "BoolField"` | `"type": "BoolFieldValue"` |
| 其它自定义字段 | `"type": "TextField"` | `"type": "TextFieldValue"` |

区别在于：`TableField` 是**字段定义**的类型，`TableFieldValue` 是**值模型**。
CB 按 `type` 做多态反序列化，写成字段类型会直接 400（有的版本只报一句
`Validation failed`，不说是哪个字段）。生成器现在按 `valueModel` 自动填，
`cb_schema.json` 里每个字段都记着它。

**形状梯度**。CB 文档只说「table 用简单的 FieldValue 数组」，但装这个数组的属性名
在 `value` / `values` 之间随版本摇摆过，部分版本还要求走
`PUT /v3/items/{id}/fields/tables/{tableFieldId}` 专用端点。所以写入时按梯度试：

1. `value` 内联（官方示例的写法）→ 2. `values` 内联 → 3. 不带表创建/更新，再用专用端点补写

只有第 1、2 步成功才说明属性名对了，会缓存进 `cb_schema.json` 的 `table_shape`，
下次直接命中、不再试错。全部被拒时才报错，并把四种尝试的原文一起打出来 ——
免得你只看到一句 `Validation failed`。

命中梯度时，description 里**不再**贴一份 HTML 步骤表：两份迟早不一致，而评审看的是表。

> **指纹升级提醒**：载荷形态变了，`publish.RENDER_VERSION` 从 1 升到 2。
> 第一次跑会看到所有条目都是「代码变更」并全量重写一遍 —— 这是一次性的，
> 之后恢复幂等。别以为是 state 丢了。

### 3.2 `/fields` 返回的是引用，不是定义

这一步不做，`steps` 永远识别不出是表字段 —— 而且**不报错**。

```bash
curl -u user:pass $CB/v3/trackers/145608/fields
# [{"id": 1000000, "name": "Test Steps", "type": "FieldReference", "trackerId": 145608}, ...]
```

注意 `type` 是 `"FieldReference"`：这是**引用**的意思，不是「引用型字段」。
真正的定义要逐个查：

```bash
curl -u user:pass $CB/v3/trackers/145608/fields/1000000
# {"id": 1000000, "name": "Test Steps", "type": "TableField",
#  "valueModel": "TableFieldValue", "columns": [...], "legacyRestName": "testSteps"}
```

只拿引用会得到三个错误结论：`type` 全是 `FieldReference`、`columns` 为空、
`mandatoryInStatuses` 全空（于是必填预检形同虚设）。生成器现在会自动判断并补详情：

```
字段列表只给了引用（type=FieldReference），补详情 12 个 …
```

代价是每个字段一次 GET，一次性成本；`--cached` 复用 `cb_schema.json` 就不再请求。

---

## 4. 五态判定与对应动作

| 状态 | 判据 | 动作 |
| --- | --- | --- |
| 新增 | 基线没有、工具里也没有 | 创建；状态由 `--new-status` 决定，不给就用 CB 默认状态 |
| 接管 | 基线没有、工具里已有同 TestCaseID | 内容一致只登记基线；不一致才更新。**绝不造重复条目** |
| 代码变更 | 指纹变了、工具版本没变 | 更新 code-owned 字段 |
| 工具侧已改 | 版本前进了、指纹没变 | **跳过**，报告里列出 |
| 冲突 | 两侧都变 | **跳过**，必须人工合并 |
| 代码中消失 | 基线有、代码里没有 | 只报告，**不删不改状态** |

判定同时用了 **版本号** 和 **指纹**：只看指纹会漏掉「改过又改回来」，只看版本会把评论也算成内容变更。

指纹存在两个地方：`state.json`（本地基线）和条目描述里的一段 HTML 注释
`<!-- r2cb:{"hash":"...","src":"file:line"} -->`（跟随记录走，换机器、换人都能认）。
所以基线文件丢了也能自愈——这就是「接管」那条存在的原因。

---

## 5. 安全阀

| 机制 | 防的是什么 |
| --- | --- |
| 默认 dry-run，`--apply` 才写 | 手滑跑错目录 |
| `--max-new 50` 超限中止 | 把整个仓库当新用例灌进去（通常是 TestCaseID 不稳） |
| 409 不重试、直接报失败 | 覆盖同事刚在工具里做的编辑 |
| 只写 code-owned 字段 | 冲掉需求追溯/优先级/评审状态 |
| 新建默认不给状态（`--new-status` 显式指定） | 写死 `Draft` 撞上不存在该状态的流程，整批 400 |
| 永不 delete，消失只报告 | 追溯链断裂 |
| 逐条错误隔离 + `journal.jsonl` | 第 87 条失败导致整批重来 |
| 每条请求写 `audit.jsonl` | 事后答不出「这条是谁改的」 |
| TestCaseID 重复直接排除 | 8 组编号冲突写进 CB 会串链 |

审计文件都是 JSONL，可以直接喂给日志系统：`out_cb/audit.jsonl`、`out_cb/journal.jsonl`。

---

## 6. 断点续跑

`journal.jsonl` 每真正写成功一条就追加一行（含 TestCaseID、指纹、itemId、版本）。
重跑时同一个 `(TestCaseID, 指纹, 操作)` 直接跳过，所以**中断了再跑一遍是安全的**，
不会产生重复条目，也不会把已成功的记录再刷一个版本。

`--limit` 就是给这个用的：先推 20 条看效果，再放开。

### 6.1 什么才算「写成功过」

日志的语义是**已落库、可跳过**，因此只认同时满足这两条的行：

- `ok: true`
- `dry_run` 不为真，且 `item_id` 非空

反过来，下面这些**一律不算**，重跑时会重新处理（并在输出里提示「N 条记录不可信」）：

- dry-run 写的行 —— 一个字节都没落库
- `item_id` 为空的行 —— 连条目都不存在，凭什么说写过了

这条规则是踩坑换来的：早期版本 dry-run 也往 journal 里记一行 `ok: true`，
于是「先 dry-run 试一条，再加 `--apply` 真推」会得到

```
新增 81 · 实际写入 0 条 · 续跑跳过 1 条 · 请求 2 次
```

——计划 81 条、写入 0 条、只发了 2 次 GET。现在 dry-run 完全不写 journal，
也不动 `state.json`（否则基线里会留下 `cb_id: null` 的幽灵条目）。

### 6.2 怀疑续跑误判时

```bash
python -m robot2cb --out out_cb status          # 看基线与最近 5 条日志
python -m robot2cb ... push --apply --no-resume # 忽略 journal，全部重做
```

`--no-resume` 只是不读日志，不会造重复条目：创建前仍会查快照，
工具里已有同 TestCaseID 的走「接管」而不是新建。

---

## 7. 接 CI

```yaml
# 伪代码，任何 CI 都适用
sync-codebeamer:
  stage: after-test
  rules: [{ if: '$CI_COMMIT_BRANCH == "main"' }]
  script:
    - python -m robot2cb push --repo . --tracker $CB_TRACKER --apply \
        --max-new 20 --state ci/cb-state.json --out ci/cb-out
    - python -m robot2cb verify --repo . --tracker $CB_TRACKER
  artifacts:
    when: always
    paths: [ci/cb-out/]
```

三条建议：

1. **基线文件要进版本库**（或对象存储），否则每次 CI 都是全新环境，会退化成「接管」模式。
2. `--max-new 20` 当闸门：一个 MR 新增二十条以上系统测试用例，通常意味着 ID 分配出了问题。
3. `verify` 的漂移不要自动修。它说明有人绕过流程改了工具里的记录，这需要人看。

---

## 8. 自签名证书 / 内网 TLS

内网 CB 常见形态：`https://192.168.30.49:8443/cb/api`，证书自签。忽略证书验证可用 `CB_INSECURE=1`。

```bash
export CB_INSECURE=1
```
---

## 9. 排查表

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `401/403` | 账号不在 API User 组，或密码过期 | 找 CB 管理员加组；`CB_TOKEN` 方式可绕开密码策略 |
| `400 Validation failed` | 缺必填字段，或把只读字段塞进载荷 | 先跑 `schema`，看 BLOCK 行 |
| `409` 批量出现 | 有人正在工具里编辑，或上一轮 state 没提交 | 停手，先 `fetch` 对比，再人工合并 |
| `400 ... does not accept property 'value'` | 该 CB 版本的 TableFieldValue 认另一个属性名 | 不用管，梯度会自动换；若是四次全挂，看 `cb_schema.json` 的 `table_shape` 与报错原文 |
| 计划 N 条、实际写入 0 条 | 全部命中「续跑跳过」 | 看 `status`；`journal.jsonl` 里若有 `dry_run: true` 或 `item_id: null`，加 `--no-resume` 重跑 |
| `400 Validation failed`（不说哪个字段） | `customFields` 的 `type` 写了字段类型而非值模型 | 对照 §3.1 的表；`cb_schema.json` 里有每个字段的 `value_model` |
| `schema` 里所有字段都是 `FieldReference` | 只查了 `/fields`，没补详情 | 已内置自动补详情；若仍如此，检查 `/fields/{fieldId}` 是否 403 |
| 新建 400 且提到 status | 工作流里没有你指定的状态 | 去掉 `--new-status`，交给 CB 默认状态 |
| 步骤在 CB 里显示成一坨文本 | steps 是表字段，却写进去了富文本 | 先跑 `schema`，确认 `steps` 行显示 `TableField` 且有列定义 |
| 表是空的但日志说成功 | 走了专用端点但被后续覆盖 | 看 `audit.jsonl` 里 `/fields/tables/` 的请求与返回码 |
| `CERTIFICATE_VERIFY_FAILED` | 自签名证书，或 SAN 不含该 IP | 先跑 `tools/cb_ssl_probe.py`，再选 `CB_CA_BUNDLE` 或 `CB_INSECURE`，见 §8 |
| `429` 很多 | CB 开了 apiThrottling | 调大 `CB_MIN_INTERVAL`（默认 0.2s），或减 `--limit` |
| 计划里全是「新增」 | 基线文件路径变了（`--state` 默认在 `--out` 下） | 固定 `--state` 与 `--out`，并纳入版本管理 |
| 步骤表里出现「（待补写）」 | 该用例有断言但抽不出期望值 | 用 `--include-partial` 前先补代码；见 `docs/keyword-first.md` |

---

## 10. 已知限制

- **只支持自顶向下的线性用例。** 带 `FOR/IF` 的用例在渲染阶段就被拦掉了，不会进同步队列。
- **步骤表默认是富文本。** Codebeamer 的 Table Field / 子项形态需要改 `build_payload()` 一处。
- **需求追溯只读。** 关联（`POST /v3/associations`）已实现但默认不调用：关联的建立时机应该在需求评审后，不是同步时。
- **不做增量分页优化。** 每次 `push` 都拉一遍整表（默认 100/页）。tracker 上万条时把 `CB_PAGE_SIZE` 调大，或改成 cbQL 只拉本批 TestCaseID。
- **mock 不是 CB 的兼容性证明。** 它只保证「我们的调用序列自洽」。真机上第一次跑请务必 `--limit 5`。

---

## 11. 首次上线顺序

1. `schema` 跑通 → 字段 100% 解析、无 BLOCK。
2. `push`（不加 `--apply`）看 `plan_payload_sample.json`，确认步骤表和前置条件读起来像人话。
3. `push --apply --limit 5` → 到 Codebeamer 里人工看这 5 条。
4. `push --apply --max-new 20` 连续一周，盯 `409` 与「工具侧已改」的数量。
5. 接 CI，加 `verify`。
