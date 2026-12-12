"""Smith's-rule verification funnel, concurrent same-tier runner, held-out support & Diff Early Cutoff."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from xml.etree import ElementTree

from .core import (
    ORACLE_TIERS,
    TIER_RANK,
    VERIFY_EVIDENCE_FILES,
    VERIFY_TOOLS,
    clear_sha_cache,
    diff_round_artifacts,
    evidence_key,
    parse_fields,
    processed_requirements,
    read_json,
    read_text,
    sha_file,
    sha_text,
    strip_html_comments,
    verifier_fingerprint,
    write_atomic,
    write_json_atomic,
)


def _v_require(cond, msg: str) -> None:
    if not cond:
        raise ValueError(msg)


def _v_strings(value, label: str, nonempty: bool = True):
    _v_require(
        isinstance(value, list) and all(isinstance(s, str) and s.strip() for s in value),
        f"{label} must be a list of nonempty strings",
    )
    _v_require(value or not nonempty, f"{label} is empty")
    return value


def _v_below(root: Path, name: str) -> Path:
    path = Path(name)
    _v_require(not path.anchor, f"Expected a relative path: {name}")
    resolved = (root / path).resolve()
    _v_require(resolved != root and resolved.is_relative_to(root), f"Path leaves its scope: {name}")
    return resolved


def _v_load_plan(root: Path, round_dir: Path):
    plan_bytes = (round_dir / "verification.json").read_bytes()
    input_bytes = (round_dir / "input.md").read_bytes()
    plan = json.loads(plan_bytes.decode("utf-8"))
    _v_require(isinstance(plan, dict), "verification.json must be an object")
    _v_require(isinstance(plan.get("requirements"), dict), "requirements must be an object")
    requirements = plan["requirements"]
    input_text = strip_html_comments(input_bytes.decode("utf-8"))
    input_ids = re.findall(r"(?m)^-\s*\[(R[1-9][0-9]*)\](?:\[ACTIVE\])?\s+\S", input_text)
    _v_require(
        input_ids and len(set(input_ids)) == len(input_ids) and set(input_ids) == set(requirements),
        "Every active R in input.md must appear once in verification.json requirements",
    )
    _v_require(
        all(kind in ("behavior", "structure", "manual") for kind in requirements.values()),
        "Requirement kinds must be behavior, structure or manual",
    )

    candidate = _v_strings(plan.get("candidate_files"), "candidate_files")
    checks = plan.get("checks")
    _v_require(isinstance(checks, list), "checks must be a list")
    frozen = set()
    check_ids = set()
    normalized_checks = []
    for raw_check in checks:
        _v_require(isinstance(raw_check, dict), "Each check must be an object")
        check = dict(raw_check)
        name = check.get("id")
        _v_require(
            isinstance(name, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", name) and name not in check_ids,
            "Each check needs a unique lowercase id",
        )
        check_ids.add(name)
        tool = check.get("tool")
        _v_require(isinstance(tool, str) and tool in VERIFY_TOOLS, f"Unknown tool for {name}")
        tier = check.get("tier") or ("T0_static" if tool == "ruff" else "T1_unit")
        _v_require(tier in TIER_RANK, f"Unknown tier for {name}: {tier}")
        oracle_tier = check.get("oracle_tier") or ("O1_STRUCTURE" if tool == "ruff" else "O3_INDEPENDENT")
        _v_require(oracle_tier in ORACLE_TIERS, f"Unknown oracle_tier for {name}: {oracle_tier}")
        est_cost_ms = check.get("est_cost_ms", 1000.0)
        _v_require(isinstance(est_cost_ms, (int, float)) and not isinstance(est_cost_ms, bool) and est_cost_ms > 0,
                   f"{name}.est_cost_ms must be a positive number")
        fail_rate = check.get("fail_rate", 0.5)
        _v_require(isinstance(fail_rate, (int, float)) and not isinstance(fail_rate, bool) and 0.0 <= fail_rate <= 1.0,
                   f"{name}.fail_rate must be between 0 and 1")
        _v_strings(check.get("watch_paths", []), f"{name}.watch_paths", nonempty=False)
        watch_paths = list(check.get("watch_paths", []))
        _v_require(isinstance(check.get("fresh", False), bool), f"{name}.fresh must be a boolean")
        fresh = bool(check.get("fresh", False))
        _v_require(isinstance(check.get("heldout", False), bool), f"{name}.heldout must be a boolean")
        heldout = bool(check.get("heldout", False))

        ids = _v_strings(check.get("requirements"), f"{name}.requirements")
        allowed_kinds = ("structure",) if (tool == "ruff" or oracle_tier in ("O1_STRUCTURE", "O0_SELF_CLAIM")) else ("structure", "behavior")
        _v_require(
            len(set(ids)) == len(ids) and all(requirements.get(item) in allowed_kinds for item in ids),
            f"{name} has duplicate requirements or oracle_tier {oracle_tier} cannot verify their kinds",
        )
        _v_require(isinstance(check.get("basis"), str) and check["basis"].strip(), f"{name} needs a basis")
        timeout = check.get("timeout_seconds", 120)
        _v_require(type(timeout) is int and timeout > 0, f"{name} needs a positive integer timeout")
        frozen.update(_v_strings(check.get("inputs", []), f"{name}.inputs", nonempty=tool == "junit"))
        if tool == "pytest":
            tests = _v_strings(check.get("tests"), f"{name}.tests")
            frozen.update(tests)
            root_res = root.resolve()
            round_res = round_dir.resolve()
            for tname in tests:
                cur = _v_below(root, tname).parent
                while True:
                    for cfg in ("conftest.py", "pytest.ini", "pyproject.toml"):
                        cand = cur / cfg
                        if cand.is_file() and not cand.is_relative_to(round_res):
                            frozen.add(cand.relative_to(root_res).as_posix())
                    if cur == root_res:
                        break
                    cur = cur.parent
        elif tool == "ruff":
            targets = _v_strings(check.get("targets"), f"{name}.targets")
            _v_require(all(item in candidate and Path(item).suffix in (".py", ".pyi") for item in targets),
                       f"{name}.targets must be Python candidate files")
        elif tool == "cmd":
            _v_strings(check.get("argv"), f"{name}.argv")
            exp_rc = check.get("expect_exit_code", 0)
            _v_require(type(exp_rc) is int, f"{name}.expect_exit_code must be an integer")
            raw_contains = check.get("expect_stdout_contains", [])
            if isinstance(raw_contains, str):
                exp_contains = [raw_contains] if raw_contains else []
            else:
                exp_contains = list(_v_strings(raw_contains, f"{name}.expect_stdout_contains", nonempty=False))
            check["expect_exit_code"] = exp_rc
            check["expect_stdout_contains"] = exp_contains
        else:
            argv = _v_strings(check.get("argv"), f"{name}.argv")
            _v_require("{report}" not in argv[0] and sum(arg.count("{report}") for arg in argv) == 1,
                       f"{name}.argv must use {{report}} once in the arguments")
        check["tier"] = tier
        check["oracle_tier"] = oracle_tier
        check["est_cost_ms"] = float(est_cost_ms)
        check["fail_rate"] = float(fail_rate)
        check["watch_paths"] = watch_paths
        check["fresh"] = fresh
        check["heldout"] = heldout
        normalized_checks.append(check)

    paths = {}
    artifact_dir = (round_dir / "artifact").resolve()
    for name in set(candidate) | frozen:
        path = _v_below(root, name)
        in_artifact = path.is_relative_to(artifact_dir)
        if name in candidate:
            _v_require(not path.is_relative_to(round_dir) or in_artifact,
                       f"Candidate file cannot reference round metadata/evidence: {name}")
        else:
            _v_require(not path.is_relative_to(round_dir), f"Frozen verification file cannot be inside round: {name}")
        _v_require(path not in paths, f"Aliases name the same tracked file: {name}, {paths.get(path)}")
        paths[path] = name
    _v_require(not set(candidate) & frozen, "Candidate and frozen verification inputs must be separate files")
    plan = dict(plan)
    plan["checks"] = normalized_checks
    from .core import sha_bytes
    read_identity = {"input": sha_bytes(input_bytes), "plan": sha_bytes(plan_bytes)}
    return plan, sorted(frozen), read_identity


def _v_fingerprint(root: Path, names: list[str]) -> dict:
    return {name: sha_file(_v_below(root, name)) for name in sorted(set(names))}


def _v_frozen_state(root: Path, round_dir: Path, frozen: list[str]) -> dict:
    return {
        "input": sha_file(round_dir / "input.md"),
        "plan": sha_file(round_dir / "verification.json"),
        "verifier": verifier_fingerprint(),
        "verification_inputs": _v_fingerprint(root, frozen),
    }


def _v_junit_result(report: Path, returncode: int):
    if not report.is_file():
        return "CHECK_ERROR", "JUnit report missing"
    root = ElementTree.parse(report).getroot()
    if root.tag not in ("testsuite", "testsuites"):
        return "CHECK_ERROR", "Unexpected JUnit root element"
    cases = list(root.iter("testcase"))
    counts = {tag: sum(case.find(tag) is not None for case in cases) for tag in ("error", "failure", "skipped")}
    suites = [root, *root.findall(".//testsuite")]
    if counts["error"] or any(int(suite.get("errors", 0)) for suite in suites):
        return "CHECK_ERROR", "JUnit reports test or setup errors"
    inconsistent = any(
        not counts[tag] and any(int(suite.get(attribute, 0)) for suite in suites)
        for tag, attribute in (("failure", "failures"), ("skipped", "skipped"))
    )
    if inconsistent:
        return "CHECK_ERROR", "JUnit suite and case results disagree"
    if returncode == 1 and counts["failure"]:
        return "FAIL", f"{counts['failure']} test cases failed"
    if (returncode, len(cases)) == (5, 0) or (
        returncode == 0 and not counts["failure"] and (not cases or counts["skipped"])
    ):
        return "UNVERIFIED", f"{len(cases)} cases reported, {counts['skipped']} skipped"
    if returncode == 0 and not counts["failure"]:
        return "PASS", f"{len(cases)} test cases passed"
    return "CHECK_ERROR", f"Exit {returncode} is inconsistent with a passing JUnit report"


def _v_ruff_result(output: Path, returncode: int):
    findings = read_json(output)
    if not isinstance(findings, list):
        return "CHECK_ERROR", "Ruff output is not a JSON list"
    if returncode == 0 and not findings:
        return "PASS", "Ruff reported no findings"
    if returncode == 1 and findings:
        return "FAIL", f"Ruff reported {len(findings)} findings"
    return "CHECK_ERROR", f"Ruff exit {returncode} with {len(findings)} findings"


def _v_truncate_text(text: str, max_lines: int = 80, max_bytes: int = 4096) -> str:
    lines = text.splitlines()
    if len(lines) > max_lines:
        lines = ["...(truncated earlier lines)..."] + lines[-(max_lines - 1):]
    out = "\n".join(lines).strip()
    encoded = out.encode("utf-8", errors="ignore")
    if len(encoded) > max_bytes:
        out = encoded[: max_bytes - 20].decode("utf-8", errors="ignore").rstrip() + "\n...(byte limit)"
    return out


def _v_failure_summary(tool: str, folder: Path, status: str, note: str) -> str:
    if status == "PASS":
        return ""
    snippets = [note] if note else []
    try:
        if tool in ("pytest", "junit") and (folder / "report.xml").is_file():
            root = ElementTree.parse(folder / "report.xml").getroot()
            for case in root.iter("testcase"):
                for tag in ("failure", "error"):
                    el = case.find(tag)
                    if el is not None:
                        msg = (el.get("message") or "").strip()
                        body = (el.text or "").strip().splitlines()
                        tail = " | ".join(body[-3:]) if body else ""
                        snippets.append(f"{case.get('classname', '')}.{case.get('name', '')}: {msg} {tail}".strip())
        elif tool == "ruff" and (folder / "stdout.log").is_file():
            findings = json.loads((folder / "stdout.log").read_text(encoding="utf-8", errors="replace"))
            if isinstance(findings, list):
                for item in findings[:40]:
                    loc = item.get("location") or {}
                    snippets.append(f"{item.get('filename')}:{loc.get('row')}:{loc.get('column')} {item.get('code')} {item.get('message')}")
    except (OSError, ValueError, ElementTree.ParseError):
        pass
    for fname in ("stderr.log", "stdout.log"):
        p = folder / fname
        if p.is_file():
            txt = p.read_text(encoding="utf-8", errors="replace").strip()
            if txt:
                snippets.append(f"[{fname}]\n" + txt)
    return _v_truncate_text("\n".join(snippets))


def _v_cmd_result(folder: Path, returncode: int, check: dict):
    out_path = folder / "stdout.log"
    stdout_text = out_path.read_text(encoding="utf-8", errors="replace") if out_path.is_file() else ""
    expected_rc = check.get("expect_exit_code", 0)
    if returncode != expected_rc:
        return "FAIL", f"Command exited {returncode} (expected {expected_rc})"
    missing = [s for s in check.get("expect_stdout_contains", []) if s not in stdout_text]
    if missing:
        return "FAIL", f"Stdout missing expected text: {missing[:3]}"
    return "PASS", f"Command exited {returncode} cleanly"


def _v_tool_result(tool: str, folder: Path, returncode, check: dict | None = None):
    if returncode is None:
        return "CHECK_ERROR", "Tool launch or execution failed. See stderr.log"
    try:
        if tool == "ruff":
            return _v_ruff_result(folder / "stdout.log", returncode)
        if tool == "cmd":
            return _v_cmd_result(folder, returncode, check or {})
        return _v_junit_result(folder / "report.xml", returncode)
    except (OSError, ValueError, ElementTree.ParseError) as exc:
        return "CHECK_ERROR", f"Cannot read structured tool output: {exc}"


def _v_evidence_hashes(folder: Path) -> dict:
    return {name: sha_file(folder / name) for name in VERIFY_EVIDENCE_FILES if (folder / name).is_file()}


def _v_run_check(root: Path, check: dict, folder: Path) -> dict:
    folder.mkdir()
    tool = check["tool"]
    report = str(folder / "report.xml")
    if tool == "pytest":
        command = [sys.executable, "-m", "pytest", f"--junitxml={report}", *(_v_below(root, i).as_posix() for i in check["tests"])]
    elif tool == "ruff":
        command = [sys.executable, "-m", "ruff", "check", "--output-format=json", "--no-cache",
                   *(_v_below(root, i).as_posix() for i in check["targets"])]
    elif tool == "cmd":
        command = [sys.executable if arg == "{python}" else arg for arg in check["argv"]]
    else:
        command = [arg.replace("{report}", report) for arg in check["argv"]]
    started = time.monotonic()
    returncode = None
    with (folder / "stdout.log").open("wb") as stdout, (folder / "stderr.log").open("wb") as stderr:
        try:
            run = subprocess.run(
                command, cwd=root, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                timeout=check.get("timeout_seconds", 120), check=False,
            )
            returncode = run.returncode
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            stderr.write(f"\n{type(exc).__name__}: {exc}\n".encode())
    return {
        "skipped": False,
        "command": command,
        "returncode": returncode,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "evidence": _v_evidence_hashes(folder),
    }


def _v_summarize(root: Path, plan: dict, attempt: Path, receipt: dict) -> dict:
    by_requirement = {item: [] for item in plan["requirements"]}
    results = {}
    for check in plan["checks"]:
        name = check["id"]
        record = receipt["checks"][name]
        reused_from = None
        if record.get("skipped"):
            status = "SKIPPED_SHORT_CIRCUIT"
            note = record.get("reason", "Short-circuited after earlier tier FAIL")
            folder_str = ""
            failure_summary = ""
        elif record.get("reused"):
            folder = _v_below(root, record["reused_evidence_dir"])
            _v_require(
                {"stdout.log", "stderr.log"} <= record["evidence"].keys()
                and _v_evidence_hashes(folder) == record["evidence"],
                f"Reused evidence is missing or changed: {name}",
            )
            status, note = _v_tool_result(check["tool"], folder, record["returncode"], check)
            reused_from = record.get("reused_from")
            folder_str = str(folder)
            failure_summary = _v_failure_summary(check["tool"], folder, status, note) if status != "PASS" else ""
        else:
            folder = _v_below(attempt, name)
            _v_require(
                {"stdout.log", "stderr.log"} <= record["evidence"].keys()
                and _v_evidence_hashes(folder) == record["evidence"],
                f"Evidence is missing or changed: {name}",
            )
            status, note = _v_tool_result(check["tool"], folder, record["returncode"], check)
            folder_str = str(folder)
            failure_summary = _v_failure_summary(check["tool"], folder, status, note) if status != "PASS" else ""
        entry = {
            "status": status,
            "note": note,
            "tier": check["tier"],
            "oracle_tier": check["oracle_tier"],
            "heldout": check.get("heldout", False),
            "seconds": record.get("elapsed_seconds", 0.0),
            "evidence": folder_str,
        }
        if reused_from:
            entry["reused_from"] = reused_from
        if failure_summary:
            entry["failure_summary"] = failure_summary
        results[name] = entry
        for item in check["requirements"]:
            by_requirement[item].append(status)

    requirements = {}
    for item, statuses in by_requirement.items():
        if not statuses:
            status = "NEEDS_REVIEW" if plan["requirements"][item] == "manual" else "UNVERIFIED"
        else:
            status = next(
                (v for v in ("FAIL", "CHECK_ERROR", "UNVERIFIED", "SKIPPED_SHORT_CIRCUIT", "PASS") if v in statuses),
                "UNVERIFIED",
            )
        requirements[item] = status
    values = set(requirements.values())
    verdict = "FAIL" if "FAIL" in values else ("PASS" if values == {"PASS"} else "BLOCKED")
    return {
        "verdict": verdict,
        "execution_order": receipt.get("execution_order", [c["id"] for c in plan["checks"]]),
        "requirements": requirements,
        "checks": results,
        "receipt": str(attempt / "receipt.json"),
    }


def _v_check_sig(check: dict) -> dict:
    keys = (
        "tool", "tier", "oracle_tier", "requirements", "inputs", "tests", "targets",
        "argv", "expect_exit_code", "expect_stdout_contains", "timeout_seconds",
        "watch_paths", "heldout",
    )
    return {k: check.get(k) for k in keys if k in check}


def _path_matches_watch(changed: str, watch_path: str) -> bool:
    c = changed.strip("/").replace("\\", "/")
    w = watch_path.strip("/").replace("\\", "/")
    if not w:
        return False
    return c == w or c.startswith(w + "/") or c.endswith("/" + w)


def _find_parent_reuse_pool(root: Path, round_dir: Path, plan: dict, state: dict, candidate: dict) -> dict:
    meta = parse_fields(read_text(round_dir / "meta.md")) if (round_dir / "meta.md").is_file() else {}
    p_name = meta.get("parent_round", "NONE")
    if p_name in ("NONE", ""):
        return {}
    parent_dir = (root / "3_runs" / p_name).resolve()
    if not parent_dir.is_dir() or not (parent_dir / "verification.json").is_file() or not (parent_dir / "check.md").is_file():
        return {}
    verdict = parse_fields(read_text(parent_dir / "check.md")).get("结论")
    if verdict not in ("PASS", "FAIL"):
        return {}
    runs = sorted(
        (p for p in (parent_dir / "evidence").glob("run-*") if p.is_dir() and (p / "receipt.json").is_file()),
        key=lambda p: p.stat().st_mtime,
    )
    if not runs:
        return {}
    p_attempt = runs[-1]
    try:
        p_plan, _, _ = _v_load_plan(root, parent_dir)
        p_receipt = read_json(p_attempt / "receipt.json")
    except (OSError, ValueError):
        return {}
    if p_receipt.get("frozen", {}).get("verifier") != state.get("verifier"):
        return {}

    art_diff = diff_round_artifacts(round_dir, parent_dir)
    changed_paths = set()
    for bucket in ("added", "modified", "deleted"):
        for rel in art_diff[bucket]:
            changed_paths.add(rel)
            changed_paths.add(f"artifact/{rel}")
            changed_paths.add(f"3_runs/{round_dir.name}/artifact/{rel}")
            changed_paths.add(f"3_runs/{parent_dir.name}/artifact/{rel}")
    prev_cand = p_receipt.get("candidate") or {}
    r_prefix = f"3_runs/{round_dir.name}/"
    p_prefix = f"3_runs/{parent_dir.name}/"
    for k in set(candidate) | set(prev_cand):
        norm = Path(k).as_posix()
        if norm.startswith(r_prefix) or norm.startswith(p_prefix):
            continue
        if candidate.get(k) != prev_cand.get(k):
            changed_paths.add(norm)

    cur_input_lines = processed_requirements(read_text(round_dir / "input.md")) if (round_dir / "input.md").is_file() else {}
    par_input_lines = processed_requirements(read_text(parent_dir / "input.md")) if (parent_dir / "input.md").is_file() else {}
    p_checks = {c["id"]: c for c in p_plan.get("checks", [])}
    reusable = {}
    for check in plan["checks"]:
        cid = check["id"]
        if check.get("fresh", False) or not check.get("watch_paths"):
            continue
        pc = p_checks.get(cid)
        prec = (p_receipt.get("checks") or {}).get(cid)
        if not pc or not prec or prec.get("skipped"):
            continue
        if _v_check_sig(check) != _v_check_sig(pc):
            continue
        if any(cur_input_lines.get(r, {}).get("line") != par_input_lines.get(r, {}).get("line") for r in check["requirements"]):
            continue
        frozen_refs = set(check.get("inputs", [])) | set(check.get("tests", []))
        if check["tool"] == "pytest":
            frozen_refs |= {fn for fn in state["verification_inputs"] if Path(fn).name in ("conftest.py", "pytest.ini", "pyproject.toml")}
        p_ver_in = (p_receipt.get("frozen") or {}).get("verification_inputs") or {}
        if any(p_ver_in.get(fn) != state["verification_inputs"].get(fn) for fn in frozen_refs):
            continue
        if any(_path_matches_watch(cp, wp) for cp in changed_paths for wp in check["watch_paths"]):
            continue
        if prec.get("reused") and prec.get("reused_evidence_dir"):
            ev_folder = _v_below(root, prec["reused_evidence_dir"])
        else:
            ev_folder = p_attempt / cid
        if not ev_folder.is_dir():
            continue
        try:
            if _v_evidence_hashes(ev_folder) != prec.get("evidence"):
                continue
            st, _ = _v_tool_result(check["tool"], ev_folder, prec.get("returncode"), check)
        except (OSError, ValueError):
            continue
        if st != "PASS":
            continue
        reusable[cid] = {
            "skipped": False,
            "reused": True,
            "reused_from": prec.get("reused_from") or p_name,
            "reused_evidence_dir": ev_folder.relative_to(root).as_posix(),
            "command": prec.get("command", []),
            "returncode": prec.get("returncode"),
            "elapsed_seconds": 0.0,
            "evidence": prec["evidence"],
        }
    return reusable


def _sync_machine_evidence_index(
    root: Path,
    round_dir: Path,
    plan: dict,
    state: dict,
    candidate: dict,
    attempt_dir: Path,
    receipt: dict,
    summary: dict,
) -> None:
    index_path = round_dir / "evidence" / "index.md"
    preserved_blocks = []
    if index_path.is_file():
        for raw_block in re.split(r"^### ", read_text(index_path), flags=re.M)[1:]:
            eid = raw_block.splitlines()[0].strip()
            if not eid.startswith("MV-"):
                preserved_blocks.append("### " + raw_block.strip())

    input_text = read_text(round_dir / "input.md") if (round_dir / "input.md").is_file() else ""
    req_lines = processed_requirements(input_text)
    fallback_dep_rel = (round_dir / "verification.json").relative_to(root).as_posix()
    new_blocks = []
    for check in plan["checks"]:
        cid = check["id"]
        rec = receipt["checks"][cid]
        res = summary["checks"][cid]
        if res["status"] == "SKIPPED_SHORT_CIRCUIT":
            continue
        dep_names = set(candidate.keys()) | set(check.get("inputs", [])) | set(check.get("tests", []))
        deps = {}
        for dname in sorted(dep_names):
            dp = _v_below(root, dname)
            if dp.is_file():
                deps[dp.relative_to(root).as_posix()] = sha_file(dp)
        if not deps:
            deps[fallback_dep_rel] = state["plan"]

        if rec.get("reused") and rec.get("reused_evidence_dir"):
            ev_folder = _v_below(root, rec["reused_evidence_dir"])
        else:
            ev_folder = attempt_dir / cid
        out_file = (ev_folder / "report.xml") if (ev_folder / "report.xml").is_file() else (ev_folder / "stdout.log")
        if out_file.is_file():
            out_rel = out_file.relative_to(root).as_posix()
            out_sha = sha_file(out_file)
        else:
            out_rel = "NONE"
            out_sha = "NONE"

        cmd_str = (" ".join(str(x) for x in rec.get("command", [])) or cid).replace("`", "")
        verifier = f"harness.py:{check['tool']}:{cid}"
        verifier_sha = state["verifier"]
        origin_round = rec.get("reused_from") or round_dir.name
        fresh_val = "true" if check.get("fresh") else "false"
        outcome = "passed" if res["status"] == "PASS" else "failed"
        for rid in check["requirements"]:
            rline = req_lines.get(rid, {}).get("line", "")
            req_sha = sha_text(rline) if rline else sha_text("")
            eid = f"MV-{cid}-{rid}"
            ev_key = evidence_key(rid, req_sha, verifier, verifier_sha, cmd_str, deps, "NONE", "python", "NONE")
            lines = [
                f"### {eid}",
                f"- requirement_id：{rid}",
                f"- requirement_sha：{req_sha}",
                f"- verifier：{verifier}",
                f"- verifier_sha：{verifier_sha}",
                f"- command：`{cmd_str}`",
                "- dependencies：",
            ]
            for dk, dv in sorted(deps.items()):
                lines.append(f"  - {dk}：{dv}")
            lines += [
                "- tool_sha256：NONE",
                "- env：python",
                "- seed：NONE",
                f"- oracle_tier：{check['oracle_tier']}",
                f"- heldout：{'true' if check.get('heldout') else 'false'}",
                f"- origin_round：{origin_round}",
                f"- fresh：{fresh_val}",
                f"- outcome：{outcome}",
                f"- output：{out_rel}",
                f"- output_sha256：{out_sha}",
                f"- evidence_key：{ev_key}",
            ]
            new_blocks.append("\n".join(lines))

    header = "# Evidence Index\n\n> Auto-synced by harness verify + manual entries preserved.\n"
    all_blocks = preserved_blocks + new_blocks
    body = header + ("\n" + "\n\n".join(all_blocks) + "\n" if all_blocks else "\n")
    write_atomic(index_path, body)


def run_verify_action(root: Path, rdir: Path, action: str, attempt: str | None = None, fail_fast: bool = True) -> dict:
    try:
        root = root.resolve()
        round_dir = rdir.resolve()
        plan, frozen, read_identity = _v_load_plan(root, round_dir)
        state = _v_frozen_state(root, round_dir, frozen)
        _v_require(all(state[k] == v for k, v in read_identity.items()), "Input or plan changed while being read")
        anchor = round_dir / "verification.lock.json"
        if action == "freeze":
            _v_require(not anchor.exists(), "verification.lock.json already exists")
            write_json_atomic(anchor, state)
            return {"verdict": "FROZEN", "lock": str(anchor)}
        _v_require(read_json(anchor) == state, "Frozen input, plan, verifier or verification files changed")
        candidate = _v_fingerprint(root, plan["candidate_files"])
        if action == "run":
            evidence = round_dir / "evidence"
            evidence.mkdir(parents=True, exist_ok=True)
            attempt_dir = Path(tempfile.mkdtemp(prefix="run-", dir=evidence))
            reusable = _find_parent_reuse_pool(root, round_dir, plan, state, candidate)
            ordered = sorted(
                plan["checks"],
                key=lambda c: (TIER_RANK[c["tier"]], -(c["fail_rate"] / c["est_cost_ms"]), c["id"]),
            )
            records = {}
            failed_tier = None

            # Group by tier rank so independent checks in the same tier run concurrently
            tier_groups: dict[int, list[dict]] = {}
            for check in ordered:
                tier_groups.setdefault(TIER_RANK[check["tier"]], []).append(check)

            for rank in sorted(tier_groups):
                group = tier_groups[rank]
                if fail_fast and failed_tier is not None and rank > failed_tier:
                    for check in group:
                        records[check["id"]] = {
                            "skipped": True,
                            "reason": f"Short-circuited after business FAIL in tier rank {failed_tier}",
                            "elapsed_seconds": 0.0,
                            "evidence": {},
                        }
                    continue

                to_run = []
                for check in group:
                    if check["id"] in reusable:
                        records[check["id"]] = reusable[check["id"]]
                    else:
                        to_run.append(check)

                if len(to_run) == 1:
                    c = to_run[0]
                    records[c["id"]] = _v_run_check(root, c, attempt_dir / c["id"])
                elif len(to_run) > 1:
                    with ThreadPoolExecutor(max_workers=min(4, len(to_run))) as pool:
                        futs = [(c, pool.submit(_v_run_check, root, c, attempt_dir / c["id"])) for c in to_run]
                        for c, fut in futs:
                            records[c["id"]] = fut.result()

                if fail_fast:
                    for check in group:
                        rec = records[check["id"]]
                        if rec.get("skipped") or rec.get("reused"):
                            continue
                        st, _ = _v_tool_result(check["tool"], attempt_dir / check["id"], rec["returncode"], check)
                        if st == "FAIL":
                            failed_tier = rank if failed_tier is None else min(failed_tier, rank)
                            break

            # Clear process-local hash cache before TOCTOU end check so mid-run mutations are caught
            clear_sha_cache()
            _v_require(state == _v_frozen_state(root, round_dir, frozen), "Frozen files changed during verification")
            _v_require(candidate == _v_fingerprint(root, plan["candidate_files"]), "Candidate changed during verification")
            receipt = {
                "frozen": state,
                "candidate": candidate,
                "execution_order": [c["id"] for c in ordered],
                "checks": records,
            }
            write_json_atomic(attempt_dir / "receipt.json", receipt)
            summary = _v_summarize(root, plan, attempt_dir, receipt)
            _sync_machine_evidence_index(root, round_dir, plan, state, candidate, attempt_dir, receipt, summary)
            return summary

        if action == "inspect":
            _v_require(isinstance(attempt, str) and re.fullmatch(r"run-[a-z0-9_]+", attempt), "Invalid attempt name")
            attempt_dir = _v_below(round_dir, f"evidence/{attempt}")
            receipt = read_json(attempt_dir / "receipt.json")
            _v_require(
                receipt["frozen"] == state and receipt["candidate"] == candidate,
                "Receipt does not match the current frozen plan and candidate",
            )
            return _v_summarize(root, plan, attempt_dir, receipt)
        raise ValueError(f"Unknown verify action: {action}")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return {"verdict": "INVALID", "error": str(exc)}


def latest_verify_summary(root: Path, rdir: Path) -> dict | None:
    if not (rdir / "verification.lock.json").is_file():
        return None
    runs = sorted(
        (p for p in (rdir / "evidence").glob("run-*") if p.is_dir() and (p / "receipt.json").is_file()),
        key=lambda p: p.stat().st_mtime,
    )
    if not runs:
        return {"verdict": "UNVERIFIED", "error": "verification.lock.json exists but no verify run receipt found"}
    return run_verify_action(root, rdir, "inspect", attempt=runs[-1].name)
