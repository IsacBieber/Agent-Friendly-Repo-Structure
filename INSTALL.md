# 安装指南

> 目标：装完之后，你**只在聊天框输入 `/workcheck`** 就能用，不需要记任何 CLI 命令，也不需要手动改流程文件。

## 前置条件

- **Python 3.9+**（`2_tools/harness.py` 仅使用标准库，零 `pip` 依赖）。
- 设 `<REPO_PATH>` 为本仓库的本地绝对路径。

## 本地 MCP 接入

如果客户端支持 [MCP stdio](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)，建议一条连接对应一个可信的任务目录。客户端在连接期间复用 Python 进程，不需要启动 HTTP 服务或安装 Python MCP SDK。验证计划选择 pytest、Ruff 等工具时，须在执行命令的 Python 环境中提供相应工具。

在准备使用的那台电脑上，从仓库根目录执行下面一条命令。示例以本仓库作为任务根目录，若任务单独存放，将 `--root .` 改为 `--root "任务目录的绝对路径"`。

```powershell
python -B 2_tools/workcheck_mcp.py --root . --print-config mcpServers
```

使用 [OpenCode V2 的本地服务配置](https://opencode.ai/docs/mcp-servers/) 时改用下面的格式。

```powershell
python -B 2_tools/workcheck_mcp.py --root . --print-config opencode-v2
```

命令只输出 JSON。把生成的 `workcheck` 项合并到对应客户端的配置中，保留其他服务。重新连接后，调用 `workcheck_status` 核对返回的 `root` 是否正确。路径根据当前解释器、脚本和任务目录生成，换电脑或移动目录后重新生成即可。

如果客户端会给工具名加前缀，按五个 `workcheck_*` 工具的尾部名称识别。MCP 提供工具，`/workcheck` 快捷入口按下一节安装。仅连接 MCP 的窗口可以说“用 WorkCheck 处理这个任务”，要求 Agent 遵循仓库内的 `Agent.md`。

**权限边界**。MCP 只接收固定根目录下的任务调用，验证器仍会执行计划和独立反例指定的本地程序。只接入可信目录和可审核的验证命令。客户端应保留审批提示。服务端校验验收单 ID，用户是否实际授权仍由宿主把关。升级代码后需重启连接。已冻结的旧任务请用对应版本完成，避免混用验证器版本。

---

## 一、安装 `/workcheck` 斜杠命令（无需 Skill 系统）

> 说明：`commands/workcheck.md` 仅是斜杠命令安装模板（不属于运行时状态目录），装进你的客户端命令目录后，任务数据只读写 `1_input ~ 5_release`。

把 `<REPO_PATH>/commands/workcheck.md` 复制到你所用客户端的命令目录，并把文件中的 `<REPO_PATH>` 替换为实际本地路径：

| 客户端 | 目标文件 |
|---|---|
| Claude Code（全局） | `~/.claude/commands/workcheck.md` |
| OpenCode（全局 / 项目） | `~/.config/opencode/commands/workcheck.md` 或 `<PROJECT>/.opencode/commands/workcheck.md` |
| Codex / 其他支持自定义命令的客户端 | 对应客户端的 `commands/workcheck.md` |

Windows PowerShell 示例（安装到 Claude Code）：

```powershell
$repoPath = (Resolve-Path -LiteralPath ".").Path
$target = Join-Path $HOME ".claude\commands"
New-Item -ItemType Directory -Force -Path $target | Out-Null
$template = Get-Content -Raw -Encoding UTF8 -LiteralPath (Join-Path $repoPath "commands\workcheck.md")
$template.Replace("<REPO_PATH>", $repoPath) |
  Set-Content -Encoding UTF8 -LiteralPath (Join-Path $target "workcheck.md")
```

---

## 二、安装后怎么用（全程只在聊天框）

1. 在聊天框输入 **`/workcheck`**。
2. 没带任务名时，Agent 只会问一句：**“这个任务叫什么名称？”**；填完后 Agent 会发一份 **4 行意图对齐单**，你回复 **“开工”** 才解锁执行。
3. Agent 自动在后台一键建轮、隔离执行、盲审与盲测验证，最后只把 **结论、产物目录、`4_review/REVIEW.md` 路径与风险提示** 发到聊天框（不贴满屏 SHA256 哈希）。
4. 你回复 **“通过”**（原子发布到 `5_release/release_NNN/`，多版本自动递增且串联 `supersedes`）或 **“打回：具体意见”**（追加进 `1_input/raw.md` 自动返工）。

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
