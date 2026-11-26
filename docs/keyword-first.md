# 关键字优先：删掉注释后，测试代码与解析器各要改什么

目标：`.robot` 里只保留关键字调用，测试步骤与预期结果全部由解析器从关键字调用中推导。

---

## 一、结论先说

方向是对的，而且比"注释 + 代码双轨"更健康——删掉注释就不存在文档漂移，代码是唯一真相。
但**压力会全部转移到关键词的语义质量上**。实测：

| 解析方式 | 完全可渲染的用例 | 占比 |
| --- | --- | --- |
| 朴素解析（按语句顺序切步骤） | 36 / 455 | 8% |
| 断言驱动 + 符号表 + 表达式渲染 | 151 / 455 | 33% |
| 剩余阻断原因全部属于**代码写法**问题 | 304 / 455 | 67% |

也就是说：解析器再聪明也只能到 33%，剩下三分之二的差距在 `.robot` 和 Python 库里。

阻断原因分布（455 条）：

| 原因 | 条数 | 归属 |
| --- | --- | --- |
| 断言无比较关系（`Should Be True ${result}`） | 80 | 代码 |
| 期望值不可解析（其中大半是 `${{ }}` 内联 Python） | 55 | 代码 |
| 含 FOR/IF 控制流 | 68 | 代码 |
| 单步无断言（一个复合关键词包办） | 48 | 代码 |
| 无动作 / 模板驱动 | 23 | 代码 |
| 其他（断言在动作前、未登记断言等） | 29 | 两者皆有 |

---

## 二、代码侧：5 条硬规则

### 规则 1　断言必须自带期望值

现状（122 次 `Should Be True`，其中 80 条无法渲染）：

```robot
${result}    ${count}    ${expect_range}    all_packet_rate_div    ${rate}    ${rateHz}    ${packet_type}
Should Be True    ${result}    ODR Test Failed | Count:${count} | Expected:${expect_range}
```

`Should Be True ${result}` 只告诉解析器"某件事为真"，不告诉它"期望是什么"。审计看到这一行无法判断通过条件。

改成：

```robot
Set Packet Rate Divider    ${S1}    200 Hz
Packet Rate Divider Should Be    ${S1}    200 Hz
```

期望值出现在关键词名或参数里，语义完整。
区间断言也一样——现在 `Should Be True ${expect odr}-1 <= ${odr} <= ${expect odr}+1` 能被解析器读出来，但读出来的是算式，不是判据：

```robot
Packet Rate Should Be Within    100 Hz    tolerance=1 Hz
```

### 规则 2　禁止在测试体里写 `${{ }}` 内联 Python

现状：266 次调用含内联 Python，55 条用例因此完全不可解析。

```robot
Should Be Equal    ${expected[0]}    ${{ $payload[0]['DM1_Config_FMI_DTC1'] }}
```

静态解析无法求值，而且这句话里"被测对象是什么"只存在于 Python 表达式里。改成把对象名提到关键词层：

```robot
FMI DTC1 Should Be    ${expected[0]}
```

如果确实需要表达式，只允许"变量 + 常量 + 比较运算"，不允许函数调用和下标链。

### 规则 3　动作关键词必须是领域级、单义

现状：1633 次调用只用了 77 个关键词，其中协议级关键词占大头：

```robot
${msg}    Request Packet And Read Msg    ${1}    packet=${PACKET_RATE_DIVIDER_CANID}
UartKeywords.Access Config Field    set    ${ORIENTATION_FID}    ${0x0000}
```

解析器把常量渲染出来是 `packet=Packet Rate Divider [0x18FF5500]`——技术上正确，但这不是一个测试步骤，是一句协议指令。

**这是最贵的一条改造，也是唯一无法由工具代劳的一条。** 需要的分层：

```
协议层  send_msg / read_msg / Access Config Field         ← 只能出现在 Python 库内部
领域层  Set Packet Rate Divider To 200 Hz                 ← 测试体允许
断言层  Packet Rate Divider Should Be 200 Hz              ← 测试体允许
```

测试体里只允许出现领域层和断言层。协议层留在库和 `*** Keywords ***` 里。

命名要点：动词 + 对象 + 条件，对象用业务名（Packet Rate Divider / Orientation / DTC1），不用寄存器 ID、PGN、FID。参数能省则省——`Set Packet Rate Divider To 200 Hz` 比 `Set Config Field set ${FID} ${0x00C8}` 强一百倍。

### 规则 4　测试体禁止控制流

现状：68 条用例的测试体里有 `FOR` / `IF`。循环语义无法线性映射成步骤表。

改法：循环下沉到关键词内部，测试体保持一行一个动作。

