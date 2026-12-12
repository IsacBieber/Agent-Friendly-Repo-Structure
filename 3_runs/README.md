# 3_runs

所有执行历史。Round 是 append-only 的一等公民。

```text
3_runs/
└── round_NNN/
    ├── meta.md              轮次身份（含 risk_tier、assignment_sha 冻结锚点）
    ├── input.md             processed 的冻结快照
    ├── gate.md              仅 high 风险或含 [BLOCKING] U* 时创建
    ├── assignment.md
    ├── artifact/            独立产物快照，WORK 提交后封存
    ├── work.md              WORK marker + work_agent + artifact_sha
    ├── check.md             CHECK marker（结论 PASS/FAIL/BLOCKED、check_agent、artifact_sha）
    ├── verification.json    可选：机器验证计划（冻结后生成 verification.lock.json）
    └── evidence/
        ├── artifact.manifest 确定性封存清单（含外部 candidate_files）
        ├── index.md          单项证据明细（机器检查自动同步 + 人工/脚本条目）
        ├── scripts/          本轮验证脚本
        └── ...               dispatch_*.json、run-*/receipt.json、原始输出
```

## 规则

- **状态只由文件推导**：不写“本轮状态”；`work.md` / `check.md` 存在且合法才是阶段完成。
- **原子提交**：报告先写 `.tmp`，校验后原子改名；`.tmp` 不算完成。
- **分层不可变**：`work.md` 提交后封存 `artifact/`；终结型 Review（`PASS` / `BLOCKED_CHECK` / `BLOCKED_STALL` / `BLOCKED_GATE`）生成后整轮不可变。
- **封存**：`check` 在执行验证前后双算 `artifact_manifest` 防 TOCTOU，`work.md` 声明的 `artifact_sha` 必须精确一致且不得省略。
- **父产物**：新 Round 只继承最近一个结论为 PASS 或 FAIL、身份一致且 artifact 哈希匹配的合法 Check Round；BLOCKED 与无效 check 排除，Release 不作为父对象。
- **正式结论**：`check.md` 只允许 `PASS / FAIL / BLOCKED`。
- **证据复用按验证项**：`evidence_key` 匹配且非 `fresh: true` 才可跨祖先轮复用；支持按 `watch_paths` Diff 影响的机器验证 Early Cutoff。
- **check_agent 写权限**：当前 `evidence/**`、最终 `check.md`；不得修改 `artifact/`、`2_tools/`。

## 命名

`round_001`、`round_002`……连续递增，不预留、不跳号、不复用。
