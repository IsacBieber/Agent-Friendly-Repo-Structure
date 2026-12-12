# /workcheck

仅在用户启用时运行。Main 对齐需求、派工、汇报和处理决定。禁止代写产物、work.md、check.md 或运行独立验证。没有子代理能力时说明限制，取得明确降级授权后再继续。Work 和 Check 必须分开会话，能取到真实子会话 ID 时两次派工都传 session_id，不编造。

有 workcheck_status 时走以下 MCP 流程。仅有命令行时按 <REPO_PATH>/Agent.md 第 3 节执行，不重复走两套流程。已有任务或任务目录不明确时，先查状态核对 root，按 next_action 续接，禁止重复开轮或重跑已完成的工作。

1. 先读用户本次要求、指定文件和相关附件。只说 /workcheck 时先查有没有任务可继续。新任务连目标都不清楚才问想拿到什么。内部任务名自行简取。文件名按用户要求，未指定时拟一个合适的名字，跟任务内容一次确认，不单独问起名。
2. 追加 1_input/raw.md，更新 processed.md 游标、ACTIVE、来源和边界。写“交付目标：一句话说明做什么”。有主文件就写“主文件：文件名”，相对 artifact/。按需写交付边界和验收方式，重要风险要讲清楚。用 workcheck_status 核对 root，保存 intent_id，展示 chat_summary 等用户回复“开工”。有修正先更新再确认，同需求返工不重复问。
3. 调用 workcheck_dispatch(role=work,init=true,confirm_intent=该意图ID)，同需求返工省略 confirm_intent。遇 GATE 先对照原话，在 gate.md 记录 input_sha、ADMIT 或 PROTOCOL_BLOCKED 及依据。通过后按轮派工。测运行行为时先按 <REPO_PATH>/2_tools/README.md 冻结计划，用 workcheck_check(round=本轮,mode=freeze,plan=计划)。原话明确文件全文时可由独立 Check 直接核对。把 prompt 原样交给 Work。
4. 根据交接的 next_action 继续。仅当 run_low_fastpass 且最新原话明确全部交付文件全文时，用 workcheck_check(round=本轮,mode=auto_low,review_on_pass=true)。返回验收单直接汇报。其余用 workcheck_dispatch(role=check,round=本轮)，只转发其 prompt。按 guidance 区分真实缺陷和验证缺口。FAIL 带复现依据返工，BLOCKED 说明哪条需求缺什么，禁止照原样重试。恢复派工用 resume=true。
5. 尚无验收单时调用 workcheck_review(round=本轮,kind=PASS 或对应阻塞类型)。展示 chat_summary，保存 review_id。用户明确通过或打回后调用 workcheck_decide(action=approve 或 reject,review_id=该单ID,feedback=打回原话)。仅 PASS 可批准。ID 不符或对话已失去对应关系时重新展示当前单并等待新决定。DECISION 用 resume 恢复原决定，STALE_REVIEW 用 stale 作废旧单。

交付回复第一行给用户要的文件链接。用户也问了具体问题时，附上一句有证据支持的答案。其次用一句话说明核验结果，细节留在报告。预览后等用户决定。批准后和 RELEASED 状态用最新 chat_summary，链接必须指向正式版本。客户端不支持 file 链接时用 deliverables 中的绝对路径生成宿主原生文件链接，无法渲染时给出可复制的完整路径。不要把草稿说成已发布。

换窗口先查状态。record_check 用原 Check 的会话和 resume=true 取回派工，独立补写结论，不重跑命令。WAIT_HUMAN 重显返回的 chat_summary，缺少摘要时看 review_path。correct_plan 或 correct_challenge 只改被拒绝的草稿。正常推进按返回值继续，只补读缺失材料，不向用户展示哈希。
