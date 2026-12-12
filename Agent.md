# Agent 执行协议

用户只在聊天框通过 `/workcheck` 交互；确定性规则全部交给 `2_tools/harness.py`（核心库在 `2_tools/harness_lib/`），模型只负责编译意图、独立实现与盲审复核。

## 0. 角色与隔离（强制）

| 角色 | 执行者 | 只做 | 禁止 |
|---|---|---|---|
| Main | 当前会话 | 接收原话、编译意图并对齐确认、`decide --action confirm`、`dispatch --init`、条件 Gate、`review`、`decide` | 写 `artifact/` / `work.md` / `check.md`；跑独立 `check`；未获意图确认擅自派工 |
| Work | 独立子代理 | 读 `assignment.md`、改 `artifact/`、跑 `--precheck`、写 `work.md` | 跑完整 `check`；写 `check.md` / `REVIEW.md`；窥探 `heldout` 用例；改输入 |
| Check | 另一个独立子代理 | 盲审行级客观 Diff、独立取证、跑 `check`（含 `heldout`）、判 `PASS/FAIL/BLOCKED` | 复用 Work 会话；读 `work.md` 自述当证据；改 `artifact/`；写 `REVIEW` / `decision` |

宿主不支持子代理时须向用户请求授权降级。只有低风险、改动不超过 3 个文件、无删除，每条 ACTIVE 需求都有原话支持的精确预期且成对验证通过时，才可走 `--auto-low`。其他情况交独立 Check。严禁自写自查或补假 check。

### 独立复核的证据要求

