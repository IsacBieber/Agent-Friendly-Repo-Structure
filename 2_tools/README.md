# 2_tools

`harness.py` 是给 **Agent** 调用的确定性引擎，运行依赖 Python 3.9+ 标准库。核心模块在 `2_tools/harness_lib/`，其中 `probes.py` 负责正反样本验证。人类只在聊天框通过 `/workcheck` 交互。

## 常驻 MCP

[配置生成和接入](../INSTALL.md#本地-mcp-接入)使用与 CLI 相同的状态文件和锁。启动时确定任务根目录。每次工具调用清空哈希缓存，校验工具代码版本，重新读取任务文件。断线后先查状态，按阶段继续，不盲目重复写操作。

| 工具 | 减少的操作与保留的检查 |
|---|---|
| `workcheck_status` | 返回当前阶段、任务根目录和下一步。确认前的 `intent_id` 绑定原话与处理结果。 |
| `workcheck_dispatch` | 用户确认后传 `role=work, init=true, confirm_intent=原intent_id` 一次确认并建轮。高风险返回 GATE。已有派工通过 `role, round, resume=true` 及原会话 ID 取回，避免重派。 |
| `workcheck_check` | `round` 和 `mode` 必填。Main 用 `freeze` 携带 `plan`，Work 用 `precheck` 携带自己的 `ticket` 和 `work_note`，Check 用 `verify` 携带自己的 `ticket` 和 `challenge`。已有文件也可直接读取，不覆盖冲突内容。 |
| `workcheck_review` | 独立 Check 写完 `check.md` 后 Main 传 `round`、`kind` 生成验收单。若 `auto_low` 已使用 `review_on_pass=true` 并返回验收单，跳过此步。 |
| `workcheck_decide` | 传与用户看到的验收单对应的 `review_id`。批准、打回、作废和恢复分别使用 `approve`、`reject`、`stale`、`resume`。打回附原话 `feedback`。 |

将 `prompt` 只交给对应角色。CLI 与 MCP 共用 2500 字节的任务正文预算。Work 获得合同与自定义目标，Check 获得原话与合同。已附全文的文件无需重复读。超出预算时按路径和行号回读原文，定位行只作导航。交接后按 `next_action` 继续，失败时结合 `guidance` 核对原因。

外部命令的正反样本各用独立临时目录、日志和哈希缓存。每轮共用一个线程池，默认至多 4 个并发执行，受 CPU 数量和样本数限制。可设置 `WORKCHECK_PROBE_WORKERS=1` 串行执行，允许值为 1 至 4。测试工具各自的内部并行度需另行控制。

服务仅走本地标准输入输出。客户端可参阅 [MCP 连接生命周期](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle) 和 [工具接口](https://modelcontextprotocol.io/specification/2025-11-25/server/tools)。

## 5 个内部命令

| 命令 | 作用 |
|---|---|
| `status` | 推导当前阶段：检查新输入 → `WAIT_HUMAN` → **`WAIT_INTENT_CONFIRM`（入口意图门禁）** → 条件 Gate → Work/Check → `BLOCKED_STALL` |
| `dispatch --role work\|check [--round round_NNN] [--init] [--risk-tier auto\|low\|standard\|high] [--goal "..."] [--force]` | `--init` 一键建轮（自动继承合法父产物、生成 `meta/input/assignment` 与 SHA）；强制校验已过 `intent_ack`；返工自动向 Work 注入精简失败负向约束；Check 注入 `+N/-M` 行级客观 Diff 并禁读 `work.md` |
| `check --round round_NNN [--freeze \| --precheck \| --auto-low \| --reuse-key KEY ...]` | 流式 1MB 分块缓存哈希 + 同层并发测试 + 跨层短路；`--precheck` 自动跳过 `heldout` 用例；`--auto-low` 低风险直通并在删文件/超 3 文件/高危触发时自动升级；TOCTOU 清缓存双算封存，自动回填 `evidence/index.md` |
| `review --round round_NNN --kind <PASS\|BLOCKED_CHECK\|BLOCKED_STALL\|BLOCKED_GATE>` | 强校验隔离与全 `ACTIVE R` 覆盖；生成人话置顶、SHA 折叠在底部 `<details>` 的 `4_review/REVIEW.md`，并返回可直接发聊天框的零哈希 `chat_summary` |
| `decide [--action confirm\|approve\|reject\|stale] [--feedback "..."]` | `confirm` 落盘 `1_input/intent_ack.json` 解锁开工；`approve` O(1) 定位轮次并在 OS 锁内原子发布 `5_release/release_NNN/`；`reject` 追加引用反馈到 `1_input/raw.md` |

失败时返回非零退出码并输出 JSON：`{"ok": false, "error": "...", "code": N, "details": {...}}`。

## 交接和多窗口操作

- 在新窗口查询 `status`。空任务返回 `collect_input`。独立核验后、Check 写结论前中断时，引擎从原始日志复算结果，核对派工、封存、判据、索引及依赖。能恢复时返回 `record_check`，由原 Check 续写结论。恢复本次执行记录不会再启动验证命令，也不会代写 PASS。原始证据不完整或发生变动时，先处理 `anomalies` 中的原因。
- MCP 提交计划或独立判据格式错误时，`correct_plan` 和 `correct_challenge` 表示可在当前轮修正后重交。仅撤回本次新建且尚未锁定、内容未经改动的草稿。已有文件禁止覆盖，锁定后不可按执行结果修改预期。
- `WAIT_INTENT_CONFIRM` 返回 `chat_summary` 和 `intent_id`。将任务与文件名合并展示，用同一 ID 确认。CLI 用 `decide --action confirm --intent-id <ID>`，MCP 用 `confirm_intent`。用户改名也要更新原话和合同。可选的“主文件”相对于本轮 `artifact/`，只在明确约定主交付物时填写。预检、验收和发布都核对其存在，不能代替行为验证。
- 待审单首段保存预览链接和简要结论。聊天用本地文件 URI，`deliverables` 同时提供绝对路径，报告内使用相对链接。指定主文件时优先展示它，否则提供最多三个文件入口。详细检查和数量留在报告。恢复时先校验报告和候选身份，对 PASS 单再复核发布所需证据。过期时返回 `STALE_REVIEW`，不回传旧的通过摘要。
- 批准及 `RELEASED` 返回的新摘要指向发布副本，包括外部候选在 `external/` 中的副本。旧版没有入口记录时返回发布目录。
- 宿主能在派工前提供子会话 ID 时，Work 和 Check 的 `dispatch` 都传 `--session-id <ID>`。派工记录只保存摘要。同一 ID 或单边提供时拒绝派发 Check。该信号来自宿主，无法证明进程或文件系统隔离。未提供时报告会注明只能核对派工记录。
- Check 绑定 Work 派工记录和候选哈希。若交接后仍有变更，Work 重新封存后再 `dispatch --role check --round round_NNN --force`。已派发 Check 后不允许自动直通。
- 对聊天中的批准和打回使用 `decide --action approve|reject --review-id <用户看到的验收单ID>`。作废或恢复同样支持 `--review-id`，旧脚本仍可省略，省略时无法识别跨窗口的迟到回复。未处理的验收单、已发布轮次和历史轮次均禁止重写验证证据。如需再次验证，先处理当前验收单，再建新轮。

## 选择验证判据

- 需求声明使用 `- [R1][ACTIVE] 返回 42。来源：Input 001`。一行一项，编号不能复用。旧要求改为 `[SUPERSEDED by R2]`，新增 R2。写明来源时，核验摘录须属于对应的 Input。冻结计划的需求集合必须与 ACTIVE 完全一致。显式标注的 `[behavior]`、`[structure]` 或 `[manual]` 放在正文开头，计划不可改写类型。
- 用户明确了交付文件全文时，可直接派独立 Check。以下条目可作为完整的 `challenge`，不需要自编命令或反例。

```json
{"R1":{"source":"返回 42。","risk":"数值前有多余字符","target":"artifact/answer.txt","equals":"42\n"}}
```

  引擎检查预期正文是否同时有摘录与需求支持，对实际文件做 UTF-8 全文比较，仅统一换行符。正文不允许为空，末尾空白参与比较。独立复核的回执绑定派工、预期、候选和索引，验收与发布会重算。没有预先冻结计划时，独立核验仍需逐项覆盖并留下回执。已有计划时，其检查也必须全部通过。
- 涉及程序行为时，冻结可重放的计划并保留独立验证。没有计划时只支持能从原话和需求核对全文的文本交付，所有文件都须覆盖。需要理解、审美或真实外部环境判断时，说明哪些结论无法由程序证明。`manual` 项不填样本，单列待确认依据。即使同一计划内的其他检查通过，人工项仍会阻止放行。
- 要求精确结果时，用 `"expect_stdout_equals": "42\n"`。按 UTF-8 读取并统一换行符，末尾换行和空白也参与比较。允许空串。只需要某些片段时才用 `expect_stdout_contains`，多片段必须全部出现。两种断言选一种。
- `cmd` 验证行为时，至少指定输出断言、显式 `expect_exit_code` 或冻结的测试输入 `inputs`。只有命令本身会对错误结果返回失败时，才适合只检查退出码。未知的 `expect_*` 字段会在冻结时报错。
- pytest 和 JUnit 的每层套件都核对已声明的用例数、失败数、错误数和跳过数。计数不符为 `CHECK_ERROR`。零用例或只有通过和跳过的报告为 `UNVERIFIED`，无法直接通过。失败摘要最多抽取前 8 个失败或错误节点，完整报告仍在原证据目录。

## 反例验证

假设 `raw.md` 的 Input 正文为“请返回 42。”，交付物为只含 `42` 和一个换行的文本。Main 在派发实现工作前冻结下列 `verification.json`，将轮次路径替换为当前轮次。

```json
{
  "requirements": {"R1": "behavior"},
  "candidate_files": ["3_runs/round_001/artifact/answer.txt"],
  "checks": [{
    "id": "answer", "tool": "cmd", "requirements": ["R1"],
    "basis": "直接读取文件，核对用户指定的数值和交付格式",
    "argv": ["{python}", "-c", "from pathlib import Path; import sys; sys.stdout.buffer.write(Path(sys.argv[1]).read_bytes())", "3_runs/round_001/artifact/answer.txt"],
    "expect_stdout_equals": "42\n"
  }],
  "controls": {
    "R1": {"source": "请返回 42。", "target": "artifact/answer.txt", "check": "answer", "bad": "41\n"}
  }
}
```

每个 `controls` 条目指向覆盖该需求的原测试。主验证通过后，引擎在两个新建临时目录里重放同一检查。第一份复制实际候选，第二份只将 `target` 替换成 `bad` 指定的错误文件全文。两份都只复制声明的候选和冻结的测试依赖，必要的辅助文件须列在 `inputs`。错误样本应选有迷惑性的边界情况，不能只让程序崩溃。

- 自动直通要求每个 ACTIVE 都有 `controls`。精确期望须在最新 Input 的摘录和对应需求正文中完整出现，每个交付文件都必须由对应的 `target` 覆盖。引擎直接读取文件核对 `expect_stdout_equals`，同时核验命令的正反样本。若命令从 `142` 只截取后两位输出 `42`，会返回 `TEXT_MISMATCH` 并转独立 Check。计算结果、程序源码和二进制交付应直接走独立 Check。
- 独立 Check 先依据原话拟定预期，按 `dispatch` 返回的 `challenge_path` 在运行前写入独立反例。以下示例专门检查多出的前缀。第一次执行前会绑定派工 ID 和预期，后续不能根据测试输出改写。

```json
{
  "R1": {
    "source": "请返回 42。", "risk": "包含匹配会放过前缀多一位的数值",
    "target": "artifact/answer.txt", "equals": "42\n", "bad": "142\n"
  }
}
```

默认直接比较 UTF-8 文件全文。要检查运行行为，可在同一条目加 `argv`，例如 `["{python}", "-c", "import csv,sys; print(','.join(next(csv.reader(open(sys.argv[1])))))", "{target}"]` 用于读取 CSV 表头，`equals` 填预期输出（含换行）。`{target}` 须是单独参数。独立命令不能照抄原命令，针对同一文件也不能复用原错误样本。

| 结果 | 处理 |
|---|---|
| `PASS` | 当前候选通过，指定反例被拒绝。仍要检查需求覆盖、派工和封存。 |
| `NEGATIVE_ACCEPTED` | 同一检查接受了错误样本，说明判据太宽。暂停放行并修订测试。 |
| `EXPECTED_RESULT_MISMATCH` / `CANDIDATE_EQUALS_NEGATIVE` | 核查真实产物和预期的冲突，确认实际缺陷后报告 FAIL。 |
| `CONTROL_ERROR` | 副本缺依赖、进程异常、测试跳过或无法确认断言失败。报告阻塞。 |

指定命令时须在两份副本中都正常退出。pytest/JUnit 的负例须记录可识别的断言失败。独立 Check 省略 `argv` 时由内置比较器处理文本样本，无须复制整套依赖或启动子进程。审核和发布复查 `evidence/probe-receipt.json`、输出日志与直接核对的文件，不重复执行命令。

**适用边界**。临时目录只隔开样本文件。进程仍有宿主权限，仅使用可重复、无外部写入的本地命令。真实外部服务、主观判断、不能构造有效错误样本的需求须说明验证缺口。原话摘录只能验证出处，无法自动证明解释完整或两个模型不存在共同偏差。

## 恢复和验证

- `dispatch --init` 返回 `stage=GATE` 时，按 [Agent 协议](../Agent.md) 完成当前轮的 Gate，再用 `--round` 领取 Work 提示。命令行风险等级只能上调。
- `--precheck` 与完整验证共用冻结计划。`watch_paths` 列出影响结果的文件或目录。产物路径相对本轮 `artifact/`，外部候选路径相对任务根目录。只有每条路径都匹配声明的候选文件或其父目录，整个产物、冻结输入、所用判据和任务目录快照都一致时才考虑复用。显式查询 `--reuse-key` 同样受限。反例始终重新执行。
- 启用复用时，额外检查任务目录内的普通文件，跳过 Git 元数据、运行/审批/发布目录、意图确认记录、引擎锁和 Python 字节码缓存。本轮产物单独封存。额外扫描超过 2048 项或 64 MiB、遇到链接或读取失败时放弃复用。依赖环境变量、当前时间、网络、缓存目录或任务目录外状态的检查必须设 `fresh: true` 或省略 `watch_paths`。
- 每轮 `evidence/index.md` 记录对应机器回执及其哈希。验证器代码也属于冻结输入，升级后已冻结的任务用原版工具收尾，或在新轮重新冻结并取证。
- `decide` 可以恢复中断的批准或打回。发布前会重新核对原始需求、证据和待发布副本。状态 `STALE_REVIEW` 表示旧验收单需要作废，`RELEASED` 包含已生效版本的位置。
- 在仓库根目录运行 `python -B -m unittest discover -s 2_tools/tests`。测试在临时工作区内完成。
