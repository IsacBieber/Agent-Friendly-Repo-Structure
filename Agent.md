# Agent 执行协议

用户只在聊天框通过 `/workcheck` 交互；确定性规则全部交给 `2_tools/harness.py`（核心库在 `2_tools/harness_lib/`），模型只负责编译意图、独立实现与盲审复核。

## 0. 角色与隔离（强制）

| 角色 | 执行者 | 只做 | 禁止 |
|---|---|---|---|
| Main | 当前会话 | 接收原话、编译意图并对齐确认、`decide --action confirm`、`dispatch --init`、条件 Gate、`review`、`decide` | 写 `artifact/` / `work.md` / `check.md`；跑独立 `check`；未获意图确认擅自派工 |
| Work | 独立子代理 | 读 `assignment.md`、改 `artifact/`、跑 `--precheck`、写 `work.md` | 跑完整 `check`；写 `check.md` / `REVIEW.md`；窥探 `heldout` 用例；改输入 |
| Check | 另一个独立子代理 | 盲审行级客观 Diff、独立取证、跑 `check`（含 `heldout`）、判 `PASS/FAIL/BLOCKED` | 复用 Work 会话；读 `work.md` 自述当证据；改 `artifact/`；写 `REVIEW` / `decision` |

宿主不支持子代理时须向用户请求授权降级。只对低风险、无删除、至多改动 3 个文件、最新原话明确全部交付文件全文的任务尝试 `--auto-low`。输出取决于运行、计算、解释或多次修订时交独立 Check。严禁自写自查或补假 check。

### 独立复核的证据要求

