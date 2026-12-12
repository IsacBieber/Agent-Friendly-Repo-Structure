"""Human-first exception review renderer, O(1) round lookup & two-phase atomic release."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import tempfile

from .core import (
    CHECK_FINAL_KINDS,
    CHECK_VERDICTS,
    PROTOCOL,
    REVIEW_KINDS,
    HarnessError,
    _committed_releases,
    _external_candidate_files,
    artifact_manifest,
    check_round_intent,
    clear_sha_cache,
    diff_round_line_stats,
    ensure_decision_free,
    extract_failure_keys,
    extract_reject_feedback,
    extract_unresolved_u,
    final_review_id,
    gate_block_review_id,
    is_intent_confirmed,
    locked,
    must,
    parse_evidence_index,
    parse_fields,
    pending_claim,
    processed_requirements,
    read_agent,
    read_dispatch,
    read_json,
    read_text,
    render_decision_md,
    round_dirs,
    sha_file,
    sha_text,
    utc_now,
    write_atomic,
    write_intent_ack,
    write_json_atomic,
    make_identity,
)
from .delivery import entry_files, file_links, release_message, review_message
from .probes import independent_coverage, probe_evidence, probe_issues
from .verify import latest_verify_summary
from .workflow import _risk_tier, ensure_current_round, pass_evidence


def _review_method(rdir: Path) -> str:
    if read_agent(rdir, "check_agent.txt") == "deterministic-fastpass":
        return "低风险机器验证"
    if read_dispatch(rdir, "check").get("session_sha"):
        return "独立复核（宿主报告了不同会话）"
    return "角色复核（仅核对派工记录）"


def review_body(kind: str, root: Path, rdir: Path, ident: dict, extra: dict) -> tuple[str, str]:
    meta = ident["meta"]
    risk_tier = _risk_tier(rdir)
    check_text = extra.get("check_text_override")
    if check_text is None:
        check_text = read_text(rdir / "check.md") if (rdir / "check.md").is_file() else ""
    check_fields = parse_fields(check_text) if check_text else {}
    check_verdict = check_fields.get("结论", "NONE")
    work_agent = read_agent(rdir, "work_agent.txt")
    check_agent = read_agent(rdir, "check_agent.txt")
    ev_entries = parse_evidence_index(rdir / "evidence" / "index.md")
    ev_by_req = {}
    for entry in ev_entries:
        rid = entry.get("requirement_id")
        if rid:
            ev_by_req.setdefault(rid, []).append(entry)

    machine = extra.get("machine_verify")
    input_text = read_text(rdir / "input.md") if (rdir / "input.md").is_file() else ""
    reqs = processed_requirements(input_text)
    unresolved_u = extract_unresolved_u(input_text)
    failure_keys = sorted(extract_failure_keys(check_text))
    parent_name = meta.get("parent_round", "NONE")
    parent_dir = (root / "3_runs" / parent_name) if parent_name not in ("NONE", "") else None
    line_stats = diff_round_line_stats(rdir, parent_dir if parent_dir and parent_dir.is_dir() else None)
    ext_files = _external_candidate_files(root, rdir)

    oracle_counts = {}
    for e in ev_entries:
        ot = e.get("oracle_tier", "O3_INDEPENDENT")
        oracle_counts[ot] = oracle_counts.get(ot, 0) + 1
    oracle_summary = ", ".join(f"{k}:{v}" for k, v in sorted(oracle_counts.items())) or "NONE"

    gaps = []
    probe_failures = {}
    probe_status = extra.get("probes")
    standalone = independent_coverage(probe_status) if machine is None else set()
    direct = (probe_status or {}).get("direct", {})
    if probe_status and not probe_status["ok"]:
        for name, reason in probe_issues(probe_status).items():
            rid = name.split("-", 1)[1]
            probe_failures[rid] = reason
            gaps.append(f"- {name} {reason}。")
        if not probe_failures:
            gaps.append("- " + probe_status.get("error", "核验证据缺失或与本轮不一致，无法复核。"))
    if kind == "BLOCKED_GATE":
        gaps.append("- Gate 未通过，本轮尚未进入 Work / Check。")
    else:
        for rid, rinfo in reqs.items():
            if rinfo["status"] != "ACTIVE":
                continue
            revs = ev_by_req.get(rid, [])
            m_st = (machine.get("requirements") or {}).get(rid) if machine else None
            if not revs and m_st != "PASS" and rid not in standalone:
                gaps.append(f"- `{rid}` 缺少有效证据（machine={m_st or 'N/A'}）。")
            elif any(e.get("outcome") != "passed" for e in revs):
                bad = [f"{e['id']}({e.get('outcome')})" for e in revs if e.get("outcome") != "passed"]
                gaps.append(f"- `{rid}` 存在非通过证据：{', '.join(bad)}。")
        if machine and machine.get("verdict") != "PASS":
            gaps.append(f"- 机器验证结论 `{machine.get('verdict')}`：{machine.get('error', '')}".rstrip("："))
        if failure_keys:
            gaps.append(f"- 失败 key：{', '.join(failure_keys)}")
        if check_fields.get("未通过项") not in (None, "", "无", "NONE"):
            gaps.append(f"- Check 未通过项：{check_fields['未通过项']}")

    tot = line_stats["totals"]
    risk_flags = []
    if tot["deleted_files"] > 0:
        risk_flags.append(f"删除了 {tot['deleted_files']} 个文件")
    if tot["files_changed"] > 3:
        risk_flags.append(f"改动 {tot['files_changed']} 个文件（>3）")
    if ext_files:
        risk_flags.append(f"涉及 {len(ext_files)} 个外部文件")
    if gaps:
        risk_flags.append(f"存在 {len(gaps)} 项验证缺口/阻塞")
    if unresolved_u:
        risk_flags.append(f"存在 {len(unresolved_u)} 项未决 U 事项")
    risk_line = "；".join(risk_flags) if risk_flags else "无明显风险信号。"
    lines = [f"检查 `{check_verdict}`｜风险分级 `{risk_tier}`｜累计 {extra.get('rounds', 1)} 轮", ""]
    active_count = sum(info["status"] == "ACTIVE" for info in reqs.values())
    if kind == "PASS":
        method = _review_method(rdir) + "通过"
        results = extra["probes"]["results"]
        checks = (machine or {}).get("checks", {})
        reused = sum(bool(item.get("reused_from")) for item in checks.values())
        basis = [label.format(n) for n, label in (
            (len(checks) - reused, "执行 {} 项检查"), (reused, "复用 {} 项结果"),
            (len(results), "核对 {} 组正反样本"), (len(direct), "全文比对 {} 项"),
        ) if n]
        extra["summary"] = f"已核验 {active_count} 项需求，全部通过。"
        controls = [k[8:] for k in results if k.startswith("control-")]
        challenges = [k[7:] for k in results if k.startswith("review-")]
        lines += ["", "## 核验依据", ""]
        lines.append(f"- {method}。{'、'.join(basis)}。")
        if direct:
            lines.append(f"- 已直接核对交付文件全文，覆盖 {', '.join(direct)}。")
        if results:
            lines.append("- 以下检查接受了当前候选，并拒绝了对应的错误样本。")
        if controls:
            lines.append(f"- 冻结计划中的原测试覆盖 {', '.join(controls)}。")
        if challenges:
            lines.append(f"- 复核者另设的判据覆盖 {', '.join(challenges)}。")
        lines.append(f"- 原始记录见 `3_runs/{rdir.name}/evidence/probe-receipt.json`。")
    elif kind == "BLOCKED_GATE":
        gate_text = read_text(rdir / "gate.md") if (rdir / "gate.md").is_file() else ""
        gate_missing = parse_fields(gate_text).get("未通过项", "见 gate.md 阻塞说明")
        extra["summary"] = "还没开始制作，请先确认报告中缺少的信息。"
        lines.append(f"- Gate 阻塞（`PROTOCOL_BLOCKED`）：{gate_missing}。请直接在聊天框补充说明。")
    elif kind == "BLOCKED_STALL":
        extra["summary"] = "同一问题反复出现，已暂停返工，请确认处理方向。"
        lines.append(f"- 触发停滞兜底：连续业务返工无收敛（failure_key: {', '.join(failure_keys) or '未标注'}），请直接给出人工方向。")
    else:
        failing = [rid for rid, state in (machine or {}).get("requirements", {}).items() if state != "PASS"]
        if probe_failures:
            rid = next(iter(probe_failures))
            extra["summary"] = f"{rid} {probe_failures[rid].split('（')[0]}"
        elif (probe_status or {}).get("manual") or "NEEDS_REVIEW" in (machine or {}).get("requirements", {}).values():
            pending = (probe_status or {}).get("manual") or [
                rid for rid in failing if machine["requirements"][rid] == "NEEDS_REVIEW"
            ]
            extra["summary"] = "、".join(pending) + " 需人工判断，请明确验收依据"
        elif failing:
            extra["summary"] = f"{'、'.join(failing[:4])} 未核验通过，请查看报告中的缺口"
        elif (probe_status or {}).get("input_issue"):
            extra["summary"] = probe_status["error"]
        else:
            extra["summary"] = "复核证据不足，请查看报告中的缺口"
        lines.append("- 检查被阻塞（存在未验证项或环境故障），请确认缺口并给出下一步指示。")

    lines += ["", "## 缺口与未决事项", ""]
    lines += gaps if gaps else ["- 无缺口。"]
    lines += [f"- {u}" for u in unresolved_u] if unresolved_u else []

    lines += [
        "",
        "## 需求验收",
        "",
        "| ID | 要求 | 结果 | 验证方式 |",
        "|---|---|---|---|",
    ]
    for rid, rinfo in reqs.items():
        status = rinfo["status"]
        req_text = rinfo["text"].replace("|", "\\|")
        if status != "ACTIVE":
            lines.append(f"| {rid} | {req_text} | SUPERSEDED | - |")
            continue
        if kind == "BLOCKED_GATE":
            lines.append(f"| {rid} | {req_text} | 未验收（Gate 阻塞） | - |")
            continue
        if rid in probe_failures or (probe_status and not probe_status["ok"] and not probe_failures):
            detail = probe_failures.get(rid, "反例证据不完整")
            lines.append(f"| {rid} | {req_text} | 未通过 | {detail} |")
            continue
        revs = ev_by_req.get(rid, [])
        m_st = (machine.get("requirements") or {}).get(rid) if machine else None
        if revs:
            oracles = sorted({e.get("oracle_tier", "O3_INDEPENDENT") for e in revs})
            ev_desc = ", ".join(f"{e['id']}({e.get('origin_round', rdir.name)})" for e in revs)
            r_res = "PASS" if all(e.get("outcome") == "passed" for e in revs) else "未通过"
            lines.append(f"| {rid} | {req_text} | {r_res} | {'/'.join(oracles)}: {ev_desc} |")
        elif m_st:
            lines.append(f"| {rid} | {req_text} | {m_st} | 机器验证 ({m_st}) |")
        elif rid in standalone:
            method = "独立全文核对" if rid in direct else "独立正反样本核验"
            lines.append(f"| {rid} | {req_text} | PASS | {method} |")
        else:
            lines.append(f"| {rid} | {req_text} | UNVERIFIED | 人工/未登记 |")

    lines += [
        "",
        f"## 改动明细（相对 `{parent_name}`：共 {tot['files_changed']} 文件，+{tot['added_lines']}/-{tot['deleted_lines']} 行）",
        "",
    ]
    if line_stats["files"]:
        for f in line_stats["files"][:30]:
            delta = "(binary)" if f["binary"] else f"+{f['added_lines']}/-{f['deleted_lines']}"
            lines.append(f"- `{f['path']}` [{f['status']}] {delta}")
    else:
        lines.append("- 无文件变动。")
    if ext_files:
        lines.append(f"- 外部修改文件：{', '.join(ext_files)}")

    lines += [
        "",
        "<details>",
        "<summary>底层校验元数据（机器审计用，人可忽略）</summary>",
        "",
        f"项目：{extra.get('project', '<待命名>')}",
        f"review_kind：{kind}",
        f"review_id：{extra['review_id']}",
    ]
    if kind in CHECK_FINAL_KINDS:
        lines += [
            f"candidate_id：{ident['candidate_id']}",
            f"candidate_round：{rdir.name}",
            f"input_sha：{ident['input_sha']}",
            f"artifact_sha：{ident['artifact_sha']}",
            f"check_sha：{ident['check_sha']}",
            f"index_sha：{ident['index_sha']}",
            f"gate_sha：{ident['gate_sha']}",
        ]
    elif kind == "BLOCKED_GATE":
        lines += [
            f"candidate_round：{rdir.name}",
            f"input_sha：{ident['input_sha']}",
            f"gate_sha：{ident['gate_sha']}",
        ]
    lines += [
        f"work_agent：{work_agent}",
        f"check_agent：{check_agent}",
        f"Oracle 分布：{oracle_summary}",
        f"最终检查：3_runs/{rdir.name}/check.md",
        f"证据索引：3_runs/{rdir.name}/evidence/index.md" if ev_entries else
        f"核验回执：3_runs/{rdir.name}/evidence/probe-receipt.json" if standalone else "证据索引：无",
        "</details>",
        "",
    ]
    # The report travels with the project. Only the response needs machine-specific absolute links.
    files = [] if kind == "BLOCKED_GATE" else entry_files(rdir, input_text, ext_files)
    links = file_links(root, rdir, files, preview=True)
    summary = []
    if kind == "PASS":
        summary.append("请查看 " + (links or f"[交付目录](../3_runs/{rdir.name}/artifact/)"))
        summary.append(f"{extra['summary']} [核验详情](REVIEW.md)")
        if risk_flags:
            summary.append("请留意" + "，".join(risk_flags) + "。")
        summary.append("满意请回复 **通过** 发布，或回复 **打回** 并说明要改的地方。")
    else:
        if links:
            summary.append(f"未通过核验，草稿仅供查看 {links}")
        summary.append(f"{extra['summary']} [查看原因](REVIEW.md)")
    paragraph = "\n".join(summary)
    extra.update(review_message(root, paragraph))
    body = "\n".join([f"# 验收：{extra.get('project', '<待命名>')}", "", paragraph, "",
                       f"风险提示：{risk_line}", "", *lines])
    return body, sha_text(body)


def cmd_review(args) -> dict:
    root = Path(args.root).resolve()
    with locked(root / "2_tools" / ".harness.lock"):
        return _create_review(root, args)


def _create_review(root: Path, args) -> dict:
    ensure_decision_free(root)
    rdir = root / "3_runs" / args.round
    must(rdir.is_dir(), 71, "Round 不存在")
    ensure_current_round(root, rdir)
    ident = make_identity(root, rdir)
    kind = args.kind
    must(kind in REVIEW_KINDS, 72, "非法 review_kind", {"kind": kind})

    proc_path = root / "1_input" / "processed.md"
    project = "project"
    if proc_path.is_file():
        m = re.search(r"(?m)^#\s*项目\s*[:：]\s*(.+?)\s*$", read_text(proc_path))
        if m:
            project = m.group(1)
    extra = {"project": project, "rounds": len(round_dirs(root)), "machine_verify": None}

    if kind == "BLOCKED_GATE":
        must((rdir / "gate.md").is_file(), 75, "Gate 阻塞 Review 需要 gate.md")
        must(parse_fields(read_text(rdir / "gate.md")).get("结论") == "PROTOCOL_BLOCKED", 76, "Gate 不是 PROTOCOL_BLOCKED")
        rid = gate_block_review_id(rdir.name, ident["input_sha"], ident["gate_sha"])
        extra["review_id"] = rid
    else:
        check_agent = read_agent(rdir, "check_agent.txt")
        work_agent = read_agent(rdir, "work_agent.txt")
        if work_agent != "NONE" and check_agent != "NONE":
            must(check_agent != work_agent, 78, f"Work 与 Check 必须是不同身份（当前都是 {check_agent}）")

        check_md_path = rdir / "check.md"
        if kind == "BLOCKED_STALL" and not check_md_path.is_file():
            parent_name = ident["meta"].get("parent_round", "NONE")
            parent_chk = root / "3_runs" / parent_name / "check.md" if parent_name not in ("NONE", "") else None
            must(parent_chk is not None and parent_chk.is_file(), 73, "终结型 Review 需要合法 check.md")
            check_text = read_text(parent_chk)
            extra["check_text_override"] = check_text
        else:
            must(check_md_path.is_file(), 73, "终结型 Review 需要合法 check.md")
            check_text = read_text(check_md_path)
        check_fields = parse_fields(check_text)
        verdict = check_fields.get("结论")
        must(verdict in CHECK_VERDICTS, 74, "check 结论非法，不构成正式 CHECK")
        if kind == "PASS":
            _, extra["machine_verify"], extra["probes"] = pass_evidence(root, rdir, ident)
        else:
            extra["machine_verify"] = latest_verify_summary(root, rdir)
            if kind == "BLOCKED_CHECK" and (extra["machine_verify"] or {}).get("verdict", "PASS") in ("PASS", "UNVERIFIED"):
                try:
                    extra["probes"] = probe_evidence(root, rdir, check_agent, ident["artifact_sha"], ident["index_sha"])
                except HarnessError as exc:
                    extra["probes"] = {"ok": False, "error": exc.message, "manual": exc.details.get("manual", []),
                                       "input_issue": bool(exc.details.get("source_mismatch") or exc.details.get("missing"))}
                except (OSError, ValueError, AttributeError, KeyError, TypeError):
                    extra["probes"] = {"ok": False}
        rid = final_review_id(kind, ident["candidate_id"], ident["check_sha"], ident["index_sha"])
        extra["review_id"] = rid

    history = root / "4_review" / "history" / rid
    must(not (history / "decision.claimed.md").exists(), 88, "该验收单已进入决定流程，请先查看 status")
    body, review_sha = review_body(kind, root, rdir, ident, extra)
    write_atomic(root / "4_review" / "REVIEW.md", body)
    write_atomic(root / "4_review" / "decision.md", render_decision_md(kind, rid, review_sha))

    return {
        "review_id": rid,
        "review_sha": review_sha,
        "review_kind": kind,
        "review_path": "4_review/REVIEW.md",
        "artifact_path": f"3_runs/{rdir.name}/artifact/",
        "deliverables": extra["deliverables"],
        "chat_summary": extra["chat_summary"],
    }


def claim_review(root: Path, rid: str) -> tuple[Path, str]:
    hist = root / "4_review" / "history" / rid
    hist.mkdir(parents=True, exist_ok=True)
    review_path = root / "4_review" / "REVIEW.md"
    if review_path.is_file() and not (hist / "REVIEW.md").exists():
        shutil.copy2(review_path, hist / "REVIEW.md")
    decision_path = root / "4_review" / "decision.md"
    claimed_path = hist / "decision.claimed.md"
    if decision_path.is_file() and not claimed_path.exists():
        shutil.move(str(decision_path), claimed_path)
    must(claimed_path.is_file(), 80, "缺少 decision.claimed.md")
    return hist, sha_file(claimed_path)


def finalize_outcome(hist: Path, outcome: str, extra_lines=None) -> None:
    lines = [f"outcome：{outcome}", f"archived_at：{utc_now()}"]
    if extra_lines:
        lines += extra_lines
    write_atomic(hist / "outcome.md", "\n".join(lines) + "\n")


def reset_review_entry(root: Path) -> None:
    write_atomic(root / "4_review" / "decision.md", render_decision_md("NONE", "NONE", "NONE"))
    write_atomic(root / "4_review" / "REVIEW.md", "# 验收\n\n（当前无候选）\n")


def _matches_review_round(cand: Path, kind: str, rid: str) -> bool:
    ident = make_identity(cand.parent.parent, cand)
    if kind == "BLOCKED_GATE":
        return gate_block_review_id(cand.name, ident["input_sha"], ident["gate_sha"]) == rid
    if kind in CHECK_FINAL_KINDS:
        return final_review_id(kind, ident["candidate_id"], ident["check_sha"], ident["index_sha"]) == rid
    return False


def _find_round_for_review(root: Path, kind: str, rid: str, hint_round: str | None = None) -> Path:
    if not hint_round:
        for rev_p in (root / "4_review" / "history" / rid / "REVIEW.md", root / "4_review" / "REVIEW.md"):
            if rev_p.is_file():
                hint_round = parse_fields(read_text(rev_p)).get("candidate_round")
                if hint_round:
                    break
    if hint_round:
        must(re.fullmatch(r"round_\d{3,}", hint_round), 84, "验收单轮次名称无效")
        rdir = root / "3_runs" / hint_round
        must((rdir / "meta.md").is_file() and _matches_review_round(rdir, kind, rid),
             84, "验收单对应的轮次或候选已变更")
        return rdir
    for c in reversed(round_dirs(root)):
        if _matches_review_round(c, kind, rid):
            return c
    raise HarnessError(84, "无法从当前 Round 重算 review_id", {"review_id": rid})


def _check_input_freshness(root: Path) -> None:
    confirmed, info = is_intent_confirmed(root)
    must(confirmed, 88, "输入已变更或未确认，拒绝发布", info)


def _finish_release(root: Path, hist: Path, release: Path, review_sha: str, decision_sha: str) -> dict:
    rel = release.relative_to(root).as_posix()
    finalize_outcome(hist, "APPROVED", [
        f"release：{rel}", f"decision_sha：{decision_sha}", f"review_sha：{review_sha}",
    ])
    reset_review_entry(root)
    return {"consumed": True, "outcome": "APPROVED", "release": rel, "vsa": f"{rel}/vsa.json",
            **release_message(root, rel)}


def _execute_release_from_claim(root: Path, hist: Path, rid: str, review_sha: str, decision_sha: str, rdir: Path) -> dict:
    rel_dir = root / "5_release"
    rel_dir.mkdir(exist_ok=True)
    existing = _committed_releases(root)
    previous = existing[-1].name if existing else "NONE"
    number = int(previous.split("_")[1]) + 1 if existing else 1
    target = rel_dir / f"release_{number:03d}"
    with tempfile.TemporaryDirectory(dir=rel_dir, prefix=".staging-") as staging:
        tmp = Path(staging) / target.name
        _stage_release(root, rdir, tmp, previous, rid, review_sha, decision_sha)
        os.replace(tmp, target)
    return _finish_release(root, hist, target, review_sha, decision_sha)


def _stage_release(root: Path, rdir: Path, tmp: Path, prev_release: str,
                   rid: str, review_sha: str, decision_sha: str) -> None:
    rel_name = tmp.name
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".pytest_cache", ".ruff_cache")
    shutil.copytree(rdir / "artifact", tmp / "artifact", ignore=ignore, symlinks=True)

    ext_files = _external_candidate_files(root, rdir)
    if ext_files:
        ext_manifest = {}
        for rel in ext_files:
            src = (root / rel).resolve()
            if src.is_file():
                dst = tmp / "external" / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                ext_manifest[rel] = {"sha256": sha_file(dst), "size": dst.stat().st_size}
        write_json_atomic(tmp / "external_manifest.json", ext_manifest)

    # Recompute after copying, including external files. No check commands run here.
    clear_sha_cache()
    ident = make_identity(root, rdir)
    must(final_review_id("PASS", ident["candidate_id"], ident["check_sha"], ident["index_sha"]) == rid,
         84, "发布过程中候选或证据发生变化")
    snapshot_sha, _ = artifact_manifest(tmp / "artifact", ident["mode_sensitive"], tmp / "external", ext_files)
    must(snapshot_sha == ident["artifact_sha"], 87, "发布副本与验收候选不一致")
    ev_entries, machine, probes = pass_evidence(root, rdir, ident)
    released_at = utc_now()
    input_revision = ident["meta"].get("input_revision", "NONE")
    meta_lines = [
        f"release_id：{rel_name}",
        f"supersedes：{prev_release}",
        f"input_revision：{input_revision}",
        f"review_id：{rid}",
        f"candidate_id：{ident['candidate_id']}",
        f"candidate_round：{rdir.name}",
        f"input_sha：{ident['input_sha']}",
        f"artifact_sha：{ident['artifact_sha']}",
        f"check_sha：{ident['check_sha']}",
        f"gate_sha：{ident['gate_sha']}",
        f"decision_sha：{decision_sha}",
        f"review_sha：{review_sha}",
        f"released_at：{released_at}",
    ]
    write_atomic(tmp / "meta.md", "# Release\n\n" + "\n".join(meta_lines) + "\n")

    tier_set = {e.get("oracle_tier", "O3_INDEPENDENT") for e in ev_entries if e.get("oracle_tier")}
    req_set = {e["requirement_id"] for e in ev_entries if e.get("requirement_id") and e.get("outcome") == "passed"}
    if machine:
        for cinfo in (machine.get("checks") or {}).values():
            if cinfo.get("oracle_tier"):
                tier_set.add(cinfo["oracle_tier"])
        for req_id, req_st in (machine.get("requirements") or {}).items():
            if req_st == "PASS":
                req_set.add(req_id)
    else:
        req_set.update(independent_coverage(probes))

    vsa = {
        "vsa_version": "1.0",
        "protocol_version": PROTOCOL,
        "release_id": rel_name,
        "supersedes": prev_release,
        "input_revision": input_revision,
        "review_id": rid,
        "candidate_id": ident["candidate_id"],
        "candidate_round": rdir.name,
        "input_sha": ident["input_sha"],
        "artifact_sha": ident["artifact_sha"],
        "external_files": ext_files,
        "entry_files": entry_files(tmp, read_text(rdir / "input.md"), ext_files),
        "check_sha": ident["check_sha"],
        "index_sha": ident["index_sha"],
        "gate_sha": ident["gate_sha"],
        "decision_sha": decision_sha,
        "review_sha": review_sha,
        "work_agent": read_agent(rdir, "work_agent.txt"),
        "check_agent": read_agent(rdir, "check_agent.txt"),
        "review_method": _review_method(rdir),
        "counterexamples": probes["results"],
        "direct_text": probes["direct"],
        "probe_receipt_sha": sha_file(rdir / "evidence/probe-receipt.json"),
        "oracle_tiers": sorted(tier_set),
        "requirements_covered": sorted(req_set),
        "released_at": released_at,
    }
    write_json_atomic(tmp / "vsa.json", vsa)

    confirmed, info = check_round_intent(root, ident["meta"], ident["input_sha"])
    must(confirmed, 88, "发布过程中原始输入或需求发生变化", info)


def _finish_reject(root: Path, hist: Path, rid: str, review_sha: str, decision_sha: str) -> dict:
    raw_path = root / "1_input" / "raw.md"
    data = read_text(raw_path)
    marker = f"来源：decision:{rid}"
    prior = re.search(rf"^## Input (\d{{3,}})\n\n{re.escape(marker)}$", data, re.M)
    if prior:
        input_id = prior.group(1)
    else:
        nums = [int(n) for n in re.findall(r"^## Input (\d{3,})$", data, re.M)]
        input_id = f"{max(nums, default=0) + 1:03d}"
        feedback = extract_reject_feedback(read_text(hist / "decision.claimed.md")) or "（无补充说明）"
        quoted = "\n".join(f"> {line}" if line else ">" for line in feedback.splitlines())
        write_atomic(raw_path, data + f"\n\n## Input {input_id}\n\n{marker}\n\n{quoted}\n")
    finalize_outcome(hist, "REJECTED", [
        f"feedback_input：Input {input_id}", f"decision_sha：{decision_sha}", f"review_sha：{review_sha}",
    ])
    reset_review_entry(root)
    return {"consumed": True, "outcome": "REJECTED", "new_input": f"Input {input_id}"}


def _require_review_id(expected: str | None, current: str) -> None:
    if expected is not None:
        must(re.fullmatch(r"[0-9a-f]{64}", expected) and expected == current,
             82, "当前验收单与本次回复对应的验收单不一致，请重新查看 status")


def _resume_claim(root: Path, action: str | None, expected: str | None = None) -> dict:
    hist = pending_claim(root)
    must(hist is not None, 80, "缺少待处理的决定")
    rid = hist.name
    _require_review_id(expected, rid)
    claimed, rev_copy = hist / "decision.claimed.md", hist / "REVIEW.md"
    must(claimed.is_file() and rev_copy.is_file(), 80, "决定归档尚不完整")
    dec = parse_fields(read_text(claimed))
    review_sha, dec_sha = sha_file(rev_copy), sha_file(claimed)
    must(dec.get("review_sha") == review_sha and dec.get("review_id") == rid, 82, "归档决定与验收单不一致")
    if (hist / "outcome.md").is_file():
        outcome = parse_fields(read_text(hist / "outcome.md"))
        reset_review_entry(root)
        if outcome.get("outcome") == "APPROVED":
            outcome.update(release_message(root, outcome["release"]))
        return {"consumed": True, **outcome}
    decision = dec.get("决策", dec.get("decision"))
    if decision == "REJECT":
        must(action in (None, "reject"), 85, "打回流程尚未收尾，请运行 decide 恢复")
        return _finish_reject(root, hist, rid, review_sha, dec_sha)
    must(decision == "APPROVE" and dec.get("review_kind") == "PASS", 86, "归档决定不允许发布")
    # A crash after the atomic rename needs only bookkeeping, even if new input has arrived.
    for release in reversed(_committed_releases(root)):
        if not (release / "meta.md").is_file():
            continue
        meta = parse_fields(read_text(release / "meta.md"))
        if meta.get("review_id") == rid:
            must(meta.get("decision_sha") == dec_sha and meta.get("review_sha") == review_sha
                 and (release / "artifact").is_dir() and (release / "vsa.json").is_file()
                 and read_json(release / "vsa.json").get("review_id") == rid, 88, "已发布的版本凭证不完整")
            return _finish_release(root, hist, release, review_sha, dec_sha)
    if action == "stale":
        finalize_outcome(hist, "STALE", [f"decision_sha：{dec_sha}"])
        reset_review_entry(root)
        return {"consumed": True, "outcome": "STALE"}
    must(action in (None, "approve"), 85, "存在中断的审批，请先运行 decide 或显式作废")
    hint = parse_fields(read_text(rev_copy)).get("candidate_round")
    rdir = _find_round_for_review(root, "PASS", rid, hint)
    return _execute_release_from_claim(root, hist, rid, review_sha, dec_sha, rdir)


def cmd_decide(args) -> dict:
    root = Path(args.root).resolve()
    action = getattr(args, "action", None)
    expected = getattr(args, "review_id", None)
    if action == "confirm":
        must(expected is None, 80, "意图确认不接受 review_id")
        with locked(root / "2_tools" / ".harness.lock"):
            rec = write_intent_ack(root, note=getattr(args, "feedback", ""),
                                   expected=getattr(args, "intent_id", None))
            return {"ok": True, "confirmed": True, "intent_ack": rec}

    must(getattr(args, "intent_id", None) is None, 80, "意图 ID 仅用于开工确认")
    with locked(root / "2_tools" / ".harness.lock"):
        decision_path = root / "4_review" / "decision.md"
        if not decision_path.is_file():
            return _resume_claim(root, action, expected)
        dec_text = read_text(decision_path)
        dec = parse_fields(dec_text)
        rid = dec.get("review_id", "NONE")
        _require_review_id(expected, rid)
        must(rid in ("NONE", "") or re.fullmatch(r"[0-9a-f]{64}", rid), 80, "review_id 格式错误")

        if action == "stale":
            target_rid = rid if rid not in ("NONE", "") else "stale_" + utc_now().replace(":", "-")
            hist, dec_sha = claim_review(root, target_rid)
            finalize_outcome(hist, "STALE", ["reason：stale", f"decision_sha：{dec_sha}"])
            reset_review_entry(root)
            return {"consumed": True, "outcome": "STALE"}

        if action in ("approve", "reject"):
            must(rid not in ("NONE", ""), 80, "当前没有待决定的 Review")
            fb = (getattr(args, "feedback", None) or "").strip() or "无。"
            dec_text = render_decision_md(dec.get("review_kind", "NONE"), rid, dec.get("review_sha", "NONE"), action.upper(), fb)
            dec = parse_fields(dec_text)

        dv = dec.get("决策", dec.get("decision", "PENDING"))
        if rid in ("NONE", "") or dv == "PENDING":
            return {"consumed": False, "reason": "PENDING"}

        must(not (root / "4_review" / "history" / rid / "outcome.md").is_file(), 88, "该 review_id 已被消费", {"review_id": rid})
        review_path = root / "4_review" / "REVIEW.md"
        must(review_path.is_file(), 81, "REVIEW.md 不存在")
        rev_body = read_text(review_path)
        review_sha = sha_file(review_path)
        must(dec.get("review_sha") == review_sha, 82, "review_sha 与正文不一致")
        kind = dec.get("review_kind")
        must(kind in REVIEW_KINDS, 83, "非法 review_kind")
        fields = parse_fields(rev_body)
        must(fields.get("review_id") == rid and fields.get("review_kind") == kind, 82, "验收单与决定不一致")

        if dv == "REJECT":
            write_atomic(decision_path, dec_text)
            hist, dec_sha = claim_review(root, rid)
            return _finish_reject(root, hist, rid, review_sha, dec_sha)

        must(dv == "APPROVE", 85, "未知 decision", {"decision": dv})
        must(kind == "PASS", 86, "只有 PASS Review 可以 APPROVE")
        rdir = _find_round_for_review(root, kind, rid, hint_round=fields.get("candidate_round"))
        pass_evidence(root, rdir, make_identity(root, rdir))
        write_atomic(decision_path, dec_text)
        hist, dec_sha = claim_review(root, rid)
        return _execute_release_from_claim(root, hist, rid, review_sha, dec_sha, rdir)
