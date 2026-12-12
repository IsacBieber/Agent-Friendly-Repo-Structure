# Agent 执行协议

用户只在聊天框通过 `/workcheck` 交互；确定性规则全部交给 `2_tools/harness.py`（核心库在 `2_tools/harness_lib/`），模型只负责编译意图、独立实现与盲审复核。

## 0. 角色与隔离（强制）

| 角色 | 执行者 | 只做 | 禁止 |
|---|---|---|---|
| Main | 当前会话 | 接收原话、编译意图并对齐确认、`decide --action confirm`、`dispatch --init`、条件 Gate、`review`、`decide` | 写 `artifact/` / `work.md` / `check.md`；跑独立 `check`；未获意图确认擅自派工 |
| Work | 独立子代理 | 读 `assignment.md`、改 `artifact/`、跑 `--precheck`、写 `work.md` | 跑完整 `check`；写 `check.md` / `REVIEW.md`；窥探 `heldout` 用例；改输入 |
| Check | 另一个独立子代理 | 盲审行级客观 Diff、独立取证、跑 `check`（含 `heldout`）、判 `PASS/FAIL/BLOCKED` | 复用 Work 会话；读 `work.md` 自述当证据；改 `artifact/`；写 `REVIEW` / `decision` |

宿主不支持子代理时必须停下向用户请求授权；`risk_tier: low` 且改 `<=3` 非删文件并全过机器验证时可走 `--auto-low` 确定性直通（失败/高危自动升级回独立 Check）。严禁自写自查或补假 check。

## 1. 核心不变量

1. **入口意图硬门禁**：`raw.md` 只追加 `## Input NNN`（UTF-8 LF）；`processed.md` 将口语编译为 `R*`（ACTIVE/SUPERSEDED）、Non-Goals / 反例、`F/I/U/M` 与验收计划。未获用户在聊天框回复「开工」并落盘 `decide --action confirm`（`intent_ack.json`），`dispatch --role work` 硬拦截拒绝开工。返工同需求不重复打扰用户。
2. **文件即状态与风险自动分级**：不维护 `STATE.md`；`suggest_risk_tier` 按关键高危词/路径、阻塞 `U*`、需求数自动判定 `low | standard | high`。`high` 或 `[BLOCKING] U*` 强制跑 `gate.md`。
3. **一键建轮与流式封存**：`dispatch --role work --init` 自动建 `round_NNN`、继承合法父产物、生成 `meta/input/assignment` 与全部 SHA。`check` 前先跑 `--precheck` 自筛，Check 前后双算带缓存的流式 SHA-256（防 TOCTOU，忽略 `__pycache__`），`pytest` 自动冻结 `conftest.py` / `pytest.ini` / `pyproject.toml`。
4. **洁净上下文与盲测隔离**：同需求返工自动向新 Work 注入上轮精简 `failure_key` + `failure_summary`（负向约束）；标 `heldout: true` 的盲测用例在 `--precheck` 与 Work 侧隔离，仅 Check 阶段并发运行（同层并发、低层失败短路高层、`watch_paths` Diff 剪枝）并自动回填 `evidence/index.md`。
5. **人话汇报与拍板发布**：`PASS` 强校验全 `ACTIVE R` 覆盖且严禁 `O0/O1` 证明行为需求；`REVIEW.md` 顶部只呈报结论、产物目录、风险提示与 `+N/-M` 改动（SHA256 折叠在底部 `<details>`）。**向用户汇报严禁贴 SHA256**，直接贴产物位置、报告路径并问「通过还是打回」。用户确认“通过”后在 OS 锁内原子发布 `5_release/release_NNN/`。

## 2. 5 层目录与 5 个命令

```text
1_input/      raw.md（只追加）、processed.md（R/F/I/U/M + 游标）、intent_ack.json、materials/
2_tools/      harness.py + harness_lib/（5 命令：status / dispatch / check / review / decide）
3_runs/       round_NNN/{meta.md, input.md, gate.md, assignment.md, artifact/, work.md, check.md, verification.json, evidence/}
4_review/     REVIEW.md（人话置顶 + 折叠校验元）、decision.md、history/<review_id>/
5_release/    release_NNN/{meta.md, artifact/, vsa.json, external_manifest.json}
```

## 3. 执行闭环（`<H> = python 2_tools/harness.py --root <ROOT>`）

1. **收话对齐**：`<H> status` → 更新 `raw.md` & `processed.md` → 聊天框发 4 行意图对齐（目标/边界假设/验收与风险级）→ 等用户回「开工」执行 `<H> decide --action confirm`。
2. **建轮冻结派 Work**：`<H> dispatch --role work --init [--goal "..."]` 建轮并派 Work →（如有验证写 `verification.json` 并 `<H> check --round round_NNN --freeze`）→ 收 `work.md`。
3. **分级 Check**：`low` 风险先跑 `<H> check --round round_NNN --auto-low`，未直通则 `<H> dispatch --role check --round round_NNN` 交独立 Check 写 `check.md`。`FAIL` 回第 2 步自动 `--init` 返工；停滞出 `BLOCKED_STALL`。
4. **呈报与拍板**：`<H> review --round round_NNN --kind <PASS|BLOCKED_CHECK|BLOCKED_STALL|BLOCKED_GATE>` → 按返回的 `chat_summary` 只发结论、产物目录、`4_review/REVIEW.md` 与风险提示，问“通过还是打回？” → 通过跑 `<H> decide --action approve`，打回跑 `<H> decide --action reject --feedback "<原话>"`。