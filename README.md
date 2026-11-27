# 测试用例代码（基于 Robot Framework）到 Codebeamer 的同步工具

## 文件说明

```bash
# robot2cb
robot2cb/cb_client.py       Codebeamer REST v3 客户端（重试/限流/审计）
robot2cb/cb_schema.py       按字段名解析 fieldId + 必填预检
robot2cb/cli.py             同步入口：python -m robot2cb <子命令>
robot2cb/publish.py         五态判定、载荷组装、断点续跑、结果报告
robot2cb/render.py          断言驱动的步骤渲染（不依赖注释与 Documentation）
robot2cb/sync.py            三方比对、基线、差异报告

# tools
tools/access_real_repo.py   同步可行性评估
tools/demo_sync.sh          端到端演练脚本
tools/mock_codebeamer.py    假 Codebeamer，可注入 429/409/必填缺失

# docs
docs/keyword-first.md       关键字优先的代码改造规范
docs/codebeamer-sync.md     使用手册（字段配置、安全阀、排查表）

```

## 安装环境
```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
```

---

## 如何使用

```bash
cp .env.example .env                                        # 复制示例环境变量文件为实际使用的环境变量文件
python -m robot2cb schema --tracker 12345                  # 字段解析 + 必填预检
python -m robot2cb plan   --repo . --tracker 12345          # 只看差异
python -m robot2cb push   --repo . --tracker 12345          # dry-run
python -m robot2cb push   --repo . --tracker 12345 --apply  # 真写
python -m robot2cb verify --repo . --tracker 12345          # 回读校验
```

细节（字段映射、表字段、五态判定、安全阀、自签名证书、CI 接法、排查表）见 [codebeamer-sync.md](docs/codebeamer-sync.md)。

---

## 前提条件

### 1. 谁是真相

| 模式 | 真相在哪 | 适合 | 代价 |
| --- | --- | --- | --- |
| **分权** | 各管一半 | 有审计要求又要有迭代速度 | 需要一条稳定的连接键 |

分权的意思是：**Codebeamer 保管"意图"（用例是什么、验什么需求、评审状态），测试用例代码保管"实现"（怎么自动跑、断言怎么写），两者用稳定 ID 缝合**。

### 2. 连接键

从.robot文件内容中提取连接键。.robot文件中的测试用例格式是 `{Type}{TestSuite}-{TestSN}-{Test Suite name}`，例如 `C001-01 Default Packet Rate Test`，其中 `C001-01` 就是连接键。

靠人工确保测试用例中的连接键是唯一的并不可靠，需要在提交时增加一道门控，校验文件名中的连接键是否唯一。（已在`test-inertial-products`项目中实现）

### 3. 粒度

一个 Robot test = 一个系统测试用例，但 Codebeamer 要的是「步骤 / 预期结果」表格。


---

## Codebeamer Tracker 新增两个 Field

在原有测试用例的基础上，新增两个字段用于同步：

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| TestCaseID | TextField | 是 | 连接键 |
| Fingerprint | TextField | 是 | 测试步骤Hash值 |

要求Tracker中必须包含完整的Field列表如下:

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| Category | ReferenceField | 否 | 测试用例分类 |
| Priority | OptionChoiceField | 否 | 测试用例优先级 |
| Name | TextField | 是 | 测试用例名称 |
| Description | WikiTextField | 否 | 测试用例描述 |
| Pre-Action | WikiTextField | 否 | 前置动作 |
| Post-Action | WikiTextField | 否 | 后置动作 |
| Test Steps | TableField | 是 | 测试用例的测试步骤 |
| TestCaseID | TextField | 是 | 连接键 |
| Fingerprint | TextField | 是 | 测试步骤Hash值 |


---

## Robot 侧的约定

参考 [keyword-first.md](docs/keyword-first.md)

---

## 字段所有权

| 归属 | 字段 | 生成器行为 |
| --- | --- | --- |
| `code` | 名称、测试目标、前置条件、测试步骤、预期结果、来源 | 可覆盖，覆盖前必须留 diff |
| `tool` | 需求追溯、优先级、评审状态 | **只读，永不覆盖** |

---

## 同步逻辑

| 状态 | 判据 | 动作 |
| --- | --- | --- |
| 新增 | 基线没有、工具里也没有 | 创建；状态由 `--new-status` 决定，不给就用 CB 默认状态 |
| 接管 | 基线没有、工具里已有同 TestCaseID | 内容一致只登记基线；不一致才更新。**绝不造重复条目** |
| 代码变更 | 指纹变了、工具版本没变 | 更新 code-owned 字段 |
| 工具侧已改 | 版本前进了、指纹没变 | **跳过**，报告里列出 |
| 冲突 | 两侧都变 | **跳过**，必须人工合并 |
| 代码中消失 | 基线有、代码里没有 | 只报告，**不删不改状态** |


