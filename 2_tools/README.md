# 2_tools

`harness.py` 是给 **Agent** 调用的确定性引擎（Python 3.9+ 标准库，无第三方依赖）。**人类不需要手动敲这些命令**，只在聊天框通过 `/workcheck` 交互。

## 5 个内部命令

| 命令 | 作用 |
|---|---|
| `status` | 推导当前阶段、异常、连续失败数及 `failure_key` 振荡停滞（`BLOCKED_STALL`） |
| `dispatch --round round_NNN --role work\|check` | 生成 Work/Check 子代理交接单与身份；Check 必须先有 Work dispatch |
| `check --round round_NNN [--freeze] [--work-agent W] [--check-agent C] [--work-dispatch DW] [--check-dispatch DC] [--reuse-key KEY]` | 一次完成：派工准入校验、`artifact/` 树哈希封存、Smith 规则分层验证漏斗（`O0~O3` Oracle 门控 + TOCTOU 双校验）、`evidence/index.md` 校验或跨祖先轮复用 |
| `review --round round_NNN --kind <PASS\|BLOCKED_CHECK\|BLOCKED_STALL\|BLOCKED_GATE>` | 强校验 PASS 条件与身份分离，生成 60 秒异常优先 `4_review/REVIEW.md` 与 `PENDING` 决策入口 |
| `decide [--action approve\|reject\|stale] [--feedback "..."]` | OS 锁（`.harness.lock`）内自动恢复中断事务、落盘聊天框决定；`approve` 两阶段原子发布 `5_release/release_NNN/`（含 `vsa.json`）；`reject` 加 `> ` 引用追加到 `1_input/raw.md` |

`check` 会拒绝缺少 `dispatch_work.json` / `dispatch_check.json` 的调用，也会拒绝 agent 与 dispatch 不一致；Main 不能跳过派发自己跑。

失败时返回非零退出码并输出 JSON：`{"ok": false, "error": "...", "code": N, "details": {...}}`。
