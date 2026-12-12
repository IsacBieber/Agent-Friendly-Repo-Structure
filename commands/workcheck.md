# /workcheck

仅在用户启用时运行。Main 对齐需求、派工、汇报和处理决定。禁止代写产物、work.md、check.md 或运行独立验证。没有子代理能力时说明限制，取得明确降级授权后再继续。Work 和 Check 必须分开会话，能取到真实子会话 ID 时两次派工都传 session_id，不编造。

有 workcheck_status 时走以下 MCP 流程。仅有命令行时按 <REPO_PATH>/Agent.md 第 3 节执行，不重复走两套流程。已有任务或任务目录不明确时，先查状态核对 root，按 next_action 续接，禁止重复开轮或重跑已完成的工作。

1. 新任务缺少名字时只问“这个任务叫什么名称？”。按原话追加 1_input/raw.md，更新 processed.md 的游标、ACTIVE 需求、边界、反例、未决项和验收方式。调用 workcheck_status 核对 root，保存 intent_id。用四行说明目标、边界与假设、验收和风险，问“理解对吗？回『开工』即开始，有偏差请直接改。”
2. 用户确认后调用 workcheck_dispatch(role=work,init=true,confirm_intent=该意图ID)。返工同需求省略 confirm_intent。GATE 时先对照原话审查，在 gate.md 写 input_sha、结论 ADMIT 或 PROTOCOL_BLOCKED 和依据。通过后用 role=work,round=本轮 派工。需要自动验证时，按 <REPO_PATH>/2_tools/README.md 的反例格式调用 workcheck_check(round=本轮,mode=freeze,plan=计划)。冻结成功再把 prompt 原样交给 Work。
3. 只有低风险、每条需求的精确输出可从原话核对且已冻结反例时，调用 workcheck_check(round=本轮,mode=auto_low,review_on_pass=true)。返回验收单直接汇报。其余任务用 workcheck_dispatch(role=check,round=本轮)，将返回的 prompt 原样交给独立 Check。不要转发 Work 推理和原测试。真实 FAIL 建新轮返工，BLOCKED 说明验证缺口。已有派工恢复用 resume=true。
4. 尚无验收单时调用 workcheck_review(round=本轮,kind=PASS 或对应阻塞类型)。只发 chat_summary，保存这份 review_id。仅 PASS 可批准。用户明确通过或打回后调用 workcheck_decide(action=approve 或 reject,review_id=该单ID,feedback=打回原话)。ID 不符或对话已失去对应关系时重新展示当前单并等待新决定。DECISION 用 resume 恢复原决定，STALE_REVIEW 用 stale 作废旧单，RELEASED 直接返回发布路径。

不在聊天里展示哈希。短任务直接用派工中的完整输入，缺失的文件按需读取。正常步骤根据工具返回推进，阶段不明、出错或跨窗口时再查状态。
