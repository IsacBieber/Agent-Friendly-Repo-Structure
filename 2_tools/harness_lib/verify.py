"""Smith's-rule verification funnel, concurrent same-tier runner, held-out support & Diff Early Cutoff."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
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
    HarnessError,
    clear_sha_cache,
    evidence_key,
    make_identity,
    parse_fields,
    processed_requirements,
    read_json,
    read_text,
    sha_file,
    sha_text,
    verifier_fingerprint,
    verify_evidence_index,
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
    contract = processed_requirements(input_bytes.decode("utf-8"))
    input_ids = {rid for rid, info in contract.items() if info["status"] == "ACTIVE"}
    _v_require(
        input_ids and input_ids == set(requirements),
        "Every active R in input.md must appear once in verification.json requirements",
    )
    _v_require(
        all(kind in ("behavior", "structure", "manual") for kind in requirements.values()),
        "Requirement kinds must be behavior, structure or manual",
    )
    for rid, kind in requirements.items():
        declared = re.match(r"^\[(behavior|structure|manual)\]", contract[rid]["text"], re.I)
        _v_require(not declared or declared[1].lower() == kind, f"{rid} kind conflicts with input.md")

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
        expectations = {key for key in check if key.startswith("expect_")}
        allowed = {"expect_exit_code", "expect_stdout_contains", "expect_stdout_equals"} if tool == "cmd" else set()
        _v_require(expectations <= allowed, f"{name} has unsupported expectations: {sorted(expectations - allowed)}")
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
            if "expect_stdout_equals" in check:
                _v_require(isinstance(check["expect_stdout_equals"], str) and not exp_contains,
                           f"{name}.expect_stdout_equals needs a string and cannot be combined with contains")
            if any(requirements[item] == "behavior" for item in ids):
                _v_require(exp_contains or "expect_stdout_equals" in check or "expect_exit_code" in check
                           or check.get("inputs"),
                           f"{name} needs a stdout assertion, explicit exit code or frozen test inputs")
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
    controls = plan.get("controls", {})
    _v_require(isinstance(controls, dict), "controls must be an object keyed by requirement")
    by_id = {c["id"]: c for c in normalized_checks}
    for rid, spec in controls.items():
        _v_require(isinstance(spec, dict) and set(spec) == {"check", "source", "target", "bad"}
                   and all(isinstance(s, str) for s in spec.values()),
                   f"{rid} control requires string fields check, source, target and bad")
        check = by_id.get(spec["check"])
        _v_require(check and rid in check["requirements"] and spec["source"].strip(),
                   f"{rid} control must reference a check covering this requirement and cite original input")
        target = Path(spec["target"])
        if target.parts[:1] == ("artifact",):
            target = round_dir.relative_to(root) / target
        _v_require(not target.anchor and ".." not in target.parts and target in {Path(n) for n in candidate},
                   f"{rid} control target must be a declared candidate")
        _v_require(check["tool"] in ("junit", "pytest") or
                   (check["tool"] == "cmd" and check["expect_exit_code"] == 0 and
                    (check["expect_stdout_contains"] or "expect_stdout_equals" in check)),
                   f"{rid} control needs structured tests or a command with a stdout assertion and normal exit")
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


def _read_plan_state(root: Path, round_dir: Path, *, freezing: bool = False):
    plan, frozen, identity = _v_load_plan(root, round_dir)
    state = _v_frozen_state(root, round_dir, frozen)
    _v_require(all(state[k] == v for k, v in identity.items()), "Input or plan changed while being read")
    if not freezing:
        _v_require(read_json(round_dir / "verification.lock.json") == state,
                   "Frozen input, plan, verifier or verification files changed")
    return plan, frozen, state


def _v_junit_result(report: Path, returncode: int, details=None):
    if not report.is_file():
        return "CHECK_ERROR", "JUnit report missing"
    # Count each suite independently, then roll it up into its parent.
    stack, suites = [], []
    containers = ("testsuite", "testsuites")
    outcomes = {"error": "errors", "failure": "failures", "skipped": "skipped"}
    with report.open("rb") as stream:
        for event, node in ElementTree.iterparse(stream, events=("start", "end")):
            tag = node.tag
            if event == "start":
                if tag.startswith("{") and tag.rsplit("}", 1)[-1] in (*containers, "testcase", *outcomes):
                    return "CHECK_ERROR", "Unsupported namespaced JUnit result"
                parent = stack[-1].tag if stack else None
                if tag in containers:
                    _v_require(parent is None or parent in containers, "Invalid JUnit suite nesting")
                    suites.append(dict(tests=0, errors=0, failures=0, skipped=0))
                elif not stack:
                    return "CHECK_ERROR", "Unexpected JUnit root element"
                elif tag == "testcase":
                    _v_require(parent == "testsuite", "JUnit testcase outside testsuite")
                elif tag in outcomes:
                    _v_require(parent == "testcase", f"JUnit {tag} outside testcase")
                stack.append(node)
                continue
            stack.pop()
            if tag == "testcase":
                counts = suites[-1]
                counts["tests"] += 1
                outcome = None
                for child in node:
                    if child.tag not in outcomes:
                        continue
                    _v_require(outcome in (None, child.tag), "Contradictory JUnit case outcomes")
                    outcome = child.tag
                    if details is not None and outcome != "skipped" and len(details) < 8:
                        tail = " | ".join((child.text or "")[-1024:].strip().splitlines()[-3:])
                        label = f"{node.get('classname', '')}.{node.get('name', '')}"
                        details.append(f"{label[:256]}: {child.get('message', '')[:512]} {tail}".strip())
                if outcome:
                    counts[outcomes[outcome]] += 1
            elif tag in containers:
                counts = suites.pop()
                for field, actual in counts.items():
                    if field in node.attrib and int(node.get(field)) != actual:
                        return "CHECK_ERROR", f"JUnit counter {field} does not match test cases"
                    if suites:
                        suites[-1][field] += actual
            # Keep direct case results until their testcase closes. Release other nodes immediately.
            if stack and stack[-1].tag != "testcase":
                stack[-1].remove(node)
                node.clear()

    if counts["errors"]:
        return "CHECK_ERROR", "JUnit reports test or setup errors"
    if returncode == 1 and counts["failures"]:
        return "FAIL", f"{counts['failures']} test cases failed"
    if (returncode == 5 and not counts["tests"]) or (
        returncode == 0 and not counts["failures"] and (not counts["tests"] or counts["skipped"])
    ):
        return "UNVERIFIED", f"{counts['tests']} cases reported, {counts['skipped']} skipped"
    if returncode == 0 and not counts["failures"]:
        return "PASS", f"{counts['tests']} test cases passed"
    return "CHECK_ERROR", f"Exit {returncode} is inconsistent with JUnit results"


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


def _v_failure_summary(tool: str, folder: Path, status: str, note: str, details=()) -> str:
    if status == "PASS":
        return ""
    snippets = [note] if note else []
    snippets.extend(details)
    try:
        if tool == "ruff" and (folder / "stdout.log").is_file():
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
            with p.open("rb") as log:
                log.seek(max(0, p.stat().st_size - 4096))
                txt = log.read(4096).decode("utf-8", errors="replace").strip()
            if txt:
                snippets.append(f"[{fname}]\n" + txt)
    return _v_truncate_text("\n".join(snippets))


def _v_stdout_result(path: Path, check: dict):
    """Match UTF-8 text in bounded chunks, including matches across read boundaries."""
    exact = check.get("expect_stdout_equals")
    missing = list(check.get("expect_stdout_contains", []))
    if exact is None and not missing:
        return None
    block = 65536
    with path.open(encoding="utf-8", errors="strict" if exact is not None else "replace") as stream:
        if exact is not None:
            expected = exact.replace("\r\n", "\n").replace("\r", "\n")
            for start in range(0, len(expected), block):
                part = expected[start:start + block]
                if stream.read(len(part)) != part:
                    return "FAIL", "Stdout does not equal the expected text"
            if stream.read(1):
                return "FAIL", "Stdout has unexpected trailing text"
            return None
        overlap = max(map(len, missing)) - 1
        tail = ""
        while missing and (chunk := stream.read(max(block, overlap))):
            window = tail + chunk
            missing = [s for s in missing if s not in window]
            tail = window[-overlap:] if overlap else ""
        if missing:
            return "FAIL", f"Stdout missing expected text: {missing[:3]}"
    return None


def _v_cmd_result(folder: Path, returncode: int, check: dict):
    expected_rc = check.get("expect_exit_code", 0)
    if returncode != expected_rc:
        return "FAIL", f"Command exited {returncode} (expected {expected_rc})"
    return _v_stdout_result(folder / "stdout.log", check) or ("PASS", f"Command exited {returncode} as expected")


def _v_tool_result(tool: str, folder: Path, returncode, check: dict | None = None, details=None):
    if returncode is None:
        return "CHECK_ERROR", "Tool launch or execution failed. See stderr.log"
    try:
        if tool == "ruff":
            return _v_ruff_result(folder / "stdout.log", returncode)
        if tool == "cmd":
            return _v_cmd_result(folder, returncode, check or {})
        return _v_junit_result(folder / "report.xml", returncode, details)
    except (OSError, ValueError, ElementTree.ParseError) as exc:
        return "CHECK_ERROR", f"Cannot read structured tool output: {exc}"


def _v_evidence_hashes(folder: Path) -> dict:
    return {name: sha_file(folder / name) for name in VERIFY_EVIDENCE_FILES if (folder / name).is_file()}


def _v_run_check(root: Path, check: dict, folder: Path, *, scratch: Path | None = None) -> dict:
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
    env = None
    if scratch is not None:
        env = dict(os.environ, TMPDIR=str(scratch), TMP=str(scratch), TEMP=str(scratch))
    with (folder / "stdout.log").open("wb") as stdout, (folder / "stderr.log").open("wb") as stderr:
        try:
            run = subprocess.run(
                command, cwd=root, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr, env=env,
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


def _run_group(root: Path, checks: list[dict], folder: Path) -> dict:
    """Run one independent tier with bounded concurrency and stable output order."""
    if len(checks) <= 1:
        return {c["id"]: _v_run_check(root, c, folder / c["id"]) for c in checks}
    with ThreadPoolExecutor(max_workers=min(4, len(checks))) as pool:
        jobs = {c["id"]: pool.submit(_v_run_check, root, c, folder / c["id"]) for c in checks}
        return {name: job.result() for name, job in jobs.items()}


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
        else:
            if record.get("reused"):
                folder = _v_below(root, record["reused_evidence_dir"])
                reused_from = record.get("reused_from")
            else:
                folder = _v_below(attempt, name)
            _v_require(
                {"stdout.log", "stderr.log"} <= record["evidence"].keys()
                and _v_evidence_hashes(folder) == record["evidence"],
                f"Evidence is missing or changed: {name}",
            )
            details = []
            status, note = _v_tool_result(check["tool"], folder, record["returncode"], check, details)
            folder_str = str(folder)
            failure_summary = _v_failure_summary(check["tool"], folder, status, note, details)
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
        "tool", "tier", "oracle_tier", "requirements", "basis", "inputs", "tests", "targets",
        "argv", "expect_exit_code", "expect_stdout_contains", "expect_stdout_equals", "timeout_seconds",
        "watch_paths", "heldout",
    )
    return {k: check.get(k) for k in keys if k in check}


def _candidate_map(round_name: str, candidate: dict) -> dict:
    """Remove just the round-specific prefix. Keep external and artifact files distinct."""
    base = Path("3_runs") / round_name / "artifact"
    tracked = {}
    for name, digest in candidate.items():
        path = Path(name)
        local = path.is_relative_to(base)
        tracked[local, path.relative_to(base) if local else path] = digest
    return tracked


def _reusable_watches(round_name: str, tracked: dict, changed: set[str]) -> set[Path]:
    """Build one path index per round. Only proven, unchanged dependencies are reusable."""
    known = set()
    for local, path in tracked:
        aliases = (path, Path("artifact") / path, Path("3_runs") / round_name / "artifact" / path) if local else (path,)
        for alias in aliases:
            known.add(alias)
            known.update(alias.parents)
    for name in changed:
        path = Path(name.replace("\\", "/"))
        known.discard(path)
        known.difference_update(path.parents)
        # Preserve the previous conservative invalidation for matching file suffixes.
        for i in range(1, len(path.parts)):
            known.discard(Path(*path.parts[i:]))
    return known


def _watch_is_covered(name: str, unchanged: set[Path]) -> bool:
    path = Path(name.replace("\\", "/"))
    return (not path.anchor and ".." not in path.parts and not any(ch in name for ch in "*?[")
            and path in unchanged)


def _indexed_attempt(rdir: Path, *, allow_legacy: bool = True) -> Path | None:
    """Use the receipt selected by the atomic index write, not directory timestamps."""
    evidence = rdir / "evidence"
    index = evidence / "index.md"
    if index.is_file():
        with index.open(encoding="utf-8") as stream:
            fields = parse_fields("".join(line for _, line in zip(range(6), stream)))
        name = fields.get("machine_run")
        if name is not None:
            _v_require(re.fullmatch(r"run-[a-z0-9_]+", name), "Invalid machine_run in evidence index")
            attempt = _v_below(evidence.resolve(), name)
            _v_require(sha_file(attempt / "receipt.json") == fields.get("machine_receipt_sha"),
                       "Machine receipt has changed since verification")
            return attempt
    # Older rounds predate the machine_run header.
    if not allow_legacy:
        return None
    return max((p for p in evidence.glob("run-*") if (p / "receipt.json").is_file()),
               key=lambda p: (p / "receipt.json").stat().st_mtime_ns, default=None)


def _reuse_scope(root: Path, rdir: Path, plan: dict) -> str | None:
    """Supplement explicit watches with a bounded snapshot of local, undeclared inputs."""
    if not any(c["watch_paths"] and not c["fresh"] for c in plan["checks"]):
        return None
    pending = [root]
    files = []
    total = visited = 0
    try:
        while pending:
            directory = pending.pop()
            for path in directory.iterdir():
                if directory == root and path.name in (".git", "3_runs", "4_review", "5_release"):
                    continue
                rel = path.relative_to(root).as_posix()
                if rel in ("1_input/intent_ack.json", "2_tools/.harness.lock") or path.name == "__pycache__":
                    continue
                visited += 1
                stat = path.lstat()
                if visited > 2048 or path.is_symlink() or getattr(stat, "st_file_attributes", 0) & 0x400:
                    return None
                if path.is_dir():
                    pending.append(path)
                    continue
                total += stat.st_size
                if not path.is_file() or total > 64 * 1024 * 1024:
                    return None
                files.append((rel, sha_file(path)))
        context = [sys.version, sys.executable, os.name, make_identity(root, rdir)["artifact_sha"], sorted(files)]
        return sha_text(json.dumps(context, ensure_ascii=True))
    except (OSError, ValueError, HarnessError):
        return None


def _find_parent_reuse_pool(root: Path, round_dir: Path, plan: dict, state: dict, candidate: dict, scope) -> dict:
    if scope is None:
        return {}
    eligible = [c for c in plan["checks"] if c.get("watch_paths") and not c.get("fresh")]
    if not eligible:
        return {}
    meta = parse_fields(read_text(round_dir / "meta.md")) if (round_dir / "meta.md").is_file() else {}
    p_name = meta.get("parent_round", "NONE")
    if not re.fullmatch(r"round_\d{3,}", p_name):
        return {}
    parent_dir = (root / "3_runs" / p_name).resolve()
    if not parent_dir.is_dir() or not (parent_dir / "verification.json").is_file() or not (parent_dir / "check.md").is_file():
        return {}
    parent_check = parse_fields(read_text(parent_dir / "check.md"))
    if parent_check.get("结论") not in ("PASS", "FAIL"):
        return {}
    try:
        p_attempt = _indexed_attempt(parent_dir)
        if p_attempt is None:
            return {}
        p_plan, _, p_identity = _v_load_plan(root, parent_dir)
        p_receipt = read_json(p_attempt / "receipt.json")
        if p_receipt.get("reuse_scope") != scope:
            return {}
        if not isinstance(p_receipt["candidate"], dict) or set(p_receipt["candidate"]) != set(p_plan["candidate_files"]):
            return {}
        frozen = p_receipt["frozen"]
        if (frozen != read_json(parent_dir / "verification.lock.json")
                or any(frozen[key] != value for key, value in p_identity.items())
                or any(frozen[k] != state[k] for k in ("verifier", "verification_inputs", "input"))):
            return {}
        parent = make_identity(root, parent_dir)
        if (parent_check.get("artifact_sha") != parent["artifact_sha"]
                or parent_check.get("index_sha", parent["index_sha"]) != parent["index_sha"]):
            return {}
    except (HarnessError, OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}

    tracked = _candidate_map(round_dir.name, candidate)
    previous = _candidate_map(parent_dir.name, p_receipt["candidate"])
    if tracked != previous:
        return {}
    unchanged = _reusable_watches(round_dir.name, tracked, set())
    p_checks = {c["id"]: c for c in p_plan.get("checks", [])}
    reusable = {}
    for check in eligible:
        cid = check["id"]
        pc = p_checks.get(cid)
        prec = (p_receipt.get("checks") or {}).get(cid)
        if not pc or pc.get("fresh") or not prec or prec.get("skipped"):
            continue
        if _v_check_sig(check) != _v_check_sig(pc):
            continue
        if plan["requirements"] != p_plan["requirements"] or plan.get("controls") != p_plan.get("controls"):
            continue
        if not all(_watch_is_covered(wp, unchanged) for wp in check["watch_paths"]):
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


def lookup_ancestor_evidence(root: Path, rdir: Path, key: str) -> dict:
    """An explicit key cannot bypass the same input and dependency rules as automatic reuse."""
    miss = {"reused": False, "reason": "未找到符合当前需求、依赖和验证计划的祖先证据"}
    try:
        plan, _, state = _read_plan_state(root, rdir)
        candidate = _v_fingerprint(root, plan["candidate_files"])
        pool = _find_parent_reuse_pool(root, rdir, plan, state, candidate, _reuse_scope(root, rdir, plan))
        if not pool:
            return miss
        parent = root / "3_runs" / parse_fields(read_text(rdir / "meta.md"))["parent_round"]
        evidence = verify_evidence_index(root, parent)
        if not evidence["ok"]:
            return miss
        for check in plan["checks"]:
            cid = check["id"]
            if cid not in pool:
                continue
            ids = {f"MV-{cid}-{rid}" for rid in check["requirements"]}
            for entry in evidence["entries"]:
                if entry["id"] in ids and entry.get("evidence_key") == key and entry.get("outcome") == "passed":
                    return {
                        "reused": True, "origin_round": pool[cid]["reused_from"], "origin_id": entry["id"],
                        "origin_output": entry["output"], "output_sha256": entry["output_sha256"],
                        "oracle_tier": entry["oracle_tier"], "evidence_key": key,
                    }
    except (OSError, ValueError, AttributeError, TypeError, KeyError, HarnessError):
        return miss
    return miss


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
    dependencies = {
        name: (_v_below(root, name).relative_to(root).as_posix(), digest)
        for name, digest in {**candidate, **state["verification_inputs"]}.items()
    }
    new_blocks = []
    for check in plan["checks"]:
        cid = check["id"]
        rec = receipt["checks"][cid]
        res = summary["checks"][cid]
        if res["status"] == "SKIPPED_SHORT_CIRCUIT":
            continue
        dep_names = set(candidate.keys()) | set(check.get("inputs", [])) | set(check.get("tests", []))
        deps = dict(dependencies[name] for name in dep_names)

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

        # Keep argument boundaries and multiline commands on a single Markdown field.
        cmd_str = json.dumps(rec.get("command") or [cid], ensure_ascii=True).replace("`", r"\u0060")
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

    header = (
        "# Evidence Index\n\n"
        f"machine_run：{attempt_dir.name}\n"
        f"machine_receipt_sha：{sha_file(attempt_dir / 'receipt.json')}\n"
        "> Auto-synced by harness verify + manual entries preserved.\n"
    )
    all_blocks = preserved_blocks + new_blocks
    body = header + ("\n" + "\n\n".join(all_blocks) + "\n" if all_blocks else "\n")
    write_atomic(index_path, body)


def run_verify_action(root: Path, rdir: Path, action: str, attempt: str | None = None, fail_fast: bool = True,
                      *, check_key: str | None = None) -> dict:
    try:
        root = root.resolve()
        round_dir = rdir.resolve()
        plan, frozen, state = _read_plan_state(root, round_dir, freezing=action == "freeze")
        anchor = round_dir / "verification.lock.json"
        if action == "freeze":
            _v_require(not anchor.exists(), "verification.lock.json already exists")
            write_json_atomic(anchor, state)
            return {"verdict": "FROZEN", "lock": str(anchor)}
        candidate = _v_fingerprint(root, plan["candidate_files"])
        if action == "run":
            evidence = round_dir / "evidence"
            evidence.mkdir(parents=True, exist_ok=True)
            attempt_dir = Path(tempfile.mkdtemp(prefix="run-", dir=evidence))
            scope = _reuse_scope(root, round_dir, plan)
            reusable = _find_parent_reuse_pool(root, round_dir, plan, state, candidate, scope)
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

                records.update(_run_group(root, to_run, attempt_dir))

                if fail_fast and rank < max(tier_groups):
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
            if scope is not None and scope != _reuse_scope(root, round_dir, plan):
                _v_require(not reusable, "Workspace inputs changed during evidence reuse")
                scope = None
            receipt = {
                "check_key": check_key,
                "reuse_scope": scope,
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
            if check_key is not None:
                _v_require(receipt.get("check_key") == check_key, "验证记录不属于本次派工与锁定判据")
            if receipt.get("reuse_scope") is not None:
                _v_require(receipt["reuse_scope"] == _reuse_scope(root, round_dir, plan),
                           "Workspace inputs changed since verification")
            _v_require(
                receipt["frozen"] == state and receipt["candidate"] == candidate,
                "Receipt does not match the current frozen plan and candidate",
            )
            return _v_summarize(root, plan, attempt_dir, receipt)
        raise ValueError(f"Unknown verify action: {action}")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return {"verdict": "INVALID", "error": str(exc)}


def latest_verify_summary(root: Path, rdir: Path, *, check_key: str | None = None) -> dict | None:
    if not (rdir / "verification.lock.json").is_file():
        return None
    try:
        attempt = _indexed_attempt(rdir, allow_legacy=check_key is None)
    except (OSError, ValueError) as exc:
        return {"verdict": "INVALID", "error": str(exc)}
    if attempt is None:
        return {"verdict": "UNVERIFIED", "error": "verification.lock.json exists but no verify run receipt found"}
    return run_verify_action(root, rdir, "inspect", attempt=attempt.name, check_key=check_key)
