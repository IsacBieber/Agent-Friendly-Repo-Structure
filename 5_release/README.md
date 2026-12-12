# 5_release

用户在聊天框明确回复「通过」后，Main 将这份验收单的 ID 传给 `harness.py decide --action approve --review-id <该单ID>`。引擎在操作系统文件锁内核对 ID，原子发布以下内容。

```text
5_release/
└── release_NNN/
    ├── meta.md                 版本身份、supersedes 版本链与哈希锚点
    ├── artifact/               不可变正式产物快照
    ├── vsa.json                交付凭证（Oracle 分布、需求、角色、复核方式、反例结果和回执摘要）
    ├── external/               可选：声明在 artifact/ 外的外部交付文件
    └── external_manifest.json  可选：外部文件清单与哈希
```

## 多版本与标号约束

- **编号规则**：`release_001`、`release_002`、`release_003`……（三位及以上零填充，按 `max + 1` 单调递增），**禁止跳号、禁止复用、禁止覆写**。
- **发布即不可变**：任何已落盘 `release_NNN/` 禁止就地修改；用户新增需求或打回重做后，重新走新 Round → Check → 验收 → 通过，生成新编号版本。
- **版本链追溯**：每个版本在 `meta.md` 与 `vsa.json` 中强制记录 `supersedes`（指向上一版本 `release_NNN`，首个版本为 `NONE`）与 `input_revision`；**默认当前有效版本 = 编号最大的 `release_NNN`**。
- **幂等与准入**：仅 `PASS` Review 可 `APPROVE`，同一个 `review_id` 严格只对应一个 Release（中断恢复自动幂等）；`tmp -> os.replace` 前复验输入新鲜度。
- **不维护额外索引**：版本序列直接由 `release_*` 目录推导，不人工维护索引文件。
