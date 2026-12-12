"""Workflow state machine, one-shot round scaffold, rework continuation & check evaluation."""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import tempfile
import uuid

from .core import (
    CHECK_VERDICTS,
    RISK_TIERS,
    HarnessError,
    _external_candidate_files,
    _read_text_lines_safe,
    artifact_manifest,
    check_assignment_admit,
    clear_sha_cache,
    diff_round_artifacts,
    diff_round_line_stats,
    extract_failure_keys,
    is_intent_confirmed,
    make_identity,
    must,
    parse_fields,
    processed_requirements,
    raw_inputs,
    raw_prefix,
    read_agent,
    read_dispatch,
    read_json,
    read_text,
    record_agent,
    round_dirs,
    sha_file,
    sha_text,
    strip_html_comments,
    suggest_risk_tier,
    utc_now,
    verify_evidence_index,
    write_atomic,
)
from .core import lookup_ancestor_evidence
from .verify import (
    _v_failure_summary,
    _v_load_plan,
    _v_run_check,
    _v_tool_result,
    latest_verify_summary,
    run_verify_action,
)


def _risk_tier(rdir: Path) -> str:
    meta = parse_fields(read_text(rdir / "meta.md")) if (rdir / "meta.md").is_file() else {}
    tier = str(meta.get("risk_tier", "standard")).strip().lower()
    return tier if tier in RISK_TIERS else "standard"


def _has_blocking_u(rdir: Path) -> bool:
    if not (rdir / "input.md").is_file():
        return False
    clean = strip_html_comments(read_text(rdir / "input.md"))
    return bool(re.search(r"\[U\d+\]\[BLOCKING\]", clean))


def _compute_stall(root: Path, start_round: Path | None, target_input_sha: str, max_rework: int) -> tuple[int, str | None]:
    fail_count = 0
    fail_key_chain = []
    cur_round = start_round
    visited = set()
    while cur_round is not None and cur_round.is_dir() and cur_round.name not in visited:
        visited.add(cur_round.name)
        c_meta = parse_fields(read_text(cur_round / "meta.md")) if (cur_round / "meta.md").is_file() else {}
        c_input_sha = sha_file(cur_round / "input.md") if (cur_round / "input.md").is_file() else "NONE"
        if c_input_sha != target_input_sha:
            break
        c_path = cur_round / "check.md"
        if not c_path.is_file():
            break
        c_text = read_text(c_path)
        cv = parse_fields(c_text).get("结论")
        if cv != "FAIL":
            break
        fail_count += 1
        fail_key_chain.append(extract_failure_keys(c_text))
        p_next = c_meta.get("parent_round", "NONE")
        cur_round = (root / "3_runs" / p_next) if p_next not in ("NONE", "") else None

    stall_reason = None
    if fail_count >= max_rework:
        stall_reason = "max_rework"
    elif len(fail_key_chain) >= 2 and fail_key_chain[0] and fail_key_chain[0] == fail_key_chain[1]:
        stall_reason = "fixed_point"
    elif len(fail_key_chain) >= 3 and fail_key_chain[0] and fail_key_chain[0] >= fail_key_chain[2]:
        stall_reason = "oscillation_2cycle"
    return fail_count, stall_reason