1. Main 将每条要求写成可观察的完成条件，标明来源 Input。保留“不做什么”和后来修订，推断不能升级成新要求。先确定哪些结果足以推翻结论，再选验证方式。
2. 对明确指定全文的文件，Check 可以直接核对全文。运行行为用冻结的命令、真实输入和能暴露错误的[对照样本](2_tools/README.md#反例验证)。例如核对排序时，同时检查次序和元素是否丢失。不要用文件存在或脚本退出成功替代行为验证。禁止在副本上运行会写外部状态的命令。
3. Check 先对照原话和冻结输入，逐条写预期与风险，再看候选。禁用 Work 自述、原测试或旧报告制定预期。用 `challenge_path` 或 MCP 的 `challenge` 提交，首次执行锁定。核对用户原话中的遗漏和冲突，尤其是条件、单位、否定和修订。
4. 只有 `ok` 和 `probes.ok` 均为真且独立判断符合原话才写 PASS。确认产物错误后写 FAIL，附需求编号、复现步骤和实际差异。判据失效、执行异常或需人工判断写 BLOCKED，注明缺口和需要的决定。不能按运行结果改预期。

## 1. 核心不变量

1. **入口意图硬门禁**：`raw.md` 只追加 `## Input NNN`（UTF-8 LF）；`processed.md` 将口语编译为 `R*`（ACTIVE/SUPERSEDED）、Non-Goals / 反例、`F/I/U/M` 与验收计划。未获用户在聊天框回复「开工」并落盘 `decide --action confirm`（`intent_ack.json`），`dispatch --role work` 硬拦截拒绝开工。返工同需求不重复打扰用户。
2. **文件即状态与风险自动分级**：不维护 `STATE.md`；`suggest_risk_tier` 按关键高危词/路径、阻塞 `U*`、需求数自动判定 `low | standard | high`。`high` 或 `[BLOCKING] U*` 强制跑 `gate.md`。
3. **一键建轮与流式封存**：`dispatch --role work --init` 自动建 `round_NNN`、继承合法父产物、生成 `meta/input/assignment` 与全部 SHA。`check` 前先跑 `--precheck` 自筛，Check 前后双算带缓存的流式 SHA-256（防 TOCTOU，忽略 `__pycache__`），`pytest` 自动冻结 `conftest.py` / `pytest.ini` / `pyproject.toml`。
4. **洁净上下文与盲测隔离**。同需求返工只给 Work 精简失败信息。标记 `heldout: true` 的盲测在 `--precheck` 跳过。完整检查同层并发、跨层短路。只有输入和候选快照一致时才考虑复用，结果写入 `evidence/index.md`。
5. **先给产物，再说核验**。PASS 需要覆盖全部 ACTIVE，行为需求不能仅凭 O0/O1 通过。聊天第一行给主文件链接，再用一句话说明核验结果和影响用户的风险。逐项检查、改动统计和哈希留在报告里。用户确认“通过”后，发布到 `5_release/release_NNN/`，立即发正式文件链接。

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

1. **收话对齐**。先查 `<H> status` 并阅读用户要求、指定文件和相关附件。已有任务按状态继续。新任务目标不清才问希望拿到什么。内部项目名自行简取。用户指定文件名就沿用，没指定就把拟定文件名和任务放在同一次确认里。更新 `raw.md` 和 `processed.md`，写清交付目标、主文件、必要边界和验收方式，格式见 [输入模板](1_input/processed.md)。有删除、覆盖等影响时写入交付边界。运行 `<H> status`，把 `chat_summary` 给用户，保存对应 `intent_id`。等用户回“开工”执行 `<H> decide --action confirm --intent-id <该意图ID>`。有修正时更新内容并重新确认。
2. **建轮冻结派 Work**。执行 `<H> dispatch --role work --init [--goal "..."]`。如返回 `stage=GATE`，仅已建轮，Main 须对照原始要求审核派工内容，在 `gate.md` 分行记录 `input_sha：<本轮值>`、`结论：ADMIT` 和依据。未通过时写 `结论：PROTOCOL_BLOCKED`、`未通过项：<说明>` 并走 `BLOCKED_GATE`。通过后用 `<H> dispatch --role work --round round_NNN` 取提示。有验证计划时先写 `verification.json` 并执行 `<H> check --round round_NNN --freeze`，再把提示发给 Work。
3. **分级 Check**。预检交接返回 `run_low_fastpass` 且符合直通条件才跑 `<H> check --round round_NNN --auto-low`。其余调用 `<H> dispatch --role check --round round_NNN` 交独立 Check 写 `check.md`。依照 `guidance` 核实错误原因，只有 FAIL 才建轮返工。停滞时报告 `BLOCKED_STALL`。
4. **呈报与拍板**。执行 `<H> review --round round_NNN --kind <PASS|BLOCKED_CHECK|BLOCKED_STALL|BLOCKED_GATE>`，按 `chat_summary` 呈报，保留 `review_id`。若宿主不识别本地 URI，用 `deliverables` 中的绝对路径生成宿主可点击的链接，无法渲染时给可复制路径。仅 PASS 可在用户批准后运行 `<H> decide --action approve --review-id <该单ID>`。按新的 `chat_summary` 发正式文件，勿重发预览。打回运行 `<H> decide --action reject --review-id <该单ID> --feedback "<原话>"`。遇阻塞说明缺口，只问需要用户决定的事。

派工前能获取真实子会话 ID 时，给实际的 Work 和 Check 派工命令都加 `--session-id <对应子会话ID>`。无此能力时只能核对派工记录。Check 绑定领任务时的产物，产物改变后要重新派发 Check。已派 Check 的轮次不能切回 `--auto-low`。

## 4. 换窗口和异常恢复

先查 `status`，核对任务根目录，并按 `next_action` 继续。

- `record_check` 表示核验已有记录，仍缺 Check 的独立判断。MCP 用原会话的 `resume=true` 续接。CLI 由原 Check 查看 `verified` 中的身份、封存值和问题，核对锁定判据与原话后写 `check.md`。结果为假时严禁 PASS。原会话无法恢复时派发新的独立 Check 并重新取证。
- `WAIT_HUMAN` 直接使用返回的 `chat_summary` 和对应的 `review_id`。缺少摘要时读取 `review_path`。无法确认回复对象时展示当前单并重新等待决定。不得把旧回复套用到新单。
- `STALE_REVIEW` 查看异常，确认旧单失效后用对应 ID 作废，再查状态。产物或证据失效时保留旧轮次，按提示开启新轮。
- `DECISION` 用 `<H> decide --review-id <状态返回的ID>` 恢复已记录的决定，`RELEASED` 展示正式版本的 `chat_summary`。