```robot
# 禁止
FOR    ${axis}    IN RANGE    ${3}
    ${v}    Read Accel    ${axis}
    Should Be Within    ${v}    1    ${tol}
END

# 允许（循环在关键词里，测试体一行）
All Axes Accel Should Be Within    1 g    tolerance=${tol}
```

如果确实要保留参数化，用 `[Template]` 表达矩阵，并在 Codebeamer 侧生成"1 条用例 + 参数表"，而不是 N 条用例。

### 规则 5　构造类关键词不进测试体

现状：`Set Variable` 297 次 + `Create List` 246 次 = 543 次调用（占全部调用的 33%）。这些是搭数据，不是测试步骤，解析时会被丢弃——但如果它们承载了期望值，期望值就随之一并丢失。

改法：期望值要么是字面量，要么是关键词参数，不要靠 `Set Variable` 中转。

```robot
# 现状：期望值藏在中间变量里
${expected}    Set Variable    ${0x01}
Should Be Equal    ${{ list($msg[0].data)[1] }}    ${expected}

# 改法：直接给
Packet Rate Divider Should Be    0x01
```

---

## 三、解析侧：4 个模块改动

### 改动 1　切分算法：注释锚定 → 断言锚定

```
for 每条语句:
    是构造类关键词   -> 只更新符号表，不进表
    是动作关键词     -> 开一个新步骤
    是断言关键词     -> 挂到当前步骤的「预期结果」
    是 FOR/IF        -> 该用例标记为不可线性映射
```

比注释锚定简单，且不依赖任何人工标注。

### 改动 2　关键词语义表（新的核心资产）

这是整套方案里唯一需要人持续维护的东西，必须纳入版本管理：

```yaml
assertions:
  Should Be Equal:      {rel: 等于,      expected: last_arg}
  Should Be Within:     {rel: 处于区间,  expected: params}
  Should Match Regexp:  {rel: 匹配正则,  expected: last_arg}
  Should Be True:       {rel: 满足,      expected: expression}   # 要求含比较运算
actions:
  Set Packet Rate Divider To: {template: "设置报文速率分频为 {0}"}
  Read Packet Rate Divider:   {template: "读取报文速率分频字段"}
helpers: [Set Variable, Create List, Combine Lists, Evaluate, ...]
```

没有这张表，靠 `Should*` 前缀猜是不够的：`Is In Tolerance`、`Check Address Claim Configurable Field` 都不以 Should 开头；`Should Be True` 的参数是个变量。

### 改动 3　符号表：跨文件、跨语言

现在 `${expected}` 这类变量必须能解析，否则预期结果列全是变量名。需要三处来源：

| 来源 | 例子 | 实现 |
| --- | --- | --- |
| 同文件 `*** Variables ***` | `${tol} = 0.1` | 直接读 AST |
| Resource / 其他文件 | `${DEFAULT_BAUDRATE} = 115200` | 全仓库汇总 |
| Python 模块级常量 | `PACKET_RATE_DIVIDER_CANID = 0x18FF5500` | `ast` 扫描 `TestPkg/**/*.py` |

实测：只加这三处，可渲染率从 20% 抬到 33%，零代码改动。

### 改动 4　表达式渲染 + 可渲染分闸门

- 支持 `A <= B <= C`、`A == B`、`A in [..]` 这类简单比较的渲染，输出成"处于 X~Y 之间"。
- 遇到 `${{ }}` 不猜，直接标记"待补写"，并在报告里归因。
- 给每条用例算一个 **renderability score**（动作可读 40% + 期望值可读 40% + 步骤数完整 20%），低于阈值在 CI 里报错。这比写规范文档有效——规范靠人记，闸门靠机器拦。

---

## 四、预期收益与代价

按上面的规则逐条消除阻断原因，可渲染比例的上限大致是：

| 阶段 | 可渲染 |
| --- | --- |
| 现在（断言驱动 + 符号表） | 33% |
| + 规则 1、2（断言与 `${{ }}`） | 约 63% |
| + 规则 4、5（控制流下沉） | 约 85%（上限，假设展开后断言本身可读） |
| + 规则 3（领域级关键词） | 90% 以上 |

**代价要说清楚**：删掉注释省下的是维护成本，但关键词命名成了新的"文档"，而且这份文档没有 review 之外的任何保护——它不像注释那样可以事后补，它是代码结构本身。所以规则 3 必须进 code review checklist，否则半年后会退化成一堆 `Do Test Step`。

另一个代价：`[Documentation]` 里的"为什么测这个"会永久消失。建议保留一个最小化出口——要么写进用例名（`C001-02 默认报文类型应为 0x07`），要么用一个 `objective:` tag。代码只能说明"怎么验"，说明不了"为什么要验"。
