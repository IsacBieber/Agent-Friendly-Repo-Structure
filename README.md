# Agent Task Harness

面向**单任务高可靠交付与聊天框极简验收**的文件系统架构。

- **你的交互**：装好后只在聊天框输入 `/workcheck`（给任务名 + 提需求 → 看验收单 → 回复通过/打回），**不用敲命令行，也不用手动改中间文件**。
- **底层保障**：所有输入原话、轮次产物、验证证据、验收单与不可变发布全部落盘；确定性校验由 `2_tools/harness.py`（Python 3.9+ 标准库）在后台供 Agent 调用。

安装步骤见 **[INSTALL.md](INSTALL.md)**，Agent 执行协议见 **[Agent.md](Agent.md)**。

---

## 一、5 层目录结构（唯一状态源）

```text
1_input/
  raw.md                   用户原话（只追加，UTF-8 + LF）
  processed.md             形式化需求 R/F/I/U/M + 已处理至游标 + 验收计划
  materials/               只读附件材料
2_tools/
  harness.py               Agent 内部确定性引擎（仅 4 个命令：status / check / review / decide）
3_runs/
  round_NNN/
    meta.md                轮次身份（含 assignment_sha 冻结锚点）
    input.md               本轮冻结的 processed 快照
    gate.md                实际运行 Gate 时生成
    assignment.md          窄上下文派工单
    artifact/              本轮独立产物快照（提交 work.md 后封存）
    work.md / check.md     阶段原子 marker
    verification.json      可选：机器验证计划（冻结后生成 verification.lock.json）
    evidence/              artifact.manifest、index.md、run-*/receipt.json、角色身份
4_review/
  REVIEW.md                60 秒异常优先验收单（直接呈报到聊天框）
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
| **单任务可靠** | `raw.md` 只追加不改写；每轮独立 `artifact/` 封存防篡改；`dispatch` 派发 Work/Check 两个子代理，`check` 强制校验 dispatch 记录且 `work_agent != check_agent`；OS 锁内先 `claim` 后 `release` 两阶段原子发布（中断可自动恢复）；`REJECT` 多行反馈加 `> ` 引用防节标题注入 |
| **执行高效** | `check` 内置 **Smith 规则分层验证漏斗**（`T0_static → T1_unit → T2_integration → T3_semantic`，同层按 `fail_rate / est_cost_ms` 降序），低层业务 `FAIL` 自动短路高层；支持跨合法父轮 `evidence` 复用（Early Cutoff）；`status` 检测 `max_rework` 与 `failure_key` 不动点 / 2-cycle 振荡早停 |
| **人类好验收** | 引入 `O3_INDEPENDENT > O2_PROPERTY_MUTATION > O1_STRUCTURE > O0_SELF_CLAIM` Oracle 分级，程序硬拦截 `O1/O0` 证明行为需求；`REVIEW.md` 自动聚合待决项、未验证缺口、逐项 R 真实证据与实测文件增删改，消灭空壳占位符；发布物附带 `vsa.json` 便于下游交接 |

---

## 三、核心闭环（你在聊天框看到的）

```text
你：/workcheck
Agent：这个任务叫什么名称？
你：任务名 + 需求
  ↓（Agent 后台自动：写 raw/processed → 建 round_NNN → 冻结测试 → Work 改 artifact → 独立 Check 跑漏斗）
Agent：在聊天框贴出 60 秒 REVIEW.md（异常优先 + 实测改动 + 真实证据）
你：通过（→ 自动原子发布 5_release/release_NNN） / 打回 + 意见（→ 自动写入 raw.md 开下一轮）
```

---

## 四、目录之外不放杂项

本仓库只保留 5 层运行目录、`commands/workcheck.md`、`Agent.md`、`INSTALL.md` 与 `README.md`。
