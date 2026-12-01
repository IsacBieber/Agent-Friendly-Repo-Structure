# 安装指南

> 目标：装完之后，你**只在聊天框输入 `/workcheck`** 就能用，不需要记任何 CLI 命令，也不需要手动改流程文件。

## 前置条件

- **Python 3.9+**（`2_tools/harness.py` 仅使用标准库，零 `pip` 依赖）。
- 设 `<REPO_PATH>` 为本仓库的本地绝对路径。

---

## 一、安装 `/workcheck` 斜杠命令（无需 Skill 系统）

把 `<REPO_PATH>/commands/workcheck.md` 复制到你所用客户端的命令目录，并把文件中的 `<REPO_PATH>` 替换为实际本地路径：

| 客户端 | 目标文件 |
|---|---|
| Claude Code（全局） | `~/.claude/commands/workcheck.md` |
| OpenCode（全局 / 项目） | `~/.config/opencode/commands/workcheck.md` 或 `<PROJECT>/.opencode/commands/workcheck.md` |
| Codex / 其他支持自定义命令的客户端 | 对应客户端的 `commands/workcheck.md` |

Windows PowerShell 示例（安装到 Claude Code）：

```powershell
New-Item -ItemType Directory -Force "$HOME\.claude\commands" | Out-Null
(Get-Content -Raw "<REPO_PATH>\commands\workcheck.md") -replace "<REPO_PATH>", "<REPO_PATH>" |
  Set-Content -Encoding UTF8 "$HOME\.claude\commands\workcheck.md"
```

---

## 二、安装后怎么用（全程只在聊天框）

1. 在聊天框输入 **`/workcheck`**。
2. 没带任务名时，Agent 只会问一句：**“这个任务叫什么名称？”**，填完名称和需求就开始执行。
3. Agent 自动在后台完成输入留痕、每轮产物隔离、分层机器验证与独立复核，最后把 **60 秒验收单**（`4_review/REVIEW.md`）直接发在聊天框。
4. 你在聊天框直接回复 **“通过”**（自动发布到 `5_release/release_NNN/`）或 **“打回：具体意见”**（自动追加到 `1_input/raw.md` 开下一轮）。

---

## 三、接入 `IsacBieber/agent-orchestrator`（可选）

1. 以本仓库为单任务源目录（确保 `1_input/raw.md` 为 UTF-8 + LF，且无未决 `4_review/decision.md`）。
2. 在 `agent-orchestrator` 中通过 `--runners` 指向对应 runner 清单；多模型隔离由 `RoleRouter` 负责。
3. 批准发布后，`5_release/release_NNN/` 会同时包含 `meta.md`、`artifact/` 与 `vsa.json`，可直接用于 DAG 的 `exports` / `imports` 跨任务交接。

---

## 四、自检

在 `<REPO_PATH>` 下运行：

```bash
python 2_tools/harness.py --root . status
```

返回包含 `"protocol_version": "2.2.2"` 的 JSON 且退出码为 `0` 即安装可用。
