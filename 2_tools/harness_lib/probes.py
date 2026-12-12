"""Positive/negative controls and independently specified, replayable reviewer checks."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from xml.etree import ElementTree

from .core import (
    HarnessError, _artifact_file_map, _is_ignored_artifact, _requirement_kinds, clear_sha_cache, must, parse_fields,
    processed_requirements, raw_inputs, read_dispatch,
    read_json, read_text, sha_bytes, sha_file, sha_text, verifier_fingerprint, write_json_atomic,
)
from .verify import (
    _read_plan_state, _v_below, _v_evidence_hashes, _v_run_check, _v_stdout_result, _v_tool_result,
)


def _target(root: Path, rdir: Path, name: str, candidates: list[str]) -> str:
    must(isinstance(name, str) and name.strip(), 78, "反例缺少 target")
    rel = Path(name)
    must(not rel.anchor and ".." not in rel.parts, 78, "反例路径必须在任务目录内")
    if rel.parts[:1] == ("artifact",):
        rel = rdir.relative_to(root) / rel
    path = _v_below(root, rel.as_posix())
    must(path == root / rel and path.is_file() and not _is_ignored_artifact(rel.as_posix()) and
         (path.is_relative_to(rdir / "artifact") or rel.as_posix() in candidates),
         78, "反例只允许替换实际产物或声明的候选文件")
    return rel.as_posix()


def _independent_check(spec: dict, target: str, checks: list) -> dict:
    risk = spec.get("risk")
    must(isinstance(risk, str) and risk.strip() and isinstance(spec.get("equals"), str),
         78, "独立复核须指出具体风险 risk 和独立预期 equals")
    if "argv" not in spec:
        # A built-in text comparison has no executable or dependencies to stage.
        return {"tool": "cmd", "expect_stdout_equals": spec["equals"]}
    argv = spec["argv"]
    must(isinstance(argv, list) and all(isinstance(a, str) and a.strip() for a in argv)
         and argv.count("{target}") == 1 and argv[0] != "{target}", 78,
         "复核命令须包含一个独立的 {target} 参数")
    argv = [target if a == "{target}" else a for a in argv]
    must(all(c.get("argv") != argv for c in checks), 78, "独立复核不能照抄原命令")
    return {"tool": "cmd", "argv": argv, "expect_stdout_equals": spec["equals"], "timeout_seconds": 30}


def _literal_supported(expected: str, source: str, quote: str, requirement: str) -> bool:
    """Check complete tokens in context, including signs and decimal boundaries."""
    literal = expected.replace("\r\n", "\n").replace("\r", "\n").removesuffix("\n")
    if not literal.strip():
        return False
    pattern = re.compile(r"(?<![\w.+\-−])" + re.escape(literal) + r"(?!\w|[.,]\d)")
    return all(pattern.search(text) for text in (source, quote, requirement))


def _direct_results(root: Path, direct: dict) -> dict:
    results = {}
    for rid, item in direct.items():
        try:
            mismatch = _v_stdout_result(root / item["target"], {"expect_stdout_equals": item["equals"]})
            results[rid] = "TEXT_MISMATCH" if mismatch else "PASS"
        except (OSError, UnicodeError):
            results[rid] = "UNREADABLE_TEXT"
    return results


def prepare_probes(root: Path, rdir: Path, checker: str, *, pin: bool = False) -> dict:
    """Read expected outcomes before running any checks, binding them to this dispatch."""
    independent = checker != "deterministic-fastpass"
    dispatch = read_dispatch(rdir, "check" if independent else "work")
    plan, frozen = {}, []
    if (rdir / "verification.lock.json").is_file():
        plan, frozen, _ = _read_plan_state(root, rdir)
    controls = plan.get("controls", {})
    input_text = read_text(rdir / "input.md")
    contract = processed_requirements(input_text)
    active = {key for key, info in contract.items() if info["status"] == "ACTIVE"}
    kinds = plan.get("requirements") or _requirement_kinds(rdir, input_text)
    manual = sorted(rid for rid in active if kinds[rid] == "manual")
    automatic = active.difference(manual)
    if manual and (not independent or not automatic):
        raise HarnessError(78, "、".join(manual) + " 需要人工判断，请说明待确认内容，不能用样本代替",
                           {"manual": manual})
    raw, sections = raw_inputs(root / "1_input/raw.md")
    meta = parse_fields(read_text(rdir / "meta.md"))
    stop = next((end for num, _, end in sections if f"Input {num}" == meta["input_revision"]), None)
    must(stop is not None, 78, "找不到本轮确认的原始输入")
    raw = raw[:stop]
    must(sha_bytes(raw) == meta["raw_prefix_sha"], 78, "原始需求与派工快照不一致")
    quotes = {num: raw[start:end].decode().partition("\n")[2] for num, start, end in sections if end <= stop}
    candidates = plan.get("candidate_files", [])
    checks = plan.get("checks", [])
    jobs, direct = {}, {}
    groups = [("control", controls)]
    if independent:
        file = rdir / "evidence" / f"challenge-{dispatch['dispatch_id']}.json"
        must(file.is_file() and not file.is_symlink(), 78, "请先独立填写派工指定的反例文件", {"path": str(file)})
        challenge = read_json(file)
        must(isinstance(challenge, dict), 78, "独立判据须按需求编号提交")
        missing = sorted(automatic - challenge.keys())
        must(not missing, 78, "、".join(missing) + " 缺少独立判据", {"missing": missing})
        must(set(challenge) == automatic, 78, "判据包含非当前需求或人工项，请单列人工判断的缺口")
        groups.append(("review", challenge))
    else:
        must(set(controls) == active, 78, "自动直通需要每条需求都有冻结反例", {"missing": sorted(active - set(controls))})
    for kind, specs in groups:
        for rid, spec in specs.items():
            must(isinstance(spec, dict) and rid in active, 78, "反例需求或格式无效")
            source = spec.get("source")
            requirement = contract[rid]["text"]
            origins = re.findall(r"来源\s*[:：]?\s*Input\s+(\d{3,})", requirement)
            allowed = origins or list(quotes)
            if not independent:
                allowed = [num for num in allowed if f"Input {num}" == meta["input_revision"]]
            must(isinstance(source, str) and source.strip(), 78, f"{rid} 缺少原话摘录")
            matches = [quotes[num] for num in allowed if num in quotes and source in quotes[num]]
            must(matches, 78, f"{rid} 的原话摘录与对应输入不符，请核对来源和最新修订", {"source_mismatch": rid})
            target = _target(root, rdir, spec.get("target"), candidates)
            if kind == "review" and set(spec) == {"target", "source", "risk", "equals"}:
                must(isinstance(spec["risk"], str) and spec["risk"].strip() and
                     isinstance(spec["equals"], str) and any(
                         _literal_supported(spec["equals"], source, q, requirement) for q in matches
                     ), 78, f"{rid} 全文直比须提供风险和原话、需求均支持的明确预期")
                direct[rid] = {"target": target, "equals": spec["equals"]}
                continue
            bad = spec.get("bad")
            must(isinstance(bad, str), 78, f"{rid} 缺少错误样本 bad")
            if kind == "control":
                check = next(c for c in checks if c["id"] == spec["check"])
                if not independent:
                    expected = check.get("expect_stdout_equals", "")
                    must(_literal_supported(expected, source, matches[0], requirement),
                         78, f"{rid} 无法同时从最新原话和当前需求核对精确期望，需独立复核")
                    direct[rid] = {"target": target, "equals": expected}
            else:
                must(not set(spec) - {"target", "source", "risk", "bad", "argv", "equals"},
                     78, f"{rid} 的独立反例存在未知字段")
                check = _independent_check(spec, target, checks)
                if not plan:
                    must("argv" not in spec and any(
                        _literal_supported(spec["equals"], source, q, requirement) for q in matches
                    ), 78, f"{rid} 缺少独立可核对的全文依据，验证运行行为需先冻结计划")
                primary = jobs.get("control-" + rid)
                must(not primary or (primary["target"], primary["bad"]) != (target, bad),
                     78, f"{rid} 需要与原计划不同的反例")
            jobs[f"{kind}-{rid}"] = {"target": target, "bad": bad, "check": check}
    if not independent or not plan:
        artifact = rdir / "artifact"
        actual = {artifact / rel for rel in _artifact_file_map(artifact)}
        targets = {root / item["target"] for item in (*jobs.values(), *direct.values())}
        must(actual == targets, 78, "全文核对未覆盖所有交付文件，请检查额外文件或使用冻结计划和独立复核")
    files = sorted(set(candidates + frozen + [item["target"] for item in (*jobs.values(), *direct.values())]))
    context = [groups, dispatch["dispatch_id"], checker, sha_bytes(raw), verifier_fingerprint(), direct]
    key = sha_text(json.dumps(context, sort_keys=True))
    if independent:
        lock = file.with_suffix(".lock.json")
        if pin and not lock.exists():
            write_json_atomic(lock, {"key": key})
        must(lock.is_file() and read_json(lock) == {"key": key}, 78,
             "已执行过验证，不能按结果改写独立预期。如需更换判据请重新派发 Check")
    return {"jobs": jobs, "direct": direct, "files": files, "key": key, "manual": manual}


def _run_variant(root: Path, files: list[str], job: dict, folder: Path, variant: str) -> dict:
    """Use private copies, temporary files, hash state and logs for each run."""
    clear_sha_cache()
    check = job["check"]
    if check.get("tool") == "cmd" and "argv" not in check:
        path = folder / variant
        path.mkdir()
        stdout = path / "stdout.log"
        if variant == "negative":
            stdout.write_bytes(job["bad"].encode())
        else:
            shutil.copyfile(_v_below(root, job["target"]), stdout)
        (path / "stderr.log").touch()
        return {"command": ["builtin:read-text", job["target"]], "returncode": 0,
                "evidence": _v_evidence_hashes(path)}
    with tempfile.TemporaryDirectory(prefix="workcheck-") as tmp:
        base = Path(tmp).resolve()
        workspace, scratch = base / "task", base / "tmp"
        scratch.mkdir()
        for name in files:
            src = _v_below(root, name)
            dst = workspace / src.relative_to(root)
            dst.parent.mkdir(parents=True, exist_ok=True)
            if variant == "negative" and dst == workspace / job["target"]:
                dst.write_bytes(job["bad"].encode())
            else:
                shutil.copy2(src, dst)
        target = workspace / job["target"]
        expected = sha_file(target)
        rec = _v_run_check(workspace, job["check"], folder / variant, scratch=scratch)
        clear_sha_cache()
        must(sha_file(target) == expected, 78, "验证命令修改了反例副本")
        return rec


def _run_probes(root: Path, spec: dict, attempt: Path) -> dict:
    jobs = spec["jobs"]
    setting = os.environ.get("WORKCHECK_PROBE_WORKERS", "4")
    must(setting in ("1", "2", "3", "4"), 78, "WORKCHECK_PROBE_WORKERS 须为 1 到 4")
    limit = min(int(setting), os.cpu_count() or 1, 2 * len(jobs))
    must(limit > 0, 78, "没有可执行的反例")
    # A single executor bounds the entire round, including both sides of every pair.
    with ThreadPoolExecutor(max_workers=limit, thread_name_prefix="probe") as pool:
        pending = {}
        for name, job in jobs.items():
            folder = attempt / name
            folder.mkdir()
            pending[name] = {
                variant: pool.submit(_run_variant, root, spec["files"], job, folder, variant)
                for variant in ("actual", "negative")
            }
        return {name: {side: future.result() for side, future in pair.items()}
                for name, pair in pending.items()}


def _assertion_failed(report: Path) -> bool:
    """A crash, collection error or missing test is not a successful negative control."""
    seen = False
    with report.open("rb") as stream:
        for _, node in ElementTree.iterparse(stream):
            if node.tag == "skipped":
                return False
            if node.tag == "failure":
                kind = node.get("type", "").split(".")[-1]
                message = node.get("message", "").lstrip()
                if kind not in ("AssertionError", "AssertionFailedError") and not message.startswith(("assert ", "AssertionError")):
                    return False
                seen = True
            node.clear()
    return seen


def _assess_pair(root: Path, folder: Path, job: dict, pair: dict) -> str:
    check = job["check"]
    if sha_file(root / job["target"]) == sha_bytes(job["bad"].encode()):
        return "CANDIDATE_EQUALS_NEGATIVE"
    for variant in ("actual", "negative"):
        rec = pair[variant]
        path = folder / variant
        must({"stdout.log", "stderr.log"} <= rec["evidence"].keys() and
             _v_evidence_hashes(path) == rec["evidence"], 78, "反例原始证据缺失或已改变")
        if check["tool"] == "cmd" and "argv" not in check:
            expected = sha_file(root / job["target"]) if variant == "actual" else sha_bytes(job["bad"].encode())
            must(rec["evidence"]["stdout.log"] == expected, 78, "内置全文核对样本与原始内容不一致")
        status, _ = _v_tool_result(check["tool"], path, rec["returncode"], check)
        if variant == "actual":
            if rec["returncode"] != 0:
                return "CONTROL_ERROR"
            if status != "PASS":
                return "EXPECTED_RESULT_MISMATCH" if status == "FAIL" else "CONTROL_ERROR"
        elif status == "PASS":
            return "NEGATIVE_ACCEPTED"
        elif status != "FAIL" or (check["tool"] == "cmd" and rec["returncode"] != check.get("expect_exit_code", 0)):
            return "CONTROL_ERROR"
        elif check["tool"] in ("junit", "pytest") and not _assertion_failed(path / "report.xml"):
            return "CONTROL_ERROR"
    return "PASS"


def probe_evidence(root: Path, rdir: Path, checker: str, artifact_sha: str, index_sha: str,
                   prepared: dict | None = None) -> dict:
    """Run once during check. At review and release only re-derive outcomes from sealed logs."""
    spec = prepare_probes(root, rdir, checker)
    must(not spec["manual"], 78, "存在需人工判断的需求", {"manual": spec["manual"]})
    evidence = rdir / "evidence"
    path = evidence / "probe-receipt.json"
    binding = {"key": spec["key"], "artifact_sha": artifact_sha, "index_sha": index_sha}
    if prepared is not None:
        must(spec == prepared, 78, "验证过程中反例或判据发生变化")
        attempt = Path(tempfile.mkdtemp(prefix="probe-", dir=evidence))
        pairs = _run_probes(root, spec, attempt) if spec["jobs"] else {}
        clear_sha_cache()
        must(prepare_probes(root, rdir, checker) == prepared, 78, "验证期间反例或计划已改变")
        receipt = {**binding, "attempt": attempt.name, "pairs": pairs, "direct": _direct_results(root, spec["direct"])}
        write_json_atomic(path, receipt)
    else:
        must(path.is_file(), 78, "缺少独立反例验证回执")
        receipt = read_json(path)
        must(all(receipt.get(k) == v for k, v in binding.items()) and
             re.fullmatch(r"probe-[a-z0-9_]+", receipt["attempt"]), 78, "反例回执与当前派工或证据不一致")
        attempt = _v_below(evidence, receipt["attempt"])
    direct = _direct_results(root, spec["direct"]) if prepared is None else receipt["direct"]
    must(receipt.get("direct") == direct, 78, "全文直比回执与当前产物不一致")
    results = {name: _assess_pair(root, attempt / name, job, receipt["pairs"][name])
               for name, job in spec["jobs"].items()}
    statuses = [*results.values(), *direct.values()]
    return {"ok": bool(statuses) and all(v == "PASS" for v in statuses), "results": results, "direct": direct}


def independent_coverage(probes: dict | None) -> set[str]:
    """Without a frozen plan only grounded, replayed text comparisons are admissible."""
    if not probes or not probes["ok"]:
        return set()
    return {name[7:] for name in probes["results"] if name.startswith("review-")} | set(probes["direct"])


def probe_issues(probes: dict | None) -> dict[str, str]:
    reasons = {
        "NEGATIVE_ACCEPTED": "原检查也接受错误样本，需修订判据",
        "CANDIDATE_EQUALS_NEGATIVE": "产物与错误样本相同，请核对交付内容",
        "EXPECTED_RESULT_MISMATCH": "产物未满足复核预期，请核对原话和结果",
        "CONTROL_ERROR": "对照执行异常，请检查依赖和断言",
        "TEXT_MISMATCH": "交付文件全文与预期不一致，请核对内容及空白",
        "UNREADABLE_TEXT": "无法按 UTF-8 核对全文，请改用适合该文件的独立检查",
    }
    issues = {}
    if probes and not probes["ok"]:
        for name, result in probes.get("results", {}).items():
            if result != "PASS":
                issues[name] = f"{reasons.get(result, '反例验证未通过')}（{result}）"
        for rid, result in probes.get("direct", {}).items():
            if result != "PASS":
                issues["direct-" + rid] = f"{reasons.get(result, '全文核对未通过')}（{result}）"
    return issues


def require_passed_probes(root: Path, rdir: Path, ident: dict, checker: str) -> dict:
    try:
        outcome = probe_evidence(root, rdir, checker, ident["artifact_sha"], ident["index_sha"])
        must(outcome["ok"], 78, "反例验证未通过", outcome)
        return outcome
    except (OSError, ValueError, AttributeError, KeyError, TypeError) as exc:
        raise HarnessError(78, f"反例证据无法复核: {exc}") from exc
