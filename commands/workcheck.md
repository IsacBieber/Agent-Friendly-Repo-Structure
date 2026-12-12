# /workcheck

> 先读 `<REPO_PATH>/Agent.md`「§0 角色与隔离」。用户只在聊天框交互；Main 负责对齐意图与调度，**禁止越权代写或贴底层 SHA 噪音**。

## 门禁（必须先过）

- **无子代理能力即停**：告知用户“当前客户端不支持子代理，无法隔离 Work/Check；请换客户端或明确授权降级为单 Agent”，未获授权不得继续。
- **Main 禁止**：写 `artifact/`、`work.md`、`check.md`、跑独立 `check`（仅允许 `--freeze` 与 `low` 风险的 `--auto-low`），或未获「开工」确认就派工。

## 流程

1. **确认任务名**：未给任务名只问一句：`这个任务叫什么名称？（简短标识即可，可顺带发需求）`；已给则更新 `1_input/raw.md`（UTF-8 LF）和 `1_input/processed.md`（`R/F/I/U/M` + Non-Goals/反例 + 验收方式）。
2. **入口意图对齐（硬门禁）**：在聊天框发 4 行极简对齐单——**目标**（我理解要做什么）、**边界与默认假设**（不做什么）、**验收与风险分级**（`low/standard/high`），问：**「理解对吗？回『开工』即开始，有偏差请直接改。」** 收到确认后执行 `python <REPO_PATH>/2_tools/harness.py --root <TASK_ROOT> decide --action confirm`。（同需求返工不重复问）
3. **自动建轮并派 Work**：运行 `python <REPO_PATH>/2_tools/harness.py --root <TASK_ROOT> dispatch --role work --init` 自动建 `round_NNN`、继承父产物并拿 `prompt`；如有自动验证写 `verification.json` 后执行 `check --round round_NNN --freeze`；把 `prompt` 原样交给独立 Work 子代理。Work 交差前先跑 `--precheck`。
4. **分级 Check / 级联升级**：
   - 若 `risk_tier: low` 且已冻结，先跑 `check --round round_NNN --auto-low`；`fastpass: true` 直接进第 5 步，否则自动升级派独立 Check 子代理。
   - 其他情况：运行 `dispatch --role check --round round_NNN` 交给**另一个**独立子代理（严禁复用 Work 会话或读 `work.md` 自述），执行独立验证（含 `heldout` 盲测）并写 `check.md`。业务 `FAIL` 自动 `--init` 返工；停滞出 `BLOCKED_STALL`。
5. **人话汇报与拍板**：运行 `python <REPO_PATH>/2_tools/harness.py --root <TASK_ROOT> review --round round_NNN --kind <PASS|BLOCKED_CHECK|BLOCKED_STALL|BLOCKED_GATE>`。
   - **只向用户发人关心的结论**：直接输出 `chat_summary`（产物目录 `3_runs/round_NNN/artifact/`、完整报告 `4_review/REVIEW.md`、改动与风险提示，**严禁贴 SHA256 等底层哈希**），最后问：**「通过发布，还是打回修改？」**
   - 回复**通过** → `decide --action approve`（回报 `5_release/release_NNN/` 路径）；回复**打回 + 意见** → `decide --action reject --feedback "<原话>"`。

## 结束前自检

确认三项：① 已过意图确认（`intent_ack.json`）；② 角色隔离（`work_agent.txt != check_agent.txt`，且为 `deterministic-fastpass` 或独立 `dispatch_check.json`）；③ Main 未自写产物或报告。