# /workcheck

你正在执行**任务粒度的可靠交付与验收流程**。用户**只在聊天框交互**，不要让用户去手敲命令行或手动编辑流程文件。

## 第一步：确认任务名称

- 如果用户敲 `/workcheck` 时**没有提供任务名称**，先只问一句，不要直接开工：
  > 这个任务叫什么名称？（简短标识即可，例如 `sim-calibration`，也可以顺带把需求发给我。）
- 如果用户已提供任务名称（和需求），立即进入流程。

## 第二步：初始化或续接任务目录

在当前工作区下，每个任务维护独立的 5 层目录（如在模板仓库内直接运行，则使用根目录的 `1_input ~ 5_release`；在业务项目内多任务运行时，使用 `.workcheck/<任务名>/` 下的 `1_input / 3_runs / 4_review / 5_release`）：

- `1_input/raw.md`：原样追加用户每条输入（`## Input NNN`，UTF-8 + LF，永不改写旧输入）。
- `1_input/processed.md`：将输入整理为 `R*`（ACTIVE/SUPERSEDED）、`F*`、`I*`、`U*`（BLOCKING/NON_BLOCKING）、`M*` 与验收计划。
- `3_runs/round_NNN/`：冻结本轮 `input.md`、`assignment.md`、独立产物 `artifact/`、`work.md`、`check.md`、`evidence/`（有自动测试时开工前冻结 `verification.json`）。
- `4_review/REVIEW.md` 与 `decision.md`：本轮 60 秒异常优先验收单与决策记录。
- `5_release/release_NNN/`：经用户在聊天框确认“通过”后的不可变交付（含 `meta.md`、`artifact/`、`vsa.json`）。

## 第三步：静默驱动确定性检查（不打扰用户）

所有哈希、封存、分层验证与发布事务由 `<REPO_PATH>/2_tools/harness.py` 完成（仅 4 个内部命令，由 Agent 调用）：

1. 查状态：`python <HARNESS> --root <TASK_ROOT> status`
2. 冻结测试（如有 `verification.json`）：`python <HARNESS> --root <TASK_ROOT> check --round round_NNN --freeze`
3. 实施与独立检查：
   - Work 只改 `artifact/` 并提交 `work.md`；
   - 独立 Check（不同上下文/子代理，不轻信 `work.md` 自述）运行：`python <HARNESS> --root <TASK_ROOT> check --round round_NNN --work-agent <W> --check-agent <C>`；
   - 业务失败（`FAIL`）自动开下一轮返工；连续失败或 `failure_key` 振荡自动停机转人工（`BLOCKED_STALL`）。
4. 生成验收单：`python <HARNESS> --root <TASK_ROOT> review --round round_NNN --kind <PASS|BLOCKED_CHECK|BLOCKED_STALL|BLOCKED_GATE>`

## 第四步：在聊天框向用户呈报并落盘决定

- 把 `4_review/REVIEW.md` 的内容直接呈现在聊天框，突出：**需要人工决定 → 未验证与缺口 → 逐项需求验收（真实证据与 Oracle 等级）→ 实测改动**。
- 等用户在聊天框直接回复：
  - 用户说**通过 / 同意 / Approve** → Agent 调用：
    `python <HARNESS> --root <TASK_ROOT> decide --action approve`
    完成后告知发布路径 `5_release/release_NNN/`。
  - 用户说**打回 / 修改 + 意见** → Agent 调用：
    `python <HARNESS> --root <TASK_ROOT> decide --action reject --feedback "<用户原话>"`
    自动追加到 `1_input/raw.md` 并进入下一轮。
