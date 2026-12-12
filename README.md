# Agent Task Harness

面向**单任务高可靠交付与聊天框极简验收**的文件系统架构（融合 Context Engineering 与 Prompt Engineering）。

- **怎么用**　输入 `/workcheck` 并说明你想拿到什么。Agent 先读要求和附件，把任务内容和文件名放在一起确认。回复 **开工** 后开始执行。交付时，先点文件查看，满意后回复 **通过**，即可拿到正式版本链接。
- **底层保障**：`2_tools/harness.py` + `harness_lib/`（Python 3.9+ 标准库）在后台自动完成流式哈希缓存、入口意图锁、一键建轮、同层并发验证、盲测隔离与原子发布。

安装步骤见 **[INSTALL.md](INSTALL.md)**，Agent 执行协议见 **[Agent.md](Agent.md)**。

支持常驻本地 MCP 和原有命令行。MCP 连接复用 Python 进程，短需求随派工发送。Work 可以在预检时交接，Check 可以在验证时提交独立反例。自动直通只生成待审单，仍需用户批准才发布。

**换窗口继续**时，在连接同一任务目录的客户端输入 `/workcheck 继续`。已完成核验但尚未写结论时，原复核者可接着判断。已有待审单时，框架核对产物和证据后重显原摘要。过期的通过结论不会再作为当前结论展示。

---

## 一、5 层目录结构（唯一状态源）

```text
1_input/
  raw.md                   用户原话（只追加，UTF-8 + LF）
  processed.md             口语编译后的形式化合同 R/F/I/U/M + Non-Goals + 游标
  intent_ack.json          用户确认「开工」后生成的意图锁凭证
  materials/               只读附件材料
2_tools/
  harness.py               Agent 内部确定性引擎入口（5 个命令：status / dispatch / check / review / decide）
  workcheck_mcp.py         本地 stdio MCP 入口和客户端配置生成器
  harness_lib/             核心逻辑、成对验证和 Agent 工具
3_runs/
  round_NNN/
    meta.md                轮次身份（含自动风险分级 risk_tier 与冻结锚点）
    input.md               本轮冻结的 processed 快照
    gate.md                仅 high 风险或含 [BLOCKING] U* 时生成
    assignment.md          窄上下文派工单（支持 --init 自动生成）
    artifact/              本轮独立产物快照（提交 work.md 后封存）
    work.md / check.md     阶段原子 marker
    verification.json      可选：机器验证计划（支持 heldout 盲测与 watch_paths）
    evidence/              artifact.manifest、index.md、run-*/receipt.json、角色身份
4_review/
  REVIEW.md                人话置顶的 30 秒验收单（SHA 折叠在底部）
  decision.md              聊天框决定的落盘事务凭证
  history/<review_id>/     两阶段事务归档目录
5_release/
  release_NNN/             人工确认“通过”后的不可变交付（meta.md + artifact/ + vsa.json）
commands/
  workcheck.md             /workcheck 聊天框斜杠命令模板
```

---

## 二、为什么可靠、高效、好验收

| 目标 | 底层机制 |
|---|---|
| **不错意、真可靠** | **入口意图硬门禁**（没点“开工”落盘 `intent_ack.json` 程序直接拦截 `dispatch`）；Work 与独立 Check 盲审隔离 + **`heldout` 盲测隔离**；流式分块 SHA-256 前后双算防 TOCTOU，`pytest` 自动冻结 `conftest.py` 等夹具 |
| **识别错误放行** | 运行行为用[正反样本验证](2_tools/README.md#反例验证)。明确指定全文的文件可直接核对。自动直通同时检查最新原话、当前要求和全部交付文件，防止脚本只截取正确片段。验收与发布都复核证据。 |
| **节约重复执行** | 内置文本核对无需启动解释器。行为验证仍执行真实命令，同层并发、跨层短路。只有任务输入和候选快照稳定时才复用已有的机器结果。 |
| **按角色提供上下文** | Work 获取当前任务和必要的返工信息，Check 单独获取原话、当前合同与客观改动。短输入直接随派工提供，长输入给出路径和定位行。 |
| **直接查看交付物** | 聊天第一行提供主文件与所在文件夹链接。核验结果简述一行，具体检查、风险和改动记录放在 `REVIEW.md`。确认通过后，链接指向发布副本。 |

---

## 三、核心闭环（你在聊天框看到的）

```text
你：/workcheck 把附件里 11 月的销售额按地区汇总，按金额从高到低排。
Agent：我会按地区汇总 11 月的销售额，按金额降序排列。
       文件名用 11月销售汇总.xlsx。原始明细保持不变。
       我会核对各地区合计是否与原始明细一致。
       这样可以吗？回复“开工”，或直接告诉我要改的地方。
你：开工
Agent：请查看 11月销售汇总.xlsx · 所在文件夹
       已核验 2 项需求，全部通过。核验详情
       满意请回复“通过”发布，或回复“打回”并说明要改的地方。
你：通过
Agent：已发布 11月销售汇总.xlsx · 所在文件夹
       核验通过，已按你的确认保存正式版本。
```

---

## 四、目录之外不放杂项

本仓库只保留 5 层运行目录、`commands/workcheck.md`、`Agent.md`、`INSTALL.md` 与 `README.md`。
