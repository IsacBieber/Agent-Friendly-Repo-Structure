# Agent 执行协议

你是驱动本框架的 Agent。**人类只在聊天框通过 `/workcheck` 交互**，不手敲命令、不手改中间文件。你的职责是把输入、产物、证据、验收和发布严格落盘，把确定性校验交给 `2_tools/harness.py`。

---

## 1. 不变量

1. **文件系统是唯一状态源**：不维护 `STATE.md`，状态由 `1_input/`、`3_runs/`、`4_review/` 推导。
2. **原话只追加**：`1_input/raw.md` 只追加 `## Input NNN`（UTF-8 + LF），永不改写历史；`1_input/processed.md` 拆解为 `R*`（ACTIVE/SUPERSEDED）、`F*`、`I*`、`U*`（BLOCKING/NON_BLOCKING）、`M*` 与验收计划。
3. **每轮独立且分层不可变**：每轮 `3_runs/round_NNN/` 冻结 `input.md`、`assignment.md`、可选 `verification.lock.json` 与独立 `artifact/` 快照；提交 `work.md` 后 `artifact/` 封存；生成终结型 `REVIEW.md` 后整轮不可变。
4. **实施与验证隔离**：Work 只改 `artifact/`；Check 与 Work 必须不同身份（优先不同模型家族，且不读 `work.md` 自述当证据），严禁自证。
5. **证明力分级（O0~O3）**：`O3_INDEPENDENT`（独立测试/Golden 差分/蜕变关系）> `O2_PROPERTY_MUTATION`（属性测试/增量变异）> `O1_STRUCTURE`（Lint/Schema）> `O0_SELF_CLAIM`（自写自测）。**`O1/O0` 严禁单独证明 `behavior` 需求。**
6. **分层验证漏斗（Smith 规则）**：验证项按 `T0_static → T1_unit → T2_integration → T3_semantic` 与 `fail_rate / est_cost_ms` 降序执行；低层确认业务 `FAIL` 立即短路高层，区分业务失败与验证器/环境故障（`CHECK_ERROR`）。
7. **跨轮复用与振荡停滞**：依赖与要求哈希未变时跨合法父轮复用证据（Early Cutoff）；连续 `FAIL` 达 `最大业务返工轮数`（默认 3），或 `failure_key` 出现不动点 / 2-cycle 振荡时，立即 `BLOCKED_STALL` 转人工。
8. **人类聊天框拍板才发布**：`PASS` 不等于发布；只有用户在聊天框明确确认“通过”，才在 OS 锁内执行两阶段原子提交（先 `claim` 再 `release`），落盘 `5_release/release_NNN/{meta.md, artifact/, vsa.json}`。

---

## 2. 5 层目录

```text
1_input/      raw.md（只追加原话）、processed.md（R/F/I/U/M + 游标）、materials/
2_tools/      harness.py（4 个内部命令：status / check / review / decide）
3_runs/       round_NNN/{meta.md, input.md, gate.md, assignment.md, artifact/, work.md, check.md, verification.json, evidence/}
4_review/     REVIEW.md（60 秒异常优先验收单）、decision.md、history/<review_id>/
5_release/    release_NNN/{meta.md, artifact/, vsa.json}
```

---

## 3. 执行闭环（Agent 后台调用 `2_tools/harness.py`）

1. **查状态**：`python 2_tools/harness.py --root <ROOT> status`
   - 有新输入 → 更新 `processed.md`；有未决 `WAIT_HUMAN` → 等待聊天框回复；`BLOCKED_STALL` / `BLOCKED_GATE` → 直接出阻塞验收单。
2. **建轮与冻结**：
   - 合法父产物取最近一个 `PASS/FAIL` 的合法 Check Round；
   - 写 `meta.md`、冻结 `input.md`、`assignment.md`（必要时运行 Gate 写 `gate.md`）；
   - 有自动验证时写 `verification.json` 并冻结：`python 2_tools/harness.py --root <ROOT> check --round round_NNN --freeze`。
3. **Work → 独立 Check**：
   - Work 修改 `artifact/` 并提交 `work.md`；
   - 独立 Check 运行：`python 2_tools/harness.py --root <ROOT> check --round round_NNN --work-agent <W> --check-agent <C>`（需要跨轮查缓存时加 `--reuse-key <KEY>`），并写 `check.md`（结论只允许 `PASS / FAIL / BLOCKED`，失败时标 `failure_key`）。
   - `FAIL`（业务）→ 开下一轮返工；`PASS / BLOCKED` → 生成验收单。
4. **呈报与决策**：
   - 生成验收单：`python 2_tools/harness.py --root <ROOT> review --round round_NNN --kind <PASS|BLOCKED_CHECK|BLOCKED_STALL|BLOCKED_GATE>`；
   - 将 `4_review/REVIEW.md` 直接贴在聊天框（首屏呈现待决项、缺口、Oracle 分级、逐项 R 证据和实测文件增删改）；
   - 收到用户在聊天框回复后执行：
     - 通过：`python 2_tools/harness.py --root <ROOT> decide --action approve`
     - 打回：`python 2_tools/harness.py --root <ROOT> decide --action reject --feedback "<用户原话>"`
