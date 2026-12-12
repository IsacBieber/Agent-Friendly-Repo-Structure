# 项目：<待 Main Agent 命名>

已处理至：Input 000

> 本文件是 `raw.md` 的形式化编译合同，不是压缩摘要。
> 整理原则：每条 `R*` 写清达成条件、Non-Goals（明确不做什么）与关键边界反例；复杂需求标明建议风险分级 `risk_tier`（`low / standard / high`）。
> 未在聊天框确认 `decide --action confirm` 落盘 `intent_ack.json` 前，系统拦截开工。
> ID 只追加、永不复用；旧条目保留并明确标记状态。

尚无输入。

---

## 明确要求

<!-- 示例：- [R1][ACTIVE] 运行时间不超过 10 秒。来源：Input 001 -->
<!-- 被取代：- [R2][SUPERSEDED by R7（Input 003）] ... -->

## 明确事实

<!-- 示例：- [F1] 当前运行时间约为 18 秒。来源：Input 001 -->

## 推断

<!-- 示例：- [I1] 当前瓶颈可能与重复磁盘读取有关。依据：F1 -->

## 未明确事项

<!-- 示例：- [U1][BLOCKING] 标准测试机器未明确。来源：Input 001 -->
<!-- 状态只允许 BLOCKING / NON_BLOCKING / RESOLVED by ... -->

## 材料

<!-- 示例：- [M1] materials/baseline.log，sha256:<...>，来源：Input 001 -->
<!-- M 条目必填：路径、sha256、来源 Input；材料替换必须新 Input + 新 M -->

## 验收计划

<!-- 判定依据必须写清：结构检查 / golden 或 reference / 正反例 / 只能语义评价。 -->
<!-- 临时脚本单独不足以证明行为正确性；fresh: required 的验证项每轮必须重跑。 -->
<!-- `risk_tier: low` 简单任务可直接写单行验收标准（如 `- R1：通过 syntax_check + golden_cli`），无需强制展开下方 8 列表格。 -->

| Requirement | 完成条件 | 验证项（命令/工具） | 依赖与影响范围 | 判定依据/可信范围 | 执行时机 | 环境/种子 | fresh |
|---|---|---|---|---|---|---|---|
| R1 | ... | ... | ... | ... | 每轮受影响项 / PASS 前覆盖 | ... | 是/否 |
