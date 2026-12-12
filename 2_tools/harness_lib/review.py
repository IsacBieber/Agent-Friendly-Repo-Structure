"""Human-first exception review renderer, O(1) round lookup & two-phase atomic release."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil

from .core import (
    CHECK_FINAL_KINDS,
    CHECK_VERDICTS,
    FINAL_KINDS,
    PROTOCOL,
    REVIEW_KINDS,
    HarnessError,
    _external_candidate_files,
    diff_round_line_stats,
    extract_failure_keys,
    extract_reject_feedback,
    extract_unresolved_u,
    final_review_id,
    gate_block_review_id,
    locked,
    must,
    parse_evidence_index,
    parse_fields,
    processed_requirements,
    read_agent,
    read_dispatch,
    read_text,
    render_decision_md,
    round_dirs,
    sha_file,
    sha_text,
    utc_now,
    verify_evidence_index,
    write_atomic,
    write_intent_ack,
    write_json_atomic,
    make_identity,
)
from .verify import latest_verify_summary
from .workflow import _risk_tier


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
    if machine and isinstance(machine.get("checks"), dict):
        for cinfo in machine["checks"].values():
            ot = cinfo.get("oracle_tier")
            if ot:
                oracle_counts[ot] = oracle_counts.get(ot, 0) + 1
    oracle_summary = ", ".join(f"{k}:{v}" for k, v in sorted(oracle_counts.items())) or "NONE"

    gaps = []
    if kind == "BLOCKED_GATE":
        gaps.append("- Gate 未通过，本轮尚未进入 Work / Check。")
    else:
        for rid, rinfo in reqs.items():
            if rinfo["status"] != "ACTIVE":
                continue
            revs = ev_by_req.get(rid, [])
            m_st = (machine.get("requirements") or {}).get(rid) if machine else None
            if not revs and m_st != "PASS":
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
    extra["risk_line"] = risk_line
    extra["totals"] = tot

    lines = [
        f"# 验收：{extra.get('project', '<待命名>')}",
        "",
        f"结论：**{kind}**（实测检查 `{check_verdict}`）｜轮次：`{rdir.name}`｜风险分级：`{risk_tier}`｜自治轮数：{extra.get('rounds', 1)}",
        "",
        "## 产物与报告",
        "",
        f"- 产物目录：`3_runs/{rdir.name}/artifact/`"
        + (f"（外部文件：{', '.join(ext_files)}）" if ext_files else ""),
        "- 完整报告：`4_review/REVIEW.md`",
        f"- 风险提示：{risk_line}",
        "",
        "## 需要你拍板",
        "",
    ]
    if kind == "PASS":
        lines.append("- 已通过自动与独立检查：回复 **通过**（自动发布到 `5_release/`）或 **打回：具体修改意见**。")
    elif kind == "BLOCKED_GATE":
        gate_text = read_text(rdir / "gate.md") if (rdir / "gate.md").is_file() else ""
        gate_missing = parse_fields(gate_text).get("未通过项", "见 gate.md 阻塞说明")
        lines.append(f"- Gate 阻塞（`PROTOCOL_BLOCKED`）：{gate_missing}。请直接在聊天框补充说明。")
    elif kind == "BLOCKED_STALL":
        lines.append(f"- 触发停滞兜底：连续业务返工无收敛（failure_key: {', '.join(failure_keys) or '未标注'}），请直接给出人工方向。")
    else:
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
        revs = ev_by_req.get(rid, [])
        m_st = (machine.get("requirements") or {}).get(rid) if machine else None
        if revs:
            oracles = sorted({e.get("oracle_tier", "O3_INDEPENDENT") for e in revs})
            ev_desc = ", ".join(f"{e['id']}({e.get('origin_round', rdir.name)})" for e in revs)
            r_res = "PASS" if all(e.get("outcome") == "passed" for e in revs) else check_verdict
            lines.append(f"| {rid} | {req_text} | {r_res} | {'/'.join(oracles)}: {ev_desc} |")
        elif m_st:
            lines.append(f"| {rid} | {req_text} | {m_st} | 机器验证 ({m_st}) |")
        else:
            r_res = check_verdict if check_verdict != "NONE" else "UNVERIFIED"
            lines.append(f"| {rid} | {req_text} | {r_res} | 人工/未登记 |")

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
        f"证据索引：3_runs/{rdir.name}/evidence/index.md",
        "</details>",
        "",
    ]
    body = "\n".join(lines)
    return body, sha_text(body)


def ensure_decision_free(root: Path) -> None:
    decision_path = root / "4_review" / "decision.md"
    if not decision_path.is_file():
        return
    dec = parse_fields(read_text(decision_path))
    rid = dec.get("review_id", "NONE")
    dv = dec.get("决策", dec.get("decision", "PENDING"))
    if rid not in ("NONE", "") or dv != "PENDING":
        raise HarnessError(70, "已有未归档的人工决定，禁止静默覆盖", {"review_id": rid, "decision": dv})


def cmd_review(args) -> dict:
    root = Path(args.root).resolve()
    ensure_decision_free(root)
    rdir = root / "3_runs" / args.round
    must(rdir.is_dir(), 71, "Round 不存在")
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
            must(verdict == "PASS", 74, "生成 PASS Review 要求 check.md 结论为 PASS", {"check_verdict": verdict})
            work_dispatch = read_dispatch(rdir, "work")
            must(bool(work_dispatch), 93, "PASS Review 需要合法的 dispatch_work.json")
            must(work_agent != "NONE" and work_agent == work_dispatch.get("agent"), 93, "work_agent.txt 与 Work dispatch 不一致")
            must((rdir / "work.md").is_file(), 93, "缺少 work.md")
            work_fields = parse_fields(read_text(rdir / "work.md"))
            must(work_fields.get("work_agent") == work_agent, 93, "work.md 的 work_agent 与 Work dispatch 不一致")
            must(work_fields.get("artifact_sha") == ident["artifact_sha"], 74, "work.artifact_sha 与当前 artifact 不一致")

            if _risk_tier(rdir) == "low" and check_agent == "deterministic-fastpass":
                must((rdir / "verification.lock.json").is_file(), 74, "低风险确定性直通需要 verification.lock.json")
                must(check_agent != work_agent, 78, "Work 与 Check 不能是同一身份")
            else:
                check_dispatch = read_dispatch(rdir, "check")
                must(bool(check_dispatch), 93, "PASS Review 需要合法的 dispatch_check.json")
                must(check_agent != "NONE" and check_agent == check_dispatch.get("agent"), 93, "check_agent.txt 与 Check dispatch 不一致")
                must(check_agent != work_agent, 78, "Work 与 Check 必须是不同身份")

            meta = ident["meta"]
            if meta.get("assignment_sha") not in (None, "NONE"):
                must(meta["assignment_sha"] == ident["assignment_sha"], 74, "assignment_sha 与 meta 冻结锚点不一致")
            must(check_fields.get("artifact_sha") == ident["artifact_sha"], 74, "check.artifact_sha 缺失或与当前 artifact 不一致")
            ev_check = verify_evidence_index(root, rdir)
            must(ev_check["ok"], 74, "evidence/index.md 校验失败，拒绝生成 PASS Review", {"errors": ev_check["errors"]})
            if (rdir / "verification.json").is_file():
                must((rdir / "verification.lock.json").is_file(), 74, "存在 verification.json 但未冻结 verification.lock.json")
            machine = latest_verify_summary(root, rdir)
            extra["machine_verify"] = machine
            if machine is not None:
                must(machine.get("verdict") == "PASS", 74,
                     "机器验证未通过，拒绝生成 PASS Review", {"machine_verdict": machine.get("verdict"), "error": machine.get("error")})

            input_reqs = processed_requirements(read_text(rdir / "input.md")) if (rdir / "input.md").is_file() else {}
            passed_ev_reqs = {
                e.get("requirement_id")
                for e in ev_check["entries"]
                if e.get("requirement_id") and e.get("outcome") == "passed"
            }
            passed_machine_reqs = {
                rid for rid, st in ((machine or {}).get("requirements") or {}).items() if st == "PASS"
            }
            uncovered = sorted(
                rid for rid, rinfo in input_reqs.items()
                if rinfo["status"] == "ACTIVE" and rid not in (passed_ev_reqs | passed_machine_reqs)
            )
            must(not uncovered, 74, "存在未获有效证据覆盖的 ACTIVE 需求，拒绝生成 PASS Review", {"uncovered": uncovered})
        else:
            extra["machine_verify"] = latest_verify_summary(root, rdir)
        rid = final_review_id(kind, ident["candidate_id"], ident["check_sha"], ident["index_sha"])
        extra["review_id"] = rid

    body, review_sha = review_body(kind, root, rdir, ident, extra)
    write_atomic(root / "4_review" / "REVIEW.md", body)
    write_atomic(root / "4_review" / "decision.md", render_decision_md(kind, rid, review_sha))

    tot = extra.get("totals") or {"files_changed": 0, "added_lines": 0, "deleted_lines": 0}
    risk_line = extra.get("risk_line", "无明显风险信号。")
    chat_summary = "\n".join([
        f"结论：{kind}（{rdir.name}｜{_risk_tier(rdir)} 风险）",
        f"产物目录：3_runs/{rdir.name}/artifact/",
        f"验收报告：4_review/REVIEW.md（改动 {tot['files_changed']} 文件 +{tot['added_lines']}/-{tot['deleted_lines']} 行｜风险：{risk_line}）",
        "请确认：回复 **通过**（自动发布）或 **打回：具体修改意见**。",
    ])
    return {
        "review_id": rid,
        "review_sha": review_sha,
        "review_kind": kind,
        "review_path": "4_review/REVIEW.md",
        "artifact_path": f"3_runs/{rdir.name}/artifact/",
        "chat_summary": chat_summary,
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
    write_atomic(root / "4_review" / "REVIEW.md", "# 验收\n\n（当前无候选）\n")
    write_atomic(root / "4_review" / "decision.md", render_decision_md("NONE", "NONE", "NONE"))


def _matches_review_round(cand: Path, kind: str, rid: str) -> bool:
    ident = make_identity(cand.parent.parent, cand)
    if kind == "BLOCKED_GATE":
        return gate_block_review_id(cand.name, ident["input_sha"], ident["gate_sha"]) == rid
    if kind in CHECK_FINAL_KINDS:
        return final_review_id(kind, ident["candidate_id"], ident["check_sha"], ident["index_sha"]) == rid
    return False


def _find_round_for_review(root: Path, kind: str, rid: str, hint_round: str | None = None) -> Path:
    rounds = round_dirs(root)
    by_name = {r.name: r for r in rounds}
    if not hint_round:
        for rev_p in (root / "4_review" / "history" / rid / "REVIEW.md", root / "4_review" / "REVIEW.md"):
            if rev_p.is_file():
                hint_round = parse_fields(read_text(rev_p)).get("candidate_round")
                if hint_round:
                    break
    if hint_round and hint_round in by_name:
        if _matches_review_round(by_name[hint_round], kind, rid):
            return by_name[hint_round]
    for c in reversed(rounds):
        if c.name == hint_round:
            continue
        if _matches_review_round(c, kind, rid):
            return c
    raise HarnessError(84, "无法从当前 Round 重算 review_id", {"review_id": rid})


def _check_input_freshness(root: Path) -> None:
    cursor = "000"
    proc = parse_fields(read_text(root / "1_input" / "processed.md"))
    m = re.search(r"(\d{3,})", proc.get("已处理至", "Input 000"))
    if m:
        cursor = m.group(1)
    raw_max = max([int(n) for n in re.findall(r"^## Input (\d{3,})$", read_text(root / "1_input" / "raw.md"), re.M)] or [0])
    must(int(cursor) == raw_max, 88, "存在未处理新输入，拒绝发布", {"cursor": cursor, "raw_max": raw_max})


def _execute_release_from_claim(root: Path, hist: Path, rid: str, review_sha: str, decision_sha: str, rdir: Path) -> dict:
    _check_input_freshness(root)
    ident = make_identity(root, rdir)
    check = parse_fields(read_text(rdir / "check.md"))
    must(check.get("结论") == "PASS", 87, "check 不是 PASS")

    rel_dir = root / "5_release"
    rel_dir.mkdir(exist_ok=True)
    for existing in sorted(rel_dir.glob("release_*")):
        if existing.is_dir() and (existing / "meta.md").is_file():
            if parse_fields(read_text(existing / "meta.md")).get("review_id") == rid:
                rel_name = existing.name
                finalize_outcome(hist, "APPROVED", [f"release：5_release/{rel_name}", f"decision_sha：{decision_sha}", f"review_sha：{review_sha}"])
                reset_review_entry(root)
                return {"consumed": True, "outcome": "APPROVED", "release": f"5_release/{rel_name}", "vsa": f"5_release/{rel_name}/vsa.json"}

    existing_releases = sorted(
        (p for p in rel_dir.iterdir() if p.is_dir() and re.fullmatch(r"release_\d{3,}", p.name)),
        key=lambda p: int(p.name.split("_")[1]),
    )
    prev_release = existing_releases[-1].name if existing_releases else "NONE"
    nums = [int(p.name.split("_")[1]) for p in existing_releases]
    rel_name = f"release_{(max(nums) + 1) if nums else 1:03d}"
    tmp = rel_dir / (rel_name + ".tmp")
    if tmp.exists():
        shutil.rmtree(tmp)
    (tmp / "artifact").mkdir(parents=True)
    if (rdir / "artifact").is_dir():
        ignore_fn = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".pytest_cache", ".ruff_cache")
        for item in (rdir / "artifact").iterdir():
            if item.name in ("__pycache__", ".pytest_cache", ".ruff_cache") or item.name.endswith((".pyc", ".pyo")):
                continue
            if item.is_dir():
                shutil.copytree(item, tmp / "artifact" / item.name, ignore=ignore_fn)
            else:
                shutil.copy2(item, tmp / "artifact" / item.name)

    ext_files = _external_candidate_files(root, rdir)
    if ext_files:
        ext_manifest = {}
        for rel in ext_files:
            src = (root / rel).resolve()
            if src.is_file():
                dst = tmp / "external" / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                ext_manifest[rel] = {"sha256": sha_file(src), "size": src.stat().st_size}
        write_json_atomic(tmp / "external_manifest.json", ext_manifest)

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

    ev_entries = parse_evidence_index(rdir / "evidence" / "index.md")
    machine = latest_verify_summary(root, rdir)
    tier_set = {e.get("oracle_tier", "O3_INDEPENDENT") for e in ev_entries if e.get("oracle_tier")}
    req_set = {e["requirement_id"] for e in ev_entries if e.get("requirement_id") and e.get("outcome") == "passed"}
    if machine:
        for cinfo in (machine.get("checks") or {}).values():
            if cinfo.get("oracle_tier"):
                tier_set.add(cinfo["oracle_tier"])
        for req_id, req_st in (machine.get("requirements") or {}).items():
            if req_st == "PASS":
                req_set.add(req_id)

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
        "check_sha": ident["check_sha"],
        "index_sha": ident["index_sha"],
        "gate_sha": ident["gate_sha"],
        "decision_sha": decision_sha,
        "review_sha": review_sha,
        "work_agent": read_agent(rdir, "work_agent.txt"),
        "check_agent": read_agent(rdir, "check_agent.txt"),
        "oracle_tiers": sorted(tier_set),
        "requirements_covered": sorted(req_set),
        "released_at": released_at,
    }
    write_json_atomic(tmp / "vsa.json", vsa)

    _check_input_freshness(root)
    os.replace(tmp, rel_dir / rel_name)
    finalize_outcome(
        hist,
        "APPROVED",
        [f"release：5_release/{rel_name}", f"decision_sha：{decision_sha}", f"review_sha：{review_sha}"],
    )
    reset_review_entry(root)
    return {"consumed": True, "outcome": "APPROVED", "release": f"5_release/{rel_name}", "vsa": f"5_release/{rel_name}/vsa.json"}


def cmd_decide(args) -> dict:
    root = Path(args.root).resolve()
    action = getattr(args, "action", None)
    if action == "confirm":
        with locked(root / "2_tools" / ".harness.lock"):
            rec = write_intent_ack(root, note=getattr(args, "feedback", ""))
            return {"ok": True, "confirmed": True, "intent_ack": rec}

    with locked(root / "2_tools" / ".harness.lock"):
        hist_root = root / "4_review" / "history"
        if hist_root.is_dir():
            for hist in sorted(hist_root.iterdir()):
                if not hist.is_dir() or (hist / "outcome.md").is_file():
                    continue
                claimed = hist / "decision.claimed.md"
                rev_copy = hist / "REVIEW.md"
                if not claimed.is_file() or not rev_copy.is_file():
                    continue
                dec = parse_fields(read_text(claimed))
                if dec.get("决策", dec.get("decision", "PENDING")) == "APPROVE":
                    rid = dec.get("review_id", hist.name)
                    review_sha = sha_file(rev_copy)
                    must(dec.get("review_sha") == review_sha, 82, "已 claim 的 review_sha 与正文不一致")
                    must(dec.get("review_kind") == "PASS", 86, "只有 PASS Review 可以 APPROVE")
                    hint_round = parse_fields(read_text(rev_copy)).get("candidate_round")
                    rdir = _find_round_for_review(root, "PASS", rid, hint_round=hint_round)
                    return _execute_release_from_claim(root, hist, rid, review_sha, sha_file(claimed), rdir)

        decision_path = root / "4_review" / "decision.md"
        must(decision_path.is_file(), 80, "decision.md 不存在")
        dec_text = read_text(decision_path)
        dec = parse_fields(dec_text)
        rid = dec.get("review_id", "NONE")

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
            write_atomic(decision_path, dec_text)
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
        hint_round = parse_fields(rev_body).get("candidate_round")
        rdir = _find_round_for_review(root, kind, rid, hint_round=hint_round)

        if dv == "REJECT":
            feedback = extract_reject_feedback(dec_text)
            quoted = "\n".join(f"> {line}" if line else ">" for line in (feedback or "（无补充说明）").splitlines())
            raw_path = root / "1_input" / "raw.md"
            data = read_text(raw_path)
            nums = [int(n) for n in re.findall(r"^## Input (\d{3,})$", data, re.M)]
            nxt = (max(nums) + 1) if nums else 1
            addition = f"\n## Input {nxt:03d}\n\n来源：decision:{rid}\n\n{quoted}\n"
            hist, dec_sha = claim_review(root, rid)
            write_atomic(raw_path, data.rstrip("\n") + "\n" + addition)
            finalize_outcome(
                hist,
                "REJECTED",
                [f"feedback_input：Input {nxt:03d}", f"decision_sha：{dec_sha}", f"review_sha：{review_sha}"],
            )
            reset_review_entry(root)
            return {"consumed": True, "outcome": "REJECTED", "new_input": f"Input {nxt:03d}"}

        must(dv == "APPROVE", 85, "未知 decision", {"decision": dv})
        must(kind == "PASS", 86, "只有 PASS Review 可以 APPROVE")
        _check_input_freshness(root)
        hist, dec_sha = claim_review(root, rid)
        return _execute_release_from_claim(root, hist, rid, review_sha, dec_sha, rdir)