def cmd_status(args) -> dict:
    root = Path(args.root).resolve()
    rounds = round_dirs(root)
    raw_path = root / "1_input" / "raw.md"
    proc_path = root / "1_input" / "processed.md"
    out = {"root": str(root), "protocol_version": "2.2.2", "rounds": [r.name for r in rounds], "anomalies": []}
    cursor = "000"
    max_rework = 3
    ptext = ""
    if proc_path.is_file():
        ptext = read_text(proc_path)
        fields = parse_fields(ptext)
        cur = fields.get("已处理至", "Input 000")
        m = re.search(r"(\d{3,})", cur)
        cursor = m.group(1) if m else "000"
        m2 = re.search(r"最大业务返工轮数\s*[:：]\s*(\d+)", ptext)
        if m2:
            max_rework = int(m2.group(1))
    raw_max = "000"
    if raw_path.is_file():
        _, sections = raw_inputs(raw_path)
        nums = [s[0] for s in sections]
        raw_max = nums[-1] if nums else "000"
        out["raw_max_input"] = f"Input {raw_max}"
        out["raw_prefix_sha"] = raw_prefix(root, cursor)["sha256"]
    out["processed_cursor"] = f"Input {cursor}"
    out["max_business_rework"] = max_rework

    if raw_max != "000" and int(raw_max) > int(cursor):
        out.update(stage="INPUT_PROCESSING", next_action="process_new_input")
        return out

    review_path = root / "4_review" / "REVIEW.md"
    decision_path = root / "4_review" / "decision.md"
    if decision_path.is_file():
        dec = parse_fields(read_text(decision_path))
        rid = dec.get("review_id", "NONE")
        dv = dec.get("决策", dec.get("decision", "PENDING"))
        if dv != "PENDING":
            out.update(stage="DECISION", next_action="run_decide", decision=dv, review_id=rid)
            return out
        if rid not in ("NONE", ""):
            rk = parse_fields(read_text(review_path)).get("review_kind") if review_path.is_file() else dec.get("review_kind")
            out.update(stage="WAIT_HUMAN", next_action="wait_human_in_chat", review_id=rid, review_kind=rk)
            return out

    if not rounds:
        if raw_max != "000" and proc_path.is_file():
            confirmed, _ = is_intent_confirmed(root)
            s_tier, s_reasons = suggest_risk_tier(ptext)
            out["suggested_risk_tier"] = s_tier
            out["risk_reasons"] = s_reasons
            out["intent_confirmed"] = confirmed
            if not confirmed:
                out.update(stage="WAIT_INTENT_CONFIRM", next_action="confirm_intent_in_chat")
                return out
        out.update(stage="NO_ROUND", next_action="dispatch_work_init")
        return out

    latest = rounds[-1]
    ident = make_identity(root, latest)
    out["latest_round"] = latest.name
    meta = ident["meta"]
    risk_tier = _risk_tier(latest)
    out["risk_tier"] = risk_tier
    out["input_revision"] = meta.get("input_revision")

    if raw_max != "000" and proc_path.is_file():
        proc_sha = sha_file(proc_path)
        if proc_sha != ident["input_sha"]:
            confirmed, _ = is_intent_confirmed(root, proc_sha)
            s_tier, s_reasons = suggest_risk_tier(ptext)
            out["suggested_risk_tier"] = s_tier
            out["risk_reasons"] = s_reasons
            out["intent_confirmed"] = confirmed
            if not confirmed:
                out.update(stage="WAIT_INTENT_CONFIRM", next_action="confirm_intent_in_chat")
                return out
            out.update(stage="NEW_INPUT_READY", next_action="dispatch_work_init")
            return out

    work = latest / "work.md"
    check = latest / "check.md"
    if not work.is_file():
        confirmed, _ = is_intent_confirmed(root, ident["input_sha"])
        out["intent_confirmed"] = confirmed
        if not confirmed:
            out.update(stage="WAIT_INTENT_CONFIRM", next_action="confirm_intent_in_chat")
            return out

    gate_path = latest / "gate.md"
    gate_verdict = None
    if gate_path.is_file():
        gate_fields = parse_fields(read_text(gate_path))
        gate_verdict = gate_fields.get("结论")
        out["gate_verdict"] = gate_verdict
        if gate_fields.get("input_sha") not in (None, ident["input_sha"]):
            out["anomalies"].append("gate.input_sha 与 input.md 不一致")
    else:
        ref = meta.get("gate_ref", "NONE")
        if ref in ("NONE", ""):
            if risk_tier == "high" or _has_blocking_u(latest):
                out.update(stage="GATE", next_action="run_gate")
                return out
        else:
            out["gate_reused_from"] = ref

    if gate_verdict == "PROTOCOL_BLOCKED":
        out.update(stage="BLOCKED_GATE", next_action="review_blocked_gate")
        return out

    if meta.get("assignment_sha") and meta.get("assignment_sha") != "NONE":
        if ident["assignment_sha"] != meta["assignment_sha"]:
            out["anomalies"].append("assignment_sha 与 meta 冻结锚点不一致")
            out.update(stage="PROTOCOL_ANOMALY", next_action="freeze_fix")
            return out

    parent_name = meta.get("parent_round", "NONE")
    parent_dir = (root / "3_runs" / parent_name) if parent_name not in ("NONE", "") else None

    if not work.is_file():
        fail_count, stall_reason = _compute_stall(root, parent_dir, ident["input_sha"], max_rework)
        out["consecutive_fail_rounds"] = fail_count
        if stall_reason:
            out.update(stage="BLOCKED_STALL", next_action="review_blocked_stall", stall_reason=stall_reason)
            return out
        if not (latest / "evidence" / "dispatch_work.json").is_file():
            out["anomalies"].append("尚未派发 Work 子代理")
            out.update(stage="WORK", next_action="dispatch_work")
            return out
        out.update(stage="WORK", next_action="run_work")
        return out

    if not check.is_file():
        if (latest / "evidence" / "dispatch_check.json").is_file():
            out.update(stage="CHECK", next_action="run_check")
            return out
        if risk_tier == "low" and (latest / "verification.lock.json").is_file():
            out.update(stage="CHECK", next_action="run_low_fastpass")
            return out
        out["anomalies"].append("尚未派发 Check 子代理")
        out.update(stage="CHECK", next_action="dispatch_check")
        return out

    check_fields = parse_fields(read_text(check))
    verdict = check_fields.get("结论")
    out["check_verdict"] = verdict
    if verdict not in CHECK_VERDICTS:
        out["anomalies"].append("check 结论非法；不构成正式 CHECK")
        out.update(stage="CHECK_INVALID", next_action="redo_check")
        return out
    if check_fields.get("artifact_sha") not in (None, ident["artifact_sha"]):
        out["anomalies"].append("check.artifact_sha 与当前 artifact 不一致")

    if verdict == "FAIL":
        fail_count, stall_reason = _compute_stall(root, latest, ident["input_sha"], max_rework)
        out["consecutive_fail_rounds"] = fail_count
        if stall_reason:
            out.update(stage="BLOCKED_STALL", next_action="review_blocked_stall", stall_reason=stall_reason)
            return out
        out.update(stage="REWORK", next_action="dispatch_work_init")
    elif verdict == "PASS":
        out.update(stage="REVIEW", next_action="generate_review")
    else:
        out.update(stage="BLOCKED", next_action="generate_blocked_review")
    return out


