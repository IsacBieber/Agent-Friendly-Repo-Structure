# /workcheck

> 开工前先读 `<REPO_PATH>/Agent.md` 的「§0 角色与派发」。Main 不得自己写产物或跑 check。

你正在执行**任务粒度的可靠交付与验收流程**。用户只在聊天框交互；所有命令由你执行，但 **Work 和 Check 必须派给两个不同的子代理**，Main 只做调度。

## 第 0 步：先确认能不能派子代理（不能就停）

- 当前宿主必须支持 `subagent` / 独立会话。
- 如果**不支持派子代理**：立刻停下，告诉用户：
  > 当前客户端不支持子代理，Work/Check 无法隔离；按架构不能由我一个人代跑。请换支持子代理的客户端，或明确授权我降级为单 agent。
  未得到明确授权，不得继续。
- **Main 禁止**：写 `artifact/`、写 `work.md`、写 `check.md`、运行 `harness.py check`。
- 如果你已经自己动手写了产物或跑了 check：停止，本轮作废，按流程重开；不要补一份假的 check。

## 第 1 步：确认任务名称（Main）

- 用户没给任务名称时只问一句：
  > 这个任务叫什么名称？（简短标识即可，例如 `sim-calibration`，也可以顺带把需求发给我。）
- 用户已给名称和需求 → 直接进入下一步。

## 第 2 步：初始化与冻结（Main）

在当前工作区下建任务目录：模板仓库根目录用 `1_input ~ 5_release`；业务项目内多任务用 `.workcheck/<任务名>/`。

- `1_input/raw.md`：原样追加，只加 `## Input NNN`，UTF-8 + LF，永不改写旧输入。
- `1_input/processed.md`：整理成 `R* / F* / I* / U* / M*` + 验收计划。
- 建 `3_runs/round_NNN/`：冻结 `input.md`、`assignment.md`，准备独立 `artifact/`。
- 有自动验证时先写 `verification.json` 并冻结：
  `python <REPO_PATH>/2_tools/harness.py --root <TASK_ROOT> check --round round_NNN --freeze`

## 第 3 步：派发 Work 子代理（强制）

```bash
python <REPO_PATH>/2_tools/harness.py --root <TASK_ROOT> dispatch --role work --round round_NNN
```

- 把返回的 `prompt` **原样**交给一个 `subagent`（独立上下文）。
- Work 只改 `3_runs/round_NNN/artifact/`，自己写 `work.md`（必须含 `work_agent: <dispatch 返回的 agent>`）。
- 等它结束后，Main 只读返回摘要；**Main 不碰 artifact**。
- `work.md` 没出现 → 不进入下一步。

## 第 4 步：派发 Check 子代理（强制，必须是另一个）

```bash
python <REPO_PATH>/2_tools/harness.py --root <TASK_ROOT> dispatch --role check --round round_NNN
```

- 把 `prompt` 交给**另一个** `subagent`；优先不同模型家族/独立上下文。
- **禁止**复用 Work 的会话，禁止让 Work 自己检查。
- Check 自己跑 `harness.py check ... --work-dispatch ... --check-dispatch ...`，自己判 `PASS / FAIL / BLOCKED`。
- 没有 `dispatch --role check` 记录时，`harness.py check` 会直接拒绝。

## 第 5 步：验收与决定（Main）

1. 生成验收单：
   `python <REPO_PATH>/2_tools/harness.py --root <TASK_ROOT> review --round round_NNN --kind <PASS|BLOCKED_CHECK|BLOCKED_STALL|BLOCKED_GATE>`
2. 把 `4_review/REVIEW.md` 直接贴在聊天框：待决项 → 未验证缺口 → 逐项 R 证据与 Oracle 等级 → 实测改动。
3. 等用户回复：
   - **通过 / 同意 / Approve** → `harness.py decide --action approve`，回报 `5_release/release_NNN/`。
   - **打回 + 意见** → `harness.py decide --action reject --feedback "<用户原话>"`，自动进下一轮。

## 自检（每次结束前）

- Work 和 Check 是不是两个不同 agent（看 `evidence/work_agent.txt` 与 `check_agent.txt`）？
- 有没有任何一刻是 Main 自己写的 `artifact/`、`work.md`、`check.md`？
- 有没有 `dispatch_work.json` / `dispatch_check.json`？

任何一项为否：流程作废，向用户说明并重开，不要掩盖。