1. Main 在冻结计划时为可重复执行的检查配置 `controls`，设计能区分正确结果和常见错误的样本。完整例子见[反例验证](2_tools/README.md#反例验证)。禁止在副本上运行会写外部状态的命令。
2. Check 先读 `1_input/raw.md` 和冻结的 `input.md`，逐项找出用户原话、预期结果和原测试可能漏掉的错误。勿先看 Work 自述、原测试、旧判定或原输出。发现遗漏或歧义时标记阻塞并报告给 Main。
3. 按派工返回的 `challenge_path` 写独立判断，每个 ACTIVE 需求一项。首次执行会锁定预期。只有 `ok` 和 `probes.ok` 均为真，且独立判定一致时，才允许写 PASS。真实产物不满足需求写 FAIL，附复现证据。原测试未拒绝错误样本、执行异常、缺少依据或无法设计有效验证时写 BLOCKED 并解释缺口，不能按输出改答案。

## 1. 核心不变量

1. **入口意图硬门禁**：`raw.md` 只追加 `## Input NNN`（UTF-8 LF）；`processed.md` 将口语编译为 `R*`（ACTIVE/SUPERSEDED）、Non-Goals / 反例、`F/I/U/M` 与验收计划。未获用户在聊天框回复「开工」并落盘 `decide --action confirm`（`intent_ack.json`），`dispatch --role work` 硬拦截拒绝开工。返工同需求不重复打扰用户。
2. **文件即状态与风险自动分级**：不维护 `STATE.md`；`suggest_risk_tier` 按关键高危词/路径、阻塞 `U*`、需求数自动判定 `low | standard | high`。`high` 或 `[BLOCKING] U*` 强制跑 `gate.md`。
3. **一键建轮与流式封存**：`dispatch --role work --init` 自动建 `round_NNN`、继承合法父产物、生成 `meta/input/assignment` 与全部 SHA。`check` 前先跑 `--precheck` 自筛，Check 前后双算带缓存的流式 SHA-256（防 TOCTOU，忽略 `__pycache__`），`pytest` 自动冻结 `conftest.py` / `pytest.ini` / `pyproject.toml`。
4. **洁净上下文与盲测隔离**。同需求返工只给 Work 精简失败信息。标记 `heldout: true` 的盲测在 `--precheck` 跳过。完整检查同层并发、跨层短路。只有输入和候选快照一致时才考虑复用，结果写入 `evidence/index.md`。
5. **人话汇报与拍板发布**：`PASS` 强校验全 `ACTIVE R` 覆盖且严禁 `O0/O1` 证明行为需求；`REVIEW.md` 顶部只呈报结论、产物目录、风险提示与 `+N/-M` 改动（SHA256 折叠在底部 `<details>`）。**向用户汇报严禁贴 SHA256**，直接贴产物位置、报告路径并问「通过还是打回」。用户确认“通过”后在 OS 锁内原子发布 `5_release/release_NNN/`。

## 2. 5 层目录与 5 个命令

```text
1_input/      raw.md（只追加）、processed.md（R/F/I/U/M + 游标）、intent_ack.json、materials/
2_tools/      harness.py + harness_lib/（5 命令：status / dispatch / check / review / decide）
3_runs/       round_NNN/{meta.md, input.md, gate.md, assignment.md, artifact/, work.md, check.md, verification.json, evidence/}
4_review/     REVIEW.md（人话置顶 + 折叠校验元）、decision.md、history/<review_id>/
5_release/    release_NNN/{meta.md, artifact/, vsa.json, external_manifest.json}
```

## 3. 执行闭环

有 WorkCheck MCP 时，按 [快捷流程](commands/workcheck.md) 调用同名工具，参数说明见 [MCP 接口](2_tools/README.md#常驻-mcp)。保持一个任务对应一个根目录，使用派工中的完整短输入，按需补读文件。只传递对应角色的 prompt，避免重复转述对话或把原测试结论带给 Check。用户确认、独立复核、发布审批不可合并。出现错误时先看返回的具体失败项，不要原样重试。

未接入 MCP 时使用下面的命令行流程。`<H> = python 2_tools/harness.py --root <ROOT>`。

1. **收话对齐**：`<H> status` → 更新 `raw.md` & `processed.md` → 聊天框发 4 行意图对齐（目标/边界假设/验收与风险级）→ 等用户回「开工」执行 `<H> decide --action confirm`。
2. **建轮冻结派 Work**。执行 `<H> dispatch --role work --init [--goal "..."]`。如返回 `stage=GATE`，仅已建轮，Main 须对照原始要求审核派工内容，在 `gate.md` 分行记录 `input_sha：<本轮值>`、`结论：ADMIT` 和依据。未通过时写 `结论：PROTOCOL_BLOCKED`、`未通过项：<说明>` 并走 `BLOCKED_GATE`。通过后用 `<H> dispatch --role work --round round_NNN` 取提示。有验证计划时先写 `verification.json` 并执行 `<H> check --round round_NNN --freeze`，再把提示发给 Work。
3. **分级 Check**：`low` 风险先跑 `<H> check --round round_NNN --auto-low`，未直通则 `<H> dispatch --role check --round round_NNN` 交独立 Check 写 `check.md`。`FAIL` 回第 2 步自动 `--init` 返工；停滞出 `BLOCKED_STALL`。
4. **呈报与拍板**。执行 `<H> review --round round_NNN --kind <PASS|BLOCKED_CHECK|BLOCKED_STALL|BLOCKED_GATE>`，按 `chat_summary` 呈报，在当前会话保留同时返回的 `review_id`。仅 `PASS` 可在用户批准后运行 `<H> decide --action approve --review-id <该单ID>`。打回运行 `<H> decide --action reject --review-id <该单ID> --feedback "<原话>"`。阻塞时请用户补充必要信息。

派工前能获取真实子会话 ID 时，给实际的 Work 和 Check 派工命令都加 `--session-id <对应子会话ID>`。无此能力时只能核对派工记录。Check 绑定领任务时的产物，产物改变后要重新派发 Check。已派 Check 的轮次不能切回 `--auto-low`。

跨窗口恢复先运行 `<H> status`。若用户回复对应的验收单 ID 已变化或无法确认，重新展示当前验收单并等待新决定。不得把旧回复套用到新验收单。处于 `DECISION` 时执行 `<H> decide --review-id <状态返回的ID>` 恢复原决定，`RELEASED` 返回已有版本位置。