def _find_valid_parent_round(root: Path) -> tuple[Path | None, str | None]:
    for cand in reversed(round_dirs(root)):
        cpath = cand / "check.md"
        if not cpath.is_file():
            continue
        verdict = parse_fields(read_text(cpath)).get("结论")
        if verdict in ("PASS", "FAIL"):
            return cand, verdict
    return None, None


def _scaffold_next_round(root: Path, round_arg: str | None, risk_tier_arg: str, goal_arg: str) -> Path:
    proc_path = root / "1_input" / "processed.md"
    must(proc_path.is_file(), 24, "缺少 1_input/processed.md，无法自动建轮")
    proc_text = read_text(proc_path)
    p_fields = parse_fields(proc_text)
    cursor_str = p_fields.get("已处理至", "Input 000")
    m = re.search(r"(\d{3,})", cursor_str)
    cursor = m.group(1) if m else "000"
    raw_path = root / "1_input" / "raw.md"
    if raw_path.is_file():
        _, sections = raw_inputs(raw_path)
        nums = [s[0] for s in sections]
        raw_max = nums[-1] if nums else "000"
        must(raw_max == "000" or int(raw_max) == int(cursor), 25,
             f"存在未整理的新输入 Input {raw_max}，请先更新 processed.md")

    confirmed, cinfo = is_intent_confirmed(root)
    must(confirmed, 95, "尚未获得用户确认意图（请先发 4 行意图对齐并在用户回开工后执行 decide --action confirm）", cinfo)

    existing = round_dirs(root)
    if round_arg:
        must(bool(re.fullmatch(r"round_\d{3,}", round_arg)), 41, "非法 round 命名，必须为 round_NNN")
        rdir = root / "3_runs" / round_arg
        must(not rdir.exists(), 41, f"{round_arg} 已存在，不能重复 --init")
    else:
        nums = [int(p.name.split("_")[1]) for p in existing]
        nxt = (max(nums) + 1) if nums else 1
        rdir = root / "3_runs" / f"round_{nxt:03d}"

    parent_dir, parent_verdict = _find_valid_parent_round(root)
    parent_name = parent_dir.name if parent_dir else "NONE"
    art_dir = rdir / "artifact"
    ev_dir = rdir / "evidence"
    ev_dir.mkdir(parents=True, exist_ok=True)
    if parent_dir and (parent_dir / "artifact").is_dir():
        ignore_fn = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".pytest_cache", ".ruff_cache")
        shutil.copytree(parent_dir / "artifact", art_dir, ignore=ignore_fn)
    else:
        art_dir.mkdir(parents=True, exist_ok=True)

    input_path = rdir / "input.md"
    write_atomic(input_path, proc_text)
    input_sha = sha_file(input_path)

    if risk_tier_arg in ("low", "standard", "high"):
        risk_tier = risk_tier_arg
    else:
        risk_tier, _ = suggest_risk_tier(proc_text)

    reqs = processed_requirements(proc_text)
    active_ids = [rid for rid, info in reqs.items() if info["status"] == "ACTIVE"]
    must(bool(active_ids), 26, "processed.md 中没有任何 [R*][ACTIVE] 需求，无法自动建轮")
    r_lines = [f"- [{rid}] {reqs[rid]['text']}" for rid in active_ids]
    goal_line = (goal_arg or "").strip() or f"实现并交付 {'、'.join(active_ids)}，确保通过本轮验收检查。"
    extra_rework = []
    if parent_dir and parent_verdict == "FAIL" and (parent_dir / "check.md").is_file():
        fkeys = sorted(extract_failure_keys(read_text(parent_dir / "check.md")))
        extra_rework = ["", "## 上轮未通过项（来自 " + parent_name + "）", f"- failure_key：{', '.join(fkeys) or '见 Check 结论'}"]

    assign_lines = [
        f"input_revision：Input {cursor}",
        f"input_sha：{input_sha}",
        "",
        "## 本轮目标",
        "",
        goal_line,
        "",
        "## 必须完成",
        "",
        *r_lines,
        "",
        "## 相关 ACTIVE Requirements",
        "",
        *(f"- {rid}" for rid in active_ids),
        *extra_rework,
        "",
    ]
    assign_path = rdir / "assignment.md"
    write_atomic(assign_path, "\n".join(assign_lines))
    assign_sha = sha_file(assign_path)

    meta_lines = [
        f"round_id：{rdir.name}",
        f"parent_round：{parent_name}",
        f"risk_tier：{risk_tier}",
        f"input_revision：Input {cursor}",
        f"input_sha：{input_sha}",
        f"assignment_sha：{assign_sha}",
        "gate_ref：NONE",
        "",
    ]
    write_atomic(rdir / "meta.md", "\n".join(meta_lines))
    return rdir


