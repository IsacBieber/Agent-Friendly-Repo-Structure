# 2_tools

`harness.py` 是给 **Agent** 调用的确定性引擎（Python 3.9+ 标准库，无第三方依赖；核心模块拆分在 `2_tools/harness_lib/`：`core.py` / `verify.py` / `workflow.py` / `review.py`）。**人类不需要手动敲命令**，只在聊天框通过 `/workcheck` 交互。

## 5 个内部命令

| 命令 | 作用 |
|---|---|
| `status` | 推导当前阶段：检查新输入 → `WAIT_HUMAN` → **`WAIT_INTENT_CONFIRM`（入口意图门禁）** → 条件 Gate → Work/Check → `BLOCKED_STALL` |
| `dispatch --role work\|check [--round round_NNN] [--init] [--risk-tier auto\|low\|standard\|high] [--goal "..."] [--force]` | `--init` 一键建轮（自动继承合法父产物、生成 `meta/input/assignment` 与 SHA）；强制校验已过 `intent_ack`；返工自动向 Work 注入精简失败负向约束；Check 注入 `+N/-M` 行级客观 Diff 并禁读 `work.md` |
| `check --round round_NNN [--freeze \| --precheck \| --auto-low \| --reuse-key KEY ...]` | 流式 1MB 分块缓存哈希 + 同层并发测试 + 跨层短路；`--precheck` 自动跳过 `heldout` 用例；`--auto-low` 低风险直通并在删文件/超 3 文件/高危触发时自动升级；TOCTOU 清缓存双算封存，自动回填 `evidence/index.md` |
| `review --round round_NNN --kind <PASS\|BLOCKED_CHECK\|BLOCKED_STALL\|BLOCKED_GATE>` | 强校验隔离与全 `ACTIVE R` 覆盖；生成人话置顶、SHA 折叠在底部 `<details>` 的 `4_review/REVIEW.md`，并返回可直接发聊天框的零哈希 `chat_summary` |
| `decide [--action confirm\|approve\|reject\|stale] [--feedback "..."]` | `confirm` 落盘 `1_input/intent_ack.json` 解锁开工；`approve` O(1) 定位轮次并在 OS 锁内原子发布 `5_release/release_NNN/`；`reject` 追加引用反馈到 `1_input/raw.md` |

失败时返回非零退出码并输出 JSON：`{"ok": false, "error": "...", "code": N, "details": {...}}`。