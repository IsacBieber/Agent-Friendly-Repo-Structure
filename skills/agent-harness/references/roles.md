# 角色与交接

正式工作区里，Main / Work / Check 是三个不同执行身份。Main 只调度，不写候选、不跑验证判定。

## 身份

| 角色 | 允许 | 禁止 |
|---|---|---|
| Main | `status` / `admit` / `review` / `consume` / `release`；分配任务 | 改 artifact；跑 `seal`；跑 `evidence record` |
| Work | 改本轮 artifact；`seal --role work --agent <id>` | 跑 check；改输入/验收标准 |
| Check | 自己定验证项；`evidence record --role check --agent <id>`；判 PASS/FAIL/BLOCKED | 改 artifact；读 `work.md` 自述当证据 |

`work_agent` 与 `check_agent` 必须不同；`evidence/check_agent.txt` 与 `evidence/work_agent.txt` 由程序写入，冲突即拒绝。

## 交接单

Main 先运行：

```bash
python 2_tools/harness.py --root . handoff --role work  --round round_001
python 2_tools/harness.py --root . handoff --role check --round round_001
```

把输出原样交给对应的独立子代理（或独立会话/人）。

### Work 子代理提示

> 你是 Work。只改本轮 artifact，不跑 check。
> 先读 `input.md`、`assignment.md`、材料；完成后写 `work.md`（完成情况/实际修改/自测/未解决事项/追溯说明）。
> 然后运行：`python 2_tools/harness.py --root . seal --round round_NNN --role work --agent <id> --write`
> 返回 artifact_sha 与修改摘要。

### Check 子代理提示

> 你是 Check，身份必须不同于 Work。不要读 `work.md` 的自述，不要相信实施方结论。
> 只读 `input.md`、`assignment.md`、当前候选、`2_tools/`。
> 自己定验证项，跑 `evidence record --round round_NNN --role check --agent <id> ...` 保存原始输出与身份。
> 自己判 `PASS / FAIL / BLOCKED`，业务失败与验证器/环境故障分开；不写 `REVIEW.md` / `decision.md`。

## 说明

同一账户下无法做到密码学隔离；`--role/--agent` 的作用是拒绝同一身份自跑、把交接写进文件并留下审计痕迹。