def _build_rework_continuation(root: Path, rdir: Path) -> str:
    meta = parse_fields(read_text(rdir / "meta.md")) if (rdir / "meta.md").is_file() else {}
    p_name = meta.get("parent_round", "NONE")
    if p_name in ("NONE", ""):
        return ""
    p_dir = root / "3_runs" / p_name
    c_path = p_dir / "check.md"
    if not c_path.is_file():
        return ""
    c_text = read_text(c_path)
    c_fields = parse_fields(c_text)
    if c_fields.get("结论") != "FAIL":
        return ""

    fkeys = sorted(extract_failure_keys(c_text))
    lines = [f"[上轮失败与负向约束（来自 {p_name}，勿重复旧错）]"]
    lines.append(f"- 失败 key：{', '.join(fkeys) or 'NONE'}")
    if c_fields.get("未通过项") not in (None, "", "NONE", "无"):
        lines.append(f"- Check 未通过项：{c_fields['未通过项']}")

    summary = latest_verify_summary(root, p_dir)
    if summary and isinstance(summary.get("checks"), dict):
        for cid, info in summary["checks"].items():
            if info.get("status") not in ("FAIL", "CHECK_ERROR"):
                continue
            if info.get("heldout"):
                lines.append(f"- 盲测用例 {cid} 未通过：{info.get('note', '检查失败')}（隐藏测试路径已隔离）")
            else:
                fsum = (info.get("failure_summary") or info.get("note") or "").strip()
                first_lines = " | ".join(fsum.splitlines()[:6])
                lines.append(f"- 检查 {cid} ({info.get('status')})：{first_lines}")
    return "\n".join(lines)


def _has_heldout_checks(rdir: Path) -> bool:
    vpath = rdir / "verification.json"
    if not vpath.is_file():
        return False
    try:
        plan = json.loads(read_text(vpath))
    except (OSError, ValueError):
        return False
    return any(isinstance(c, dict) and bool(c.get("heldout")) for c in (plan.get("checks") or []))


def _format_objective_diff(root: Path, rdir: Path) -> str:
    meta = parse_fields(read_text(rdir / "meta.md")) if (rdir / "meta.md").is_file() else {}
    parent_name = meta.get("parent_round", "NONE")
    parent_dir = (root / "3_runs" / parent_name) if parent_name not in ("NONE", "") else None
    stats = diff_round_line_stats(rdir, parent_dir if parent_dir and parent_dir.is_dir() else None)
    ext_files = _external_candidate_files(root, rdir)

    added_s, mod_s, del_s = [], [], []
    for f in stats["files"]:
        tag = f"{f['path']} (+{f['added_lines']}/-{f['deleted_lines']})" if not f["binary"] else f"{f['path']} (binary)"
        if f["status"] == "added":
            added_s.append(tag)
        elif f["status"] == "modified":
            mod_s.append(tag)
        else:
            del_s.append(tag)
    tot = stats["totals"]
    lines = [
        f"[客观 Diff（相对 {parent_name if parent_dir and parent_dir.is_dir() else 'NONE'}｜总计 +{tot['added_lines']}/-{tot['deleted_lines']} 行）]",
        f"- 新增（{len(added_s)}）：{', '.join(added_s[:20]) or '无'}",
        f"- 修改（{len(mod_s)}）：{', '.join(mod_s[:20]) or '无'}",
        f"- 删除（{len(del_s)}）：{', '.join(del_s[:20]) or '无'}",
    ]
    if ext_files:
        lines.append(f"- 外部候选（{len(ext_files)}）：{', '.join(ext_files[:20])}")
    return "\n".join(lines)


def cmd_dispatch(args) -> dict:
    root = Path(args.root).resolve()
    role = args.role
    if getattr(args, "init", False):
        must(role == "work", 93, "只有 --role work 支持 --init 自动建轮")
        rdir = _scaffold_next_round(
            root,
            getattr(args, "round", None),
            getattr(args, "risk_tier", "auto") or "auto",
            getattr(args, "goal", "") or "",
        )
        round_name = rdir.name
    else:
        must(bool(getattr(args, "round", None)), 40, "缺少 --round（或对 work 加 --init 自动建轮）")
        round_name = args.round
        rdir = root / "3_runs" / round_name
        must(rdir.is_dir(), 40, "Round 不存在", {"round": round_name})

    dispatch_file = rdir / "evidence" / ("dispatch_%s.json" % role)
    existing = read_dispatch(rdir, role)
    if dispatch_file.is_file() and not getattr(args, "force", False):
        raise HarnessError(
            94,
            "%s 已派发（agent=%s，dispatch_id=%s），禁止静默覆写；如需重派请加 --force"
            % (role, existing.get("agent", "NONE"), existing.get("dispatch_id", "NONE")),
        )
    if role == "work" and dispatch_file.is_file() and getattr(args, "force", False) and (rdir / "work.md").is_file():
        raise HarnessError(94, "work.md 已存在，不能直接覆盖 Work dispatch；请先归档旧 work.md 或开启新 Round")

    token = uuid.uuid4().hex[:6]
    agent = "%s-%s-%s" % (role, round_name, token)
    dispatch_id = sha_text("|".join([role, round_name, agent, utc_now()]))[:32]
    ident = make_identity(root, rdir)

    if role == "work":
        confirmed, cinfo = is_intent_confirmed(root, ident["input_sha"])
        must(confirmed, 95, "当前需求尚未获用户确认意图（请先对齐并运行 decide --action confirm）", cinfo)
    else:
        work_dispatch = read_dispatch(rdir, "work")
        must(bool(work_dispatch), 93, "必须先派发 Work 子代理（dispatch --role work）")
        work_md = rdir / "work.md"
        must(work_md.is_file(), 93, "Work 尚未提交 work.md，不能派发 Check 子代理")
        must(
            parse_fields(read_text(work_md)).get("work_agent") == work_dispatch.get("agent"),
            93,
            "work.md 的 work_agent 与 Work dispatch 不一致，无法派发 Check",
        )
        must(work_dispatch.get("agent") != agent, 92, "Work 与 Check 不能是同一身份")
        check_agent_path = rdir / "evidence" / "check_agent.txt"
        if getattr(args, "force", False) and check_agent_path.is_file():
            shutil.move(str(check_agent_path), str(rdir / "evidence" / f"check_agent_archived_{token}.txt"))

    risk_tier = _risk_tier(rdir)
    entry_script = root / "2_tools" / "harness.py"
    if not entry_script.is_file():
        entry_script = Path(__file__).resolve().parent.parent / "harness.py"
    harness = 'python "%s" --root "%s"' % (entry_script, root)

    if role == "work":
        continuation = _build_rework_continuation(root, rdir)
        heldout_note = "- 本轮包含隐藏盲测（held-out）用例：严禁窥探或针对测试硬编码，须严格按规格通用实现。\n" if _has_heldout_checks(rdir) else ""
        prompt = (
            "[静态协议]\n"
            "- 角色：Work；只改本轮 artifact/（与计划声明的 candidate_files），禁跑完整 check，禁写 check.md/REVIEW.md，禁改输入。\n"
            "- 交差前先跑 --precheck 拿到真实 artifact_sha 并过 T0 静态检查；若同一 L0 报错连续 3 次未消，立即停止并在 work.md 标明阻塞（3-strike doom_loop）。\n"
            f"{heldout_note}"
            "- work.md 必须精确包含 `work_agent：<agent>`、`artifact_sha：<sha>`，以及完成/修改/自测/未决/追溯。\n"
            "[本轮任务]\n"
            f"round：{round_name}｜risk_tier：{risk_tier}｜agent：{agent}｜dispatch_id：{dispatch_id}\n"
            f"只读：3_runs/{round_name}/input.md、3_runs/{round_name}/assignment.md、1_input/materials/（如有）\n"
            f"预检：{harness} check --round {round_name} --precheck"
        )
        if continuation:
            prompt += "\n" + continuation
    else:
        work_dispatch = read_dispatch(rdir, "work")
        w_agent = work_dispatch.get("agent")
        w_did = work_dispatch.get("dispatch_id")
        diff_block = _format_objective_diff(root, rdir)
        prompt = (
            "[静态协议]\n"
            "- 角色：Check（严格 Reasoning-Blind）；禁止读或引用 work.md 自述当证据，禁改 artifact/，禁写 REVIEW.md/decision.md。\n"
            "- 审查两步法（Outcome not Path）：1. 先结合客观 Diff 提炼 3–5 条最高风险验收原则；2. 仅按命令输出与代码事实裁决，FAIL 必附 `file:line` 或可复现输出及 `failure_key`，严禁风格挑刺。\n"
            f"- 交付：独立写 3_runs/{round_name}/check.md（含 `结论：PASS|FAIL|BLOCKED`、`artifact_sha：<sha>`、`check_agent：{agent}`，失败标 `failure_key`）。\n"
            "[本轮任务]\n"
            f"round：{round_name}｜risk_tier：{risk_tier}｜agent：{agent}｜dispatch_id：{dispatch_id}｜work={w_agent}\n"
            f"只读：3_runs/{round_name}/input.md、3_runs/{round_name}/assignment.md、3_runs/{round_name}/artifact/、2_tools/\n"
            f"执行：{harness} check --round {round_name} --work-agent {w_agent} --check-agent {agent} --work-dispatch {w_did} --check-dispatch {dispatch_id}\n"
            f"{diff_block}"
        )
    record = {
        "role": role,
        "round": round_name,
        "agent": agent,
        "dispatch_id": dispatch_id,
        "risk_tier": risk_tier,
        "created_at": utc_now(),
        "prompt": prompt,
    }
    write_atomic(rdir / "evidence" / ("dispatch_%s.json" % role),
                 json.dumps(record, ensure_ascii=False, indent=2) + "\n")
    return {
        "ok": True,
        "role": role,
        "round": round_name,
        "scaffolded": bool(getattr(args, "init", False)),
        "agent": agent,
        "dispatch_id": dispatch_id,
        "risk_tier": risk_tier,
        "prompt": prompt,
    }


def _mode_sensitive_flag(args, rdir: Path) -> bool:
    return bool(getattr(args, "mode_sensitive", False)) or (
        str(parse_fields(read_text(rdir / "meta.md")).get("mode_sensitive", "")).lower() in ("true", "yes", "1")
        if (rdir / "meta.md").is_file()
        else False
    )


def _changed_files_for_round(root: Path, rdir: Path) -> tuple[list[str], list[str], int]:
    meta = parse_fields(read_text(rdir / "meta.md")) if (rdir / "meta.md").is_file() else {}
    p_name = meta.get("parent_round", "NONE")
    p_dir = (root / "3_runs" / p_name) if p_name not in ("NONE", "") else None
    diff = diff_round_artifacts(rdir, p_dir if p_dir and p_dir.is_dir() else None)
    changed = sorted(set(diff["added"]) | set(diff["modified"]) | set(diff["deleted"]))
    deleted_count = len(diff["deleted"])

    ext_files = _external_candidate_files(root, rdir)
    if ext_files:
        prev_cand = {}
        if p_dir and (p_dir / "evidence").is_dir():
            runs = sorted(
                (p for p in (p_dir / "evidence").glob("run-*") if p.is_dir() and (p / "receipt.json").is_file()),
                key=lambda p: p.stat().st_mtime,
            )
            if runs:
                try:
                    prev_cand = read_json(runs[-1] / "receipt.json").get("candidate") or {}
                except (OSError, ValueError):
                    prev_cand = {}
        if prev_cand:
            cur_cand = {f: sha_file(root / f) for f in ext_files if (root / f).is_file()}
            rdir_prefix = f"3_runs/{rdir.name}/"
            pdir_prefix = f"3_runs/{p_dir.name}/"
            for k in set(cur_cand) | {x for x in prev_cand if not x.startswith(pdir_prefix) and not x.startswith(rdir_prefix)}:
                if cur_cand.get(k) != prev_cand.get(k):
                    changed.append(k)
        else:
            changed.extend(ext_files)
    return sorted(set(changed)), ext_files, deleted_count


def _evaluate_round_check(
    root: Path,
    rdir: Path,
    mode_sensitive: bool,
    fail_fast: bool,
    work_agent: str,
    check_agent: str,
    require_freeze_if_plan: bool = True,
) -> dict:
    """Shared deterministic evaluation pipeline used by both --auto-low and full check."""
    admit = check_assignment_admit(root, rdir)
    artifact = rdir / "artifact"
    must(artifact.is_dir(), 50, "artifact 目录不存在")
    ext_files = _external_candidate_files(root, rdir)
    sha_start, manifest = artifact_manifest(artifact, mode_sensitive=mode_sensitive, root=root, external_files=ext_files)

    has_plan = (rdir / "verification.json").is_file()
    has_lock = (rdir / "verification.lock.json").is_file()
    if require_freeze_if_plan and has_plan and not has_lock:
        raise HarnessError(51, "存在 verification.json 但未冻结，请先运行 check --freeze")

    machine = run_verify_action(root, rdir, "run", fail_fast=fail_fast) if has_lock else None
    clear_sha_cache()
    sha_end, _ = artifact_manifest(artifact, mode_sensitive=mode_sensitive, root=root, external_files=ext_files)
    ev = verify_evidence_index(root, rdir)

    work_path = rdir / "work.md"
    work_sha = parse_fields(read_text(work_path)).get("artifact_sha") if work_path.is_file() else "NONE"
    toctou_ok = sha_start == sha_end
    sealed = (work_sha not in (None, "", "NONE") and work_sha == sha_start and toctou_ok)
    seal = {
        "artifact_sha": sha_start,
        "artifact_sha_end": sha_end,
        "toctou_ok": toctou_ok,
        "work_declared": work_sha,
        "sealed": sealed,
        "work_agent": work_agent,
        "check_agent": check_agent,
    }
    return {
        "admit": admit,
        "seal": seal,
        "manifest": manifest,
        "machine": machine,
        "ev": ev,
    }


def _run_precheck(root: Path, rdir: Path, mode_sensitive: bool) -> dict:
    admit = check_assignment_admit(root, rdir)
    ext_files = _external_candidate_files(root, rdir)
    artifact = rdir / "artifact"
    t0_results = {}
    remediation = []
    skipped_heldout = 0
    if (rdir / "verification.json").is_file():
        try:
            plan, _, _ = _v_load_plan(root, rdir)
            t0_checks = []
            for c in plan["checks"]:
                if c.get("heldout"):
                    skipped_heldout += 1
                    continue
                if c["tier"] == "T0_static":
                    t0_checks.append(c)
            with tempfile.TemporaryDirectory(prefix="precheck-") as tmp:
                tdir = Path(tmp)
                for chk in t0_checks:
                    folder = tdir / chk["id"]
                    rec = _v_run_check(root, chk, folder)
                    st, note = _v_tool_result(chk["tool"], folder, rec["returncode"], chk)
                    fs = _v_failure_summary(chk["tool"], folder, st, note) if st != "PASS" else ""
                    t0_results[chk["id"]] = {"status": st, "note": note, "failure_summary": fs}
                    if st != "PASS":
                        remediation.append(f"{chk['id']}: {note}")
        except (OSError, ValueError) as exc:
            t0_results["_plan_error"] = {"status": "INVALID", "note": str(exc), "failure_summary": str(exc)}
            remediation.append(f"verification.json: {exc}")

    sha, _ = (
        artifact_manifest(artifact, mode_sensitive=mode_sensitive, root=root, external_files=ext_files)
        if artifact.is_dir() or ext_files
        else ("NONE", "")
    )
    if not admit["ok"]:
        remediation.extend(admit["errors"])
    t0_ok = all(v["status"] == "PASS" for v in t0_results.values())
    checklist = [
        "work.md 必须包含 work_agent：<dispatch 分配的 agent>",
        f"work.md 必须包含 artifact_sha：{sha}",
        "若同一 L0 报错连续 3 次未消，立即停止并在 work.md 说明阻塞（3-strike doom_loop）",
    ]
    return {
        "ok": admit["ok"] and t0_ok,
        "mode": "precheck",
        "round": rdir.name,
        "artifact_sha": sha,
        "skipped_heldout": skipped_heldout,
        "admit": admit,
        "t0_checks": t0_results,
        "checklist": checklist,
        "remediation": remediation,
    }


def _run_auto_low(root: Path, rdir: Path, mode_sensitive: bool, fail_fast: bool) -> dict:
    must(_risk_tier(rdir) == "low", 52, "只有 meta.md 声明 risk_tier: low 的轮次才允许 --auto-low")
    work_dispatch = read_dispatch(rdir, "work")
    must(bool(work_dispatch), 93, "缺少 Work dispatch：先运行 dispatch --role work 并派发子代理")
    work_path = rdir / "work.md"
    must(work_path.is_file(), 93, "缺少 work.md：Work 子代理尚未提交")
    w_agent = parse_fields(read_text(work_path)).get("work_agent")
    must(w_agent == work_dispatch.get("agent"), 93, "work.md 的 work_agent 与 Work dispatch 不一致")
    must((rdir / "verification.lock.json").is_file(), 51, "--auto-low 需要已冻结的 verification.lock.json")

    res = _evaluate_round_check(root, rdir, mode_sensitive, fail_fast, w_agent, "deterministic-fastpass")
    admit, seal, machine, ev = res["admit"], res["seal"], res["machine"], res["ev"]
    input_text = read_text(rdir / "input.md") if (rdir / "input.md").is_file() else ""
    active_reqs = [rid for rid, info in processed_requirements(input_text).items() if info["status"] == "ACTIVE"]
    m_reqs = (machine or {}).get("requirements") or {}
    all_reqs_passed = bool(active_reqs) and all(m_reqs.get(rid) == "PASS" for rid in active_reqs)

    changed_paths, ext_files, deleted_count = _changed_files_for_round(root, rdir)
    changed_count = len(changed_paths)
    inferred_tier, tier_reasons = suggest_risk_tier(
        input_text, changed_files=changed_paths, external_files=ext_files, deleted_files=deleted_count
    )

    eligible = (
        admit["ok"]
        and seal["sealed"]
        and machine is not None
        and machine.get("verdict") == "PASS"
        and ev["ok"]
        and all_reqs_passed
        and changed_count <= 3
        and deleted_count == 0
        and inferred_tier != "high"
    )
    if not eligible:
        reasons = []
        if not admit["ok"]:
            reasons.append("admit_failed")
        if not seal["sealed"]:
            reasons.append("seal_mismatch")
        if not machine or machine.get("verdict") != "PASS":
            reasons.append("machine_verify_not_pass")
        if not ev["ok"]:
            reasons.append("evidence_index_invalid")
        if not all_reqs_passed:
            reasons.append("active_requirements_uncovered")
        if changed_count > 3:
            reasons.append(f"changed_files={changed_count}>3")
        if deleted_count > 0:
            reasons.append(f"deleted_files={deleted_count}")
        if inferred_tier == "high":
            reasons.append(f"escalated_high:{','.join(tier_reasons)}")
        return {
            "ok": False,
            "mode": "auto_low",
            "fastpass": False,
            "needs_llm_check": True,
            "reasons": reasons,
            "changed_files_count": changed_count,
            "admit": admit,
            "seal": seal,
            "machine_verify": machine,
            "evidence": {"checked": ev["checked"], "ok": ev["ok"], "errors": ev["errors"], "index_sha": ev["index_sha"]},
        }

    record_agent(rdir, "work_agent.txt", w_agent)
    record_agent(rdir, "check_agent.txt", "deterministic-fastpass")
    write_atomic(rdir / "evidence" / "artifact.manifest", res["manifest"])
    check_lines = [
        "# Check",
        "",
        "结论：PASS",
        f"work_agent：{w_agent}",
        "check_agent：deterministic-fastpass",
        f"artifact_sha：{seal['artifact_sha']}",
        f"index_sha：{ev['index_sha']}",
        "risk_tier：low",
        f"changed_files_count：{changed_count}",
        "",
        "## 判定",
        "",
        f"- 低风险确定性直通：ACTIVE 需求（{', '.join(active_reqs)}）全部通过，改动文件数 {changed_count} <= 3。",
        "",
    ]
    write_atomic(rdir / "check.md", "\n".join(check_lines))
    return {
        "ok": True,
        "mode": "auto_low",
        "fastpass": True,
        "needs_llm_check": False,
        "changed_files_count": changed_count,
        "round": rdir.name,
        "admit": admit,
        "seal": seal,
        "machine_verify": machine,
        "evidence": {"checked": ev["checked"], "ok": ev["ok"], "errors": ev["errors"], "index_sha": ev["index_sha"]},
    }


def cmd_check(args) -> dict:
    root = Path(args.root).resolve()
    rdir = root / "3_runs" / args.round
    must(rdir.is_dir(), 40, "Round 不存在", {"round": args.round})

    if getattr(args, "freeze", False):
        res = run_verify_action(root, rdir, "freeze")
        res["ok"] = res.get("verdict") == "FROZEN"
        return res

    if getattr(args, "reuse_key", None):
        return lookup_ancestor_evidence(root, rdir, args.reuse_key)

    mode_sensitive = _mode_sensitive_flag(args, rdir)
    if getattr(args, "precheck", False):
        return _run_precheck(root, rdir, mode_sensitive)

    fail_fast = not getattr(args, "no_fail_fast", False)
    if getattr(args, "auto_low", False):
        return _run_auto_low(root, rdir, mode_sensitive, fail_fast)

    work_dispatch = read_dispatch(rdir, "work")
    check_dispatch = read_dispatch(rdir, "check")
    must(bool(work_dispatch), 93, "缺少 Work dispatch：先运行 dispatch --role work 并派发子代理")
    must(bool(check_dispatch), 93, "缺少 Check dispatch：先运行 dispatch --role check 并派发子代理")
    must(args.work_agent == work_dispatch.get("agent"), 93, "check 的 --work-agent 与 Work dispatch 不一致")
    must(args.check_agent == check_dispatch.get("agent"), 93, "check 的 --check-agent 与 Check dispatch 不一致")
    must(getattr(args, "work_dispatch", None) == work_dispatch.get("dispatch_id"), 93, "check 的 --work-dispatch 与 Work dispatch 不一致")
    must(getattr(args, "check_dispatch", None) == check_dispatch.get("dispatch_id"), 93, "check 的 --check-dispatch 与 Check dispatch 不一致")
    must(args.work_agent != args.check_agent, 92, "Work 与 Check 不能是同一身份")
    must((rdir / "work.md").is_file(), 93, "缺少 work.md：Work 子代理尚未提交")
    work_fields = parse_fields(read_text(rdir / "work.md"))
    must(work_fields.get("work_agent") == args.work_agent, 93, "work.md 的 work_agent 与 Work dispatch 不一致")

    record_agent(rdir, "work_agent.txt", args.work_agent)
    record_agent(rdir, "check_agent.txt", args.check_agent)
    res = _evaluate_round_check(
        root, rdir, mode_sensitive, fail_fast,
        read_agent(rdir, "work_agent.txt"),
        read_agent(rdir, "check_agent.txt"),
    )
    write_atomic(rdir / "evidence" / "artifact.manifest", res["manifest"])
    machine = res["machine"]
    ev = res["ev"]
    ok = res["admit"]["ok"] and res["seal"]["sealed"] and ev["ok"] and (machine is None or machine.get("verdict") == "PASS")
    return {
        "ok": ok,
        "round": args.round,
        "admit": res["admit"],
        "seal": res["seal"],
        "machine_verify": machine,
        "evidence": {"checked": ev["checked"], "ok": ev["ok"], "errors": ev["errors"], "index_sha": ev["index_sha"]},
    }
