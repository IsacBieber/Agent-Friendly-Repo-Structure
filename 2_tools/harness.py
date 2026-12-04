#!/usr/bin/env python3
"""Harness deterministic engine (4 internal commands for Agents: status / check / review / decide).

Humans interact only in chat via `/workcheck`; Agents call this script for all
deterministic hashing, sealing, tiered verification, review rendering, and
two-phase atomic release. Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from xml.etree import ElementTree

PROTOCOL = "2.2.2"
CHECK_FINAL_KINDS = {"PASS", "BLOCKED_CHECK", "BLOCKED_STALL"}
FINAL_KINDS = CHECK_FINAL_KINDS | {"BLOCKED_GATE"}
REVIEW_KINDS = FINAL_KINDS | {"PROTOCOL_FROZEN"}
CHECK_VERDICTS = {"PASS", "FAIL", "BLOCKED"}

VERIFY_TOOLS = {"pytest", "junit", "ruff"}
VERIFY_EVIDENCE_FILES = ("stdout.log", "stderr.log", "report.xml")
TIER_RANK = {"T0_static": 0, "T1_unit": 1, "T2_integration": 2, "T3_semantic": 3}
ORACLE_TIERS = ("O3_INDEPENDENT", "O2_PROPERTY_MUTATION", "O1_STRUCTURE", "O0_SELF_CLAIM")


class HarnessError(Exception):
    def __init__(self, code: int, message: str, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


def sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha_text(text: str) -> str:
    return sha_bytes(text.encode("utf-8"))


def sha_file(path: Path) -> str:
    return sha_bytes(path.read_bytes())


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json_atomic(path: Path, value) -> None:
    write_atomic(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


@contextmanager
def locked(lock_path: Path):
    """Cross-platform advisory file lock for raw/decide/release serialization."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+b") as stream:
        if os.name == "nt":
            import msvcrt

            stream.seek(0, os.SEEK_END)
            if stream.tell() == 0:
                stream.write(b"\x00")
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def parse_fields(text: str) -> dict:
    fields = {}
    for line in text.splitlines():
        m = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*|[\u4e00-\u9fa5]+)\s*[:：]\s*(.*?)\s*$", line)
        if m:
            fields.setdefault(m.group(1), m.group(2))
    return fields


def must(cond, code: int, msg: str, details=None) -> None:
    if not cond:
        raise HarnessError(code, msg, details)


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_agent(rdir: Path, name: str) -> str:
    path = rdir / "evidence" / name
    return read_text(path).strip() if path.is_file() else "NONE"


def record_agent(rdir: Path, name: str, agent: str) -> None:
    cleaned = agent.strip()
    must(cleaned not in ("", "main", "human"), 91, "独立角色身份不能为 main/human 或空")
    path = rdir / "evidence" / name
    previous = read_text(path).strip() if path.is_file() else "NONE"
    must(previous in ("NONE", cleaned), 92, f"身份冲突：{name} 已是 {previous}，不能改为 {cleaned}")
    write_atomic(path, cleaned + "\n")


def round_dirs(root: Path):
    base = root / "3_runs"
    if not base.is_dir():
        return []
    return sorted([p for p in base.iterdir() if p.is_dir() and re.fullmatch(r"round_\d{3,}", p.name)])


def raw_inputs(raw_path: Path):
    data = raw_path.read_bytes()
    must(b"\r" not in data, 21, "raw.md 含 CRLF；协议要求 UTF-8 + LF")
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HarnessError(21, "raw.md 不是合法 UTF-8", {"error": str(exc)})
    heads = list(re.finditer(rb"^## Input ([0-9]{3,})\n", data, re.M))
    sections = []
    for i, m in enumerate(heads):
        num = m.group(1).decode("ascii")
        start = m.start()
        end = heads[i + 1].start() if i + 1 < len(heads) else len(data)
        sections.append((num, start, end))
    return data, sections


def raw_prefix(root: Path, cursor: str) -> dict:
    raw_path = root / "1_input" / "raw.md"
    data, sections = raw_inputs(raw_path)
    nums = [s[0] for s in sections]
    num_ints = [int(n) for n in nums]
    must(num_ints == sorted(num_ints) and len(num_ints) == len(set(num_ints)),
         22, "raw.md Input 编号重复或乱序", {"inputs": nums})
    cur = "000" if cursor in ("000", "Input 000") else cursor.replace("Input ", "")
    must(cur == "000" or cur in nums, 23, "游标 Input 不存在于 raw.md", {"cursor": cursor, "inputs": nums})
    if cur == "000":
        return {"cursor": "Input 000", "start": 0, "end": 0, "sha256": sha_bytes(b"")}
    idx = nums.index(cur)
    end = sections[idx][2]
    return {"cursor": f"Input {cur}", "start": 0, "end": end, "sha256": sha_bytes(data[:end])}


def artifact_manifest(artifact: Path, mode_sensitive: bool = False) -> tuple[str, str]:
    entries = []
    if artifact.is_dir():
        for p in artifact.rglob("*"):
            r = p.relative_to(artifact).as_posix()
            if p.is_symlink():
                entries.append((r.encode("utf-8"), f"link  {os.readlink(p)}  {r}"))
            elif p.is_file():
                entries.append((r.encode("utf-8"), f"{sha_file(p)}  {p.stat().st_size}  {r}"))
                if mode_sensitive:
                    entries.append(((r + "#mode").encode("utf-8"), f"mode  {oct(p.stat().st_mode & 0o777)[2:]}  {r}"))
    entries.sort(key=lambda x: x[0])
    text = "".join(line + "\n" for _, line in entries)
    return sha_bytes(text.encode("utf-8")), text


def _artifact_file_map(artifact: Path) -> dict:
    files = {}
    if artifact.is_dir():
        for p in artifact.rglob("*"):
            r = p.relative_to(artifact).as_posix()
            if p.is_symlink():
                files[r] = f"link:{os.readlink(p)}"
            elif p.is_file():
                files[r] = sha_file(p)
    return files


def diff_round_artifacts(rdir: Path, parent_dir: Path | None) -> dict:
    cur = _artifact_file_map(rdir / "artifact")
    prev = _artifact_file_map(parent_dir / "artifact") if parent_dir and parent_dir.is_dir() else {}
    return {
        "added": sorted(k for k in cur if k not in prev),
        "modified": sorted(k for k in cur if k in prev and cur[k] != prev[k]),
        "deleted": sorted(k for k in prev if k not in cur),
    }


def make_identity(root: Path, rdir: Path) -> dict:
    meta = parse_fields(read_text(rdir / "meta.md"))
    must(meta.get("round_id") == rdir.name, 30, "meta.round_id 与目录不一致")
    mode_sensitive = str(meta.get("mode_sensitive", "")).strip().lower() in ("true", "yes", "1")
    input_sha = sha_file(rdir / "input.md") if (rdir / "input.md").is_file() else "NONE"
    assignment_sha = sha_file(rdir / "assignment.md") if (rdir / "assignment.md").is_file() else "NONE"
    gate_sha = meta.get("gate_sha", "NONE")
    if gate_sha and gate_sha != "NONE" and (rdir / "gate.md").is_file():
        actual = sha_file(rdir / "gate.md")
        if meta.get("gate_ref") not in (None, "NONE") and not meta.get("gate_ref", "").startswith("reused"):
            gate_sha = actual
    artifact_sha, _ = (
        artifact_manifest(rdir / "artifact", mode_sensitive=mode_sensitive)
        if (rdir / "artifact").is_dir()
        else ("NONE", "")
    )
    check_sha = sha_file(rdir / "check.md") if (rdir / "check.md").is_file() else "NONE"
    index_sha = sha_file(rdir / "evidence" / "index.md") if (rdir / "evidence" / "index.md").is_file() else "NONE"
    candidate = sha_text("|".join([PROTOCOL, rdir.name, input_sha, assignment_sha, gate_sha, artifact_sha]))
    return {
        "protocol_version": PROTOCOL,
        "round_id": rdir.name,
        "round_dir": rdir,
        "meta": meta,
        "mode_sensitive": mode_sensitive,
        "input_sha": input_sha,
        "assignment_sha": assignment_sha,
        "gate_sha": gate_sha,
        "artifact_sha": artifact_sha,
        "check_sha": check_sha,
        "index_sha": index_sha,
        "candidate_id": candidate,
    }


def final_review_id(kind: str, candidate: str, check_sha: str, index_sha: str) -> str:
    return sha_text("|".join(["final", kind, candidate, check_sha, index_sha]))


def gate_block_review_id(round_id: str, input_sha: str, gate_sha: str) -> str:
    return sha_text("|".join(["gate_block", round_id, input_sha, gate_sha]))


def strip_html_comments(text: str) -> str:
    return re.sub(r"<!--.*?-->", "", text, flags=re.S)


def processed_requirements(text: str) -> dict:
    clean = strip_html_comments(text)
    req = {}
    for line in clean.splitlines():
        m = re.search(r"\[(R\d+)\]\[(ACTIVE|SUPERSEDED[^\]]*)\]\s*(.*)", line)
        if m:
            req[m.group(1)] = {
                "status": "ACTIVE" if m.group(2) == "ACTIVE" else "SUPERSEDED",
                "text": m.group(3).strip(),
                "line": line.strip(),
            }
    return req


def extract_unresolved_u(text: str) -> list[str]:
    clean = strip_html_comments(text)
    items = []
    for line in clean.splitlines():
        m = re.search(r"\[(U\d+)\]\[(BLOCKING|NON_BLOCKING)\]\s*(.*)", line)
        if m:
            items.append(f"[{m.group(1)}][{m.group(2)}] {m.group(3).strip()}")
    return items


def extract_failure_keys(check_text: str) -> set[str]:
    keys = set()
    for line in check_text.splitlines():
        m = re.match(r"^\s*(?:-\s*)?(?:failure_key|失败\s*key)\s*[:：]\s*(.+?)\s*$", line, re.I)
        if m:
            raw = m.group(1).strip()
            if raw.lower() not in ("", "none", "无", "n/a"):
                for part in re.split(r"[,，;；]+", raw):
                    cleaned = part.strip().strip("`")
                    if cleaned and cleaned.lower() not in ("none", "无"):
                        keys.add(cleaned)
    return keys


def extract_reject_feedback(decision_text: str) -> str:
    m = re.search(r"(?m)^##\s*反馈\s*$", decision_text)
    if m:
        cleaned = decision_text[m.end():].strip()
        if cleaned and cleaned not in ("无", "无。"):
            return cleaned
    single = parse_fields(decision_text).get("反馈", "").strip()
    if single and single not in ("无", "无。"):
        return single
    return ""


def evidence_key(requirement_id: str, requirement_sha: str, verifier: str, verifier_sha: str,
                 command: str, deps: dict, tool_sha: str, env: str, seed: str) -> str:
    dep_text = ",".join(f"{k}:{deps[k]}" for k in sorted(deps))
    return sha_text("|".join([requirement_id, requirement_sha, verifier, verifier_sha,
                              command, dep_text, tool_sha, env, seed]))


def parse_evidence_index(index_path: Path) -> list[dict]:
    if not index_path.is_file():
        return []
    content = read_text(index_path)
    blocks = re.split(r"^### ", content, flags=re.M)[1:]
    entries = []
    for b in blocks:
        lines = b.splitlines()
        eid = lines[0].strip()
        f = {}
        deps = {}
        in_deps = False
        for line in lines[1:]:
            if line.strip() == "- dependencies：":
                in_deps = True
                continue
            if in_deps and line.startswith("  - "):
                k, _, v = line[4:].partition("：")
                if k.strip() != "NONE" and v.strip():
                    deps[k.strip()] = v.strip()
                continue
            m = re.match(r"^-\s*([A-Za-z_][A-Za-z0-9_]*)：\s*(.*)$", line)
            if m:
                f[m.group(1)] = m.group(2).strip()
                in_deps = False
        f["id"] = eid
        f["dependencies"] = deps
        entries.append(f)
    return entries


def verify_evidence_index(root: Path, rdir: Path) -> dict:
    index_path = rdir / "evidence" / "index.md"
    if not index_path.is_file():
        return {"checked": 0, "ok": True, "errors": [], "index_sha": "NONE", "entries": []}
    entries = parse_evidence_index(index_path)
    errors = []
    input_text = read_text(rdir / "input.md") if (rdir / "input.md").is_file() else ""
    for f in entries:
        eid = f["id"]
        deps = f["dependencies"]
        out_path = f.get("output")
        if out_path and out_path != "NONE":
            p = (root / out_path).resolve()
            if not p.is_file():
                errors.append(f"{eid}: 输出文件缺失")
            elif sha_file(p) != f.get("output_sha256"):
                errors.append(f"{eid}: 输出哈希不符")
        for dep, expected in deps.items():
            p = root / dep
            if not p.is_file():
                errors.append(f"{eid}: 依赖缺失 {dep}")
            elif sha_file(p) != expected:
                errors.append(f"{eid}: 依赖变化 {dep}")
        if f.get("requirement_id") and f.get("requirement_sha") and input_text:
            req_line = ""
            for line in strip_html_comments(input_text).splitlines():
                if f"[{f['requirement_id']}]" in line:
                    req_line = line.strip()
                    break
            if req_line and sha_text(req_line) != f["requirement_sha"]:
                errors.append(f"{eid}: 要求文本已变化")
        key = evidence_key(
            f.get("requirement_id", ""),
            f.get("requirement_sha", ""),
            f.get("verifier", ""),
            f.get("verifier_sha", ""),
            f.get("command", "").strip("`"),
            deps,
            f.get("tool_sha256", "NONE"),
            f.get("env", ""),
            f.get("seed", ""),
        )
        if f.get("evidence_key") != key:
            errors.append(f"{eid}: evidence_key 不匹配")
    return {
        "checked": len(entries),
        "ok": not errors,
        "errors": errors,
        "index_sha": sha_file(index_path),
        "entries": entries,
    }


def lookup_ancestor_evidence(root: Path, rdir: Path, key: str) -> dict:
    meta = parse_fields(read_text(rdir / "meta.md")) if (rdir / "meta.md").is_file() else {}
    cur_name = meta.get("parent_round", "NONE")
    visited = set()
    while cur_name not in ("NONE", "") and cur_name not in visited:
        visited.add(cur_name)
        anc_dir = root / "3_runs" / cur_name
        if not anc_dir.is_dir():
            break
        c_path = anc_dir / "check.md"
        anc_meta = parse_fields(read_text(anc_dir / "meta.md")) if (anc_dir / "meta.md").is_file() else {}
        verdict = parse_fields(read_text(c_path)).get("结论") if c_path.is_file() else None
        if verdict in ("PASS", "FAIL") and (anc_dir / "evidence" / "index.md").is_file():
            for f in parse_evidence_index(anc_dir / "evidence" / "index.md"):
                if f.get("evidence_key") != key or f.get("outcome") != "passed":
                    continue
                out_p = root / f.get("output", "")
                if not out_p.is_file() or sha_file(out_p) != f.get("output_sha256"):
                    continue
                deps_ok = all((root / dp).is_file() and sha_file(root / dp) == dsha for dp, dsha in f["dependencies"].items())
                if not deps_ok:
                    continue
                return {
                    "reused": True,
                    "origin_round": cur_name,
                    "origin_id": f["id"],
                    "origin_output": f.get("output"),
                    "output_sha256": f.get("output_sha256"),
                    "oracle_tier": f.get("oracle_tier", "O3_INDEPENDENT"),
                    "evidence_key": key,
                }
        cur_name = anc_meta.get("parent_round", "NONE")
    return {"reused": False, "reason": "祖先轮次未命中可验证的 evidence_key"}


def check_assignment_admit(root: Path, rdir: Path) -> dict:
    meta = parse_fields(read_text(rdir / "meta.md"))
    assignment_path = rdir / "assignment.md"
    if not assignment_path.is_file():
        return {"ok": False, "errors": ["缺少 assignment.md"]}
    text = read_text(assignment_path)
    fields = parse_fields(text)
    errors = []
    for key in ("input_revision", "input_sha"):
        if key not in fields:
            errors.append(f"缺字段：{key}")
    for heading in ("本轮目标", "必须完成", "相关 ACTIVE Requirements"):
        if not re.search(rf"(?m)^#{{1,6}}\s*{re.escape(heading)}", text):
            errors.append(f"缺小节：{heading}")
    input_sha = sha_file(rdir / "input.md") if (rdir / "input.md").is_file() else "NONE"
    if fields.get("input_sha") not in (None, input_sha):
        errors.append("assignment.input_sha 与 input.md 不一致")
    if meta.get("input_sha") not in (None, input_sha):
        errors.append("meta.input_sha 与 input.md 不一致")
    proc_path = root / "1_input" / "processed.md"
    proc = processed_requirements(read_text(proc_path)) if proc_path.is_file() else {}
    active = {rid for rid, v in proc.items() if v["status"] == "ACTIVE"}
    listed = set(re.findall(r"\bR\d+\b", strip_html_comments(text)))
    missing = sorted(active - listed)
    if missing:
        errors.append("未覆盖 ACTIVE R：" + ", ".join(missing))
    if meta.get("assignment_sha") not in (None, "NONE") and meta.get("assignment_sha") != sha_file(assignment_path):
        errors.append("assignment_sha 与 meta 冻结锚点不一致")
    return {"ok": not errors, "errors": errors}


# ---------------------------------------------------------------------------
# Integrated verify engine (Smith's Rule funnel + O0~O3 Oracle tiering)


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
            frozen.update(_v_strings(check.get("tests"), f"{name}.tests"))
        elif tool == "ruff":
            targets = _v_strings(check.get("targets"), f"{name}.targets")
            _v_require(all(item in candidate and Path(item).suffix in (".py", ".pyi") for item in targets),
                       f"{name}.targets must be Python candidate files")
        else:
            argv = _v_strings(check.get("argv"), f"{name}.argv")
            _v_require("{report}" not in argv[0] and sum(arg.count("{report}") for arg in argv) == 1,
                       f"{name}.argv must use {{report}} once in the arguments")
        check["tier"] = tier
        check["oracle_tier"] = oracle_tier
        check["est_cost_ms"] = float(est_cost_ms)
        check["fail_rate"] = float(fail_rate)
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
    read_identity = {"input": sha_bytes(input_bytes), "plan": sha_bytes(plan_bytes)}
    return plan, sorted(frozen), read_identity


def _v_fingerprint(root: Path, names: list[str]) -> dict:
    return {name: sha_file(_v_below(root, name)) for name in sorted(set(names))}


def _v_frozen_state(root: Path, round_dir: Path, frozen: list[str]) -> dict:
    return {
        "input": sha_file(round_dir / "input.md"),
        "plan": sha_file(round_dir / "verification.json"),
        "verifier": sha_file(Path(__file__)),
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


def _v_tool_result(tool: str, folder: Path, returncode):
    if returncode is None:
        return "CHECK_ERROR", "Tool launch or execution failed. See stderr.log"
    try:
        if tool == "ruff":
            return _v_ruff_result(folder / "stdout.log", returncode)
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


def _v_summarize(plan: dict, attempt: Path, receipt: dict) -> dict:
    by_requirement = {item: [] for item in plan["requirements"]}
    results = {}
    for check in plan["checks"]:
        name = check["id"]
        record = receipt["checks"][name]
        if record.get("skipped"):
            status = "SKIPPED_SHORT_CIRCUIT"
            note = record.get("reason", "Short-circuited after earlier tier FAIL")
            folder_str = ""
        else:
            folder = _v_below(attempt, name)
            _v_require(
                {"stdout.log", "stderr.log"} <= record["evidence"].keys()
                and _v_evidence_hashes(folder) == record["evidence"],
                f"Evidence is missing or changed: {name}",
            )
            status, note = _v_tool_result(check["tool"], folder, record["returncode"])
            folder_str = str(folder)
        results[name] = {
            "status": status,
            "note": note,
            "tier": check["tier"],
            "oracle_tier": check["oracle_tier"],
            "seconds": record.get("elapsed_seconds", 0.0),
            "evidence": folder_str,
        }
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
            ordered = sorted(
                plan["checks"],
                key=lambda c: (TIER_RANK[c["tier"]], -(c["fail_rate"] / c["est_cost_ms"]), c["id"]),
            )
            records = {}
            failed_tier = None
            for check in ordered:
                rank = TIER_RANK[check["tier"]]
                if fail_fast and failed_tier is not None and rank > failed_tier:
                    records[check["id"]] = {
                        "skipped": True,
                        "reason": f"Short-circuited after business FAIL in tier rank {failed_tier}",
                        "elapsed_seconds": 0.0,
                        "evidence": {},
                    }
                    continue
                rec = _v_run_check(root, check, attempt_dir / check["id"])
                records[check["id"]] = rec
                if fail_fast and not rec["skipped"]:
                    st, _ = _v_tool_result(check["tool"], attempt_dir / check["id"], rec["returncode"])
                    if st == "FAIL":
                        failed_tier = rank if failed_tier is None else min(failed_tier, rank)
            _v_require(state == _v_frozen_state(root, round_dir, frozen), "Frozen files changed during verification")
            _v_require(candidate == _v_fingerprint(root, plan["candidate_files"]), "Candidate changed during verification")
            receipt = {
                "frozen": state,
                "candidate": candidate,
                "execution_order": [c["id"] for c in ordered],
                "checks": records,
            }
            write_json_atomic(attempt_dir / "receipt.json", receipt)
            return _v_summarize(plan, attempt_dir, receipt)

        if action == "inspect":
            _v_require(isinstance(attempt, str) and re.fullmatch(r"run-[a-z0-9_]+", attempt), "Invalid attempt name")
            attempt_dir = _v_below(round_dir, f"evidence/{attempt}")
            receipt = read_json(attempt_dir / "receipt.json")
            _v_require(
                receipt["frozen"] == state and receipt["candidate"] == candidate,
                "Receipt does not match the current frozen plan and candidate",
            )
            return _v_summarize(plan, attempt_dir, receipt)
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


# ---------------------------------------------------------------------------
# 4 internal Agent commands: status / check / review / decide


def cmd_status(args) -> dict:
    root = Path(args.root).resolve()
    rounds = round_dirs(root)
    raw_path = root / "1_input" / "raw.md"
    proc_path = root / "1_input" / "processed.md"
    out = {"root": str(root), "protocol_version": PROTOCOL, "rounds": [r.name for r in rounds], "anomalies": []}
    cursor = "000"
    max_rework = 3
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
        out.update(stage="NO_ROUND", next_action="create_round")
        return out

    latest = rounds[-1]
    ident = make_identity(root, latest)
    out["latest_round"] = latest.name
    meta = ident["meta"]
    out["input_revision"] = meta.get("input_revision")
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
            out.update(stage="GATE", next_action="run_gate")
            return out
        out["gate_reused_from"] = ref

    if gate_verdict == "PROTOCOL_BLOCKED":
        out.update(stage="BLOCKED_GATE", next_action="review_blocked_gate")
        return out

    if meta.get("assignment_sha") and meta.get("assignment_sha") != "NONE":
        if ident["assignment_sha"] != meta["assignment_sha"]:
            out["anomalies"].append("assignment_sha 与 meta 冻结锚点不一致")
            out.update(stage="PROTOCOL_ANOMALY", next_action="freeze_fix")
            return out

    work = latest / "work.md"
    check = latest / "check.md"
    if not work.is_file():
        fail_count = 0
        fail_key_chain = []
        parent_name = meta.get("parent_round", "NONE")
        cur_round = (root / "3_runs" / parent_name) if parent_name not in ("NONE", "") else None
        while cur_round is not None and cur_round.is_dir():
            c_meta = parse_fields(read_text(cur_round / "meta.md")) if (cur_round / "meta.md").is_file() else {}
            c_input_sha = sha_file(cur_round / "input.md") if (cur_round / "input.md").is_file() else "NONE"
            if c_input_sha != ident["input_sha"]:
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

        out["consecutive_fail_rounds"] = fail_count
        stall_reason = None
        if fail_count >= max_rework:
            stall_reason = "max_rework"
        elif len(fail_key_chain) >= 2 and fail_key_chain[0] and fail_key_chain[0] == fail_key_chain[1]:
            stall_reason = "fixed_point"
        elif len(fail_key_chain) >= 3 and fail_key_chain[0] and fail_key_chain[0] >= fail_key_chain[2]:
            stall_reason = "oscillation_2cycle"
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
        if not (latest / "evidence" / "dispatch_check.json").is_file():
            out["anomalies"].append("尚未派发 Check 子代理")
            out.update(stage="CHECK", next_action="dispatch_check")
            return out
        out.update(stage="CHECK", next_action="run_check")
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
        out.update(stage="REWORK", next_action="create_round")
    elif verdict == "PASS":
        out.update(stage="REVIEW", next_action="generate_review")
    else:
        out.update(stage="BLOCKED", next_action="generate_blocked_review")
    return out


def read_dispatch(rdir: Path, role: str) -> dict:
    path = rdir / "evidence" / ("dispatch_%s.json" % role)
    if not path.is_file():
        return {}
    try:
        return json.loads(read_text(path))
    except json.JSONDecodeError:
        return {}


def cmd_dispatch(args) -> dict:
    root = Path(args.root).resolve()
    rdir = root / "3_runs" / args.round
    must(rdir.is_dir(), 40, "Round 不存在", {"round": args.round})
    role = args.role
    token = uuid.uuid4().hex[:6]
    agent = "%s-%s-%s" % (role, args.round, token)
    dispatch_id = sha_text("|".join([role, args.round, agent, utc_now()]))[:32]
    if role == "check":
        work_dispatch = read_dispatch(rdir, "work")
        must(bool(work_dispatch), 93, "必须先派发 Work 子代理（dispatch --role work）")
        must(work_dispatch.get("agent") != agent, 92, "Work 与 Check 不能是同一身份")
    harness = "python 2_tools/harness.py --root %s" % root
    if role == "work":
        prompt = (
            "你是 Work 子代理（agent=%s，dispatch_id=%s）。\n"
            "只改 3_runs/%s/artifact/；不要跑 check，不要写 check.md / REVIEW.md。\n"
            "先读 1_input/input.md、assignment.md、材料；完成后写 3_runs/%s/work.md，"
            "必须包含一行 `work_agent: %s`，以及完成情况/实际修改/自测/未解决事项/追溯说明。\n"
            "完成后回报 artifact 路径与修改摘要。"
            % (agent, dispatch_id, args.round, args.round, agent)
        )
    else:
        work_dispatch = read_dispatch(rdir, "work")
        prompt = (
            "你是 Check 子代理（agent=%s，dispatch_id=%s），与 Work 身份不同（work=%s）。\n"
            "不要读 work.md 的自述当证据；只读 input.md、assignment.md、当前 artifact、2_tools/。\n"
            "自己定义验证项并运行：%s check --round %s --work-agent %s --check-agent %s "
            "--work-dispatch %s --check-dispatch %s\n"
            "根据真实证据独立判 PASS/FAIL/BLOCKED；不改 artifact，不写 REVIEW.md / decision.md。"
            % (agent, dispatch_id, work_dispatch.get("agent"), harness, args.round,
               work_dispatch.get("agent"), agent, work_dispatch.get("dispatch_id"), dispatch_id)
        )
    record = {
        "role": role,
        "round": args.round,
        "agent": agent,
        "dispatch_id": dispatch_id,
        "created_at": utc_now(),
        "prompt": prompt,
    }
    write_atomic(rdir / "evidence" / ("dispatch_%s.json" % role),
                 json.dumps(record, ensure_ascii=False, indent=2) + "\n")
    return {"ok": True, "role": role, "agent": agent, "dispatch_id": dispatch_id, "prompt": prompt}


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

    work_dispatch = read_dispatch(rdir, "work")
    check_dispatch = read_dispatch(rdir, "check")
    must(bool(work_dispatch), 93, "缺少 Work dispatch：先运行 dispatch --role work 并派发子代理")
    must(bool(check_dispatch), 93, "缺少 Check dispatch：先运行 dispatch --role check 并派发子代理")
    must(args.work_agent == work_dispatch.get("agent"), 93,
         "check 的 --work-agent 与 Work dispatch 不一致")
    must(args.check_agent == check_dispatch.get("agent"), 93,
         "check 的 --check-agent 与 Check dispatch 不一致")
    must(getattr(args, "work_dispatch", None) == work_dispatch.get("dispatch_id"), 93,
         "check 的 --work-dispatch 与 Work dispatch 不一致")
    must(getattr(args, "check_dispatch", None) == check_dispatch.get("dispatch_id"), 93,
         "check 的 --check-dispatch 与 Check dispatch 不一致")
    must(args.work_agent != args.check_agent, 92, "Work 与 Check 不能是同一身份")
    must((rdir / "work.md").is_file(), 93, "缺少 work.md：Work 子代理尚未提交")
    work_fields = parse_fields(read_text(rdir / "work.md"))
    must(work_fields.get("work_agent") == args.work_agent, 93,
         "work.md 的 work_agent 与 Work dispatch 不一致")
    if getattr(args, "work_agent", None):
        record_agent(rdir, "work_agent.txt", args.work_agent)
    if getattr(args, "check_agent", None):
        record_agent(rdir, "check_agent.txt", args.check_agent)

    admit = check_assignment_admit(root, rdir)
    artifact = rdir / "artifact"
    must(artifact.is_dir(), 50, "artifact 目录不存在")
    mode_sensitive = bool(getattr(args, "mode_sensitive", False)) or (
        str(parse_fields(read_text(rdir / "meta.md")).get("mode_sensitive", "")).lower() in ("true", "yes", "1")
        if (rdir / "meta.md").is_file()
        else False
    )
    sha, manifest = artifact_manifest(artifact, mode_sensitive=mode_sensitive)
    write_atomic(rdir / "evidence" / "artifact.manifest", manifest)
    work_path = rdir / "work.md"
    work_sha = parse_fields(read_text(work_path)).get("artifact_sha") if work_path.is_file() else "NONE"
    seal = {
        "artifact_sha": sha,
        "work_declared": work_sha,
        "sealed": work_sha in (None, "", "NONE", sha),
        "work_agent": read_agent(rdir, "work_agent.txt"),
        "check_agent": read_agent(rdir, "check_agent.txt"),
    }

    machine = None
    if (rdir / "verification.lock.json").is_file():
        fail_fast = not getattr(args, "no_fail_fast", False)
        machine = run_verify_action(root, rdir, "run", fail_fast=fail_fast)

    ev = verify_evidence_index(root, rdir)
    ok = admit["ok"] and seal["sealed"] and ev["ok"] and (machine is None or machine.get("verdict") == "PASS")
    return {
        "ok": ok,
        "round": args.round,
        "admit": admit,
        "seal": seal,
        "machine_verify": machine,
        "evidence": {"checked": ev["checked"], "ok": ev["ok"], "errors": ev["errors"], "index_sha": ev["index_sha"]},
    }


def review_body(kind: str, root: Path, rdir: Path, ident: dict, extra: dict) -> tuple[str, str]:
    meta = ident["meta"]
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
    art_diff = diff_round_artifacts(rdir, parent_dir)

    oracle_counts = {}
    for e in ev_entries:
        ot = e.get("oracle_tier", "O3_INDEPENDENT")
        oracle_counts[ot] = oracle_counts.get(ot, 0) + 1
    if machine and isinstance(machine.get("checks"), dict):
        for cinfo in machine["checks"].values():
            ot = cinfo.get("oracle_tier")
            if ot:
                oracle_counts[ot] = oracle_counts.get(ot, 0) + 1

    lines = [
        "# 验收",
        "",
        f"项目：{extra.get('project', '<待命名>')}",
        "",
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
            f"work_agent：{work_agent}",
            f"check_agent：{check_agent}",
        ]
    elif kind == "BLOCKED_GATE":
        lines += [
            f"candidate_round：{rdir.name}",
            f"input_sha：{ident['input_sha']}",
            f"gate_sha：{ident['gate_sha']}",
            f"work_agent：{work_agent}",
            f"check_agent：{check_agent}",
        ]

    oracle_summary = ", ".join(f"{k}:{v}" for k, v in sorted(oracle_counts.items())) or "NONE"
    lines += [
        "",
        f"自动检查：{check_verdict}",
        f"自治轮数：{extra.get('rounds', 1)}",
        f"Oracle 分布：{oracle_summary}",
        "",
        "## 需要人工决定",
        "",
    ]
    if kind == "PASS":
        lines.append("- 自动检查与证据校验已通过：请直接在聊天框回复 **通过**（发布到 `5_release/`）或 **打回 + 修改意见**。")
    elif kind == "BLOCKED_GATE":
        gate_text = read_text(rdir / "gate.md") if (rdir / "gate.md").is_file() else ""
        gate_missing = parse_fields(gate_text).get("未通过项", "见 gate.md 阻塞说明")
        lines.append(f"- Gate 阻塞（`PROTOCOL_BLOCKED`）：{gate_missing}。请在聊天框直接补充说明。")
    elif kind == "BLOCKED_STALL":
        lines.append(f"- 触发停滞兜底：连续业务返工无收敛（failure_key: {', '.join(failure_keys) or '未标注'}），请在聊天框给出人工方向。")
    else:
        lines.append("- 检查被阻塞（存在未验证项、验证器或环境故障）：请在聊天框确认缺口并给出下一步指示。")

    lines += ["", "## 未验证与缺口", ""]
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
            gaps.append(f"- 机器验证器结论 `{machine.get('verdict')}`：{machine.get('error', '')}".rstrip("："))
        if failure_keys:
            gaps.append(f"- 失败 key：{', '.join(failure_keys)}")
        if check_fields.get("未通过项") not in (None, "", "无", "NONE"):
            gaps.append(f"- Check 未通过项：{check_fields['未通过项']}")
    lines += gaps or ["- 无未验证项或缺口。"]

    lines += ["", "## 风险与未解决事项", ""]
    lines += [f"- {u}" for u in unresolved_u] if unresolved_u else ["- 无未解决 U 事项。"]

    lines += [
        "",
        "## 要求验收",
        "",
        "| ID | 状态 | Oracle | 要求 | 结果 | 关键证据（evidence_id / 来源） |",
        "|---|---|---|---|---|---|",
    ]
    for rid, rinfo in reqs.items():
        status = rinfo["status"]
        req_text = rinfo["text"].replace("|", "\\|")
        if status != "ACTIVE":
            lines.append(f"| {rid} | {status} | - | {req_text} | SUPERSEDED | - |")
            continue
        if kind == "BLOCKED_GATE":
            lines.append(f"| {rid} | ACTIVE | - | {req_text} | 未验收：Gate 阻塞 | - |")
            continue
        revs = ev_by_req.get(rid, [])
        m_st = (machine.get("requirements") or {}).get(rid) if machine else None
        if revs:
            oracles = sorted({e.get("oracle_tier", "O3_INDEPENDENT") for e in revs})
            ev_desc = ", ".join(
                f"{e['id']}({e.get('outcome')}, {e.get('origin_round', rdir.name)})" for e in revs
            )
            r_res = "PASS" if all(e.get("outcome") == "passed" for e in revs) else check_verdict
        elif m_st:
            oracles = ["verify"]
            ev_desc = f"machine:{m_st}"
            r_res = m_st
        else:
            oracles = ["NONE"]
            ev_desc = "未登记证据"
            r_res = check_verdict if check_verdict != "NONE" else "UNVERIFIED"
        lines.append(f"| {rid} | ACTIVE | {'/'.join(oracles)} | {req_text} | {r_res} | {ev_desc} |")

    lines += [
        "",
        "## 关键变化",
        "",
        f"- 新增文件（{len(art_diff['added'])}）：{', '.join(art_diff['added']) if art_diff['added'] else '无'}",
        f"- 修改文件（{len(art_diff['modified'])}）：{', '.join(art_diff['modified']) if art_diff['modified'] else '无'}",
        f"- 删除文件（{len(art_diff['deleted'])}）：{', '.join(art_diff['deleted']) if art_diff['deleted'] else '无'}",
        "",
        "## 验证阶段、判定依据与复用",
        "",
        f"- 身份与封存：work_agent=`{work_agent}`，check_agent=`{check_agent}`，artifact_sha=`{ident['artifact_sha'][:16]}...`。",
        f"- 证据条目数：{len(ev_entries)}（跨轮复用 {sum(1 for e in ev_entries if e.get('origin_round', rdir.name) != rdir.name)} 项）。",
    ]
    if machine:
        lines.append(f"- 机器验证漏斗：verdict=`{machine.get('verdict')}`，顺序=`{' -> '.join(machine.get('execution_order', []))}`。")
    lines += [
        "",
        "## 追溯",
        "",
        f"- 最终检查：`3_runs/{rdir.name}/check.md`",
        f"- 证据索引：`3_runs/{rdir.name}/evidence/index.md`",
        "- 归档历史：`4_review/history/`",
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
        must((rdir / "check.md").is_file(), 73, "终结型 Review 需要合法 check.md")
        check_fields = parse_fields(read_text(rdir / "check.md"))
        verdict = check_fields.get("结论")
        must(verdict in CHECK_VERDICTS, 74, "check 结论非法，不构成正式 CHECK")
        if kind == "PASS":
            must(verdict == "PASS", 74, "生成 PASS Review 要求 check.md 结论为 PASS", {"check_verdict": verdict})
            meta = ident["meta"]
            if meta.get("assignment_sha") not in (None, "NONE"):
                must(meta["assignment_sha"] == ident["assignment_sha"], 74, "assignment_sha 与 meta 冻结锚点不一致")
            if check_fields.get("artifact_sha") not in (None, "NONE"):
                must(check_fields["artifact_sha"] == ident["artifact_sha"], 74, "check.artifact_sha 与当前 artifact 不一致")
            ev_check = verify_evidence_index(root, rdir)
            must(ev_check["ok"], 74, "evidence/index.md 校验失败，拒绝生成 PASS Review", {"errors": ev_check["errors"]})
            machine = latest_verify_summary(root, rdir)
            extra["machine_verify"] = machine
            if machine is not None:
                must(machine.get("verdict") == "PASS", 74,
                     "机器验证未通过，拒绝生成 PASS Review", {"machine_verdict": machine.get("verdict"), "error": machine.get("error")})
        else:
            extra["machine_verify"] = latest_verify_summary(root, rdir)
        rid = final_review_id(kind, ident["candidate_id"], ident["check_sha"], ident["index_sha"])
        extra["review_id"] = rid

    body, review_sha = review_body(kind, root, rdir, ident, extra)
    write_atomic(root / "4_review" / "REVIEW.md", body)
    decision = [
        "# 人工决策",
        "",
        f"review_kind：{kind}",
        f"review_id：{rid}",
        f"review_sha：{review_sha}",
        "operation_ids：NONE",
        "",
        "决策：PENDING",
        "",
        "允许值：PENDING / APPROVE / REJECT",
        "",
        "## 反馈",
        "",
        "无。",
        "",
    ]
    write_atomic(root / "4_review" / "decision.md", "\n".join(decision))
    return {"review_id": rid, "review_sha": review_sha, "review_kind": kind, "review_path": "4_review/REVIEW.md"}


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
    write_atomic(
        root / "4_review" / "decision.md",
        "# 人工决策\n\nreview_kind：NONE\nreview_id：NONE\nreview_sha：NONE\n"
        "operation_ids：NONE\n\n决策：PENDING\n\n允许值：PENDING / APPROVE / REJECT\n\n## 反馈\n\n无。\n",
    )


def _find_round_for_review(root: Path, kind: str, rid: str) -> Path:
    for c in round_dirs(root):
        ident = make_identity(root, c)
        if kind == "BLOCKED_GATE":
            if gate_block_review_id(c.name, ident["input_sha"], ident["gate_sha"]) == rid:
                return c
        elif kind in CHECK_FINAL_KINDS:
            if final_review_id(kind, ident["candidate_id"], ident["check_sha"], ident["index_sha"]) == rid:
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

    nums = [int(p.name.split("_")[1]) for p in rel_dir.iterdir() if p.is_dir() and re.fullmatch(r"release_\d{3,}", p.name)]
    rel_name = f"release_{(max(nums) + 1) if nums else 1:03d}"
    tmp = rel_dir / (rel_name + ".tmp")
    if tmp.exists():
        shutil.rmtree(tmp)
    (tmp / "artifact").mkdir(parents=True)
    for item in (rdir / "artifact").iterdir():
        if item.is_dir():
            shutil.copytree(item, tmp / "artifact" / item.name)
        else:
            shutil.copy2(item, tmp / "artifact" / item.name)

    released_at = utc_now()
    meta_lines = [
        f"release_id：{rel_name}",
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
    oracle_tiers = sorted({e.get("oracle_tier", "O3_INDEPENDENT") for e in ev_entries})
    reqs_covered = sorted({e["requirement_id"] for e in ev_entries if e.get("requirement_id") and e.get("outcome") == "passed"})
    vsa = {
        "vsa_version": "1.0",
        "protocol_version": PROTOCOL,
        "release_id": rel_name,
        "review_id": rid,
        "candidate_id": ident["candidate_id"],
        "candidate_round": rdir.name,
        "input_sha": ident["input_sha"],
        "artifact_sha": ident["artifact_sha"],
        "check_sha": ident["check_sha"],
        "index_sha": ident["index_sha"],
        "gate_sha": ident["gate_sha"],
        "decision_sha": decision_sha,
        "review_sha": review_sha,
        "work_agent": read_agent(rdir, "work_agent.txt"),
        "check_agent": read_agent(rdir, "check_agent.txt"),
        "oracle_tiers": oracle_tiers,
        "requirements_covered": reqs_covered,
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
    with locked(root / "2_tools" / ".harness.lock"):
        # 1. Auto-recover any interrupted claimed APPROVE transaction first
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
                    rdir = _find_round_for_review(root, "PASS", rid)
                    return _execute_release_from_claim(root, hist, rid, review_sha, sha_file(claimed), rdir)

        decision_path = root / "4_review" / "decision.md"
        must(decision_path.is_file(), 80, "decision.md 不存在")
        dec_text = read_text(decision_path)
        dec = parse_fields(dec_text)
        rid = dec.get("review_id", "NONE")

        # 2. If invoked from chat with --action, write user's decision into decision.md cleanly
        action = getattr(args, "action", None)
        if action == "stale":
            target_rid = rid if rid not in ("NONE", "") else "stale_" + utc_now().replace(":", "-")
            hist, dec_sha = claim_review(root, target_rid)
            finalize_outcome(hist, "STALE", ["reason：stale", f"decision_sha：{dec_sha}"])
            reset_review_entry(root)
            return {"consumed": True, "outcome": "STALE"}

        if action in ("approve", "reject"):
            must(rid not in ("NONE", ""), 80, "当前没有待决定的 Review")
            fb = (getattr(args, "feedback", None) or "").strip() or "无。"
            new_dec = [
                "# 人工决策",
                "",
                f"review_kind：{dec.get('review_kind', 'NONE')}",
                f"review_id：{rid}",
                f"review_sha：{dec.get('review_sha', 'NONE')}",
                f"operation_ids：{dec.get('operation_ids', 'NONE')}",
                "",
                f"决策：{action.upper()}",
                "",
                "允许值：PENDING / APPROVE / REJECT",
                "",
                "## 反馈",
                "",
                fb,
                "",
            ]
            dec_text = "\n".join(new_dec)
            write_atomic(decision_path, dec_text)
            dec = parse_fields(dec_text)

        dv = dec.get("决策", dec.get("decision", "PENDING"))
        if rid in ("NONE", "") or dv == "PENDING":
            return {"consumed": False, "reason": "PENDING"}

        must(not (root / "4_review" / "history" / rid / "outcome.md").is_file(), 88, "该 review_id 已被消费", {"review_id": rid})
        review_path = root / "4_review" / "REVIEW.md"
        must(review_path.is_file(), 81, "REVIEW.md 不存在")
        review_sha = sha_file(review_path)
        must(dec.get("review_sha") == review_sha, 82, "review_sha 与正文不一致")
        kind = dec.get("review_kind")
        must(kind in REVIEW_KINDS, 83, "非法 review_kind")
        rdir = _find_round_for_review(root, kind, rid)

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


# ---------------------------------------------------------------------------
# CLI (4 internal commands)


def build_parser():
    p = argparse.ArgumentParser(prog="harness.py", description="Agent Harness internal deterministic engine")
    p.add_argument("--root", default=".", help="task workspace root")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="derive current stage and next action")

    sp = sub.add_parser("check", help="admit + seal + tiered verify + evidence check")
    sp.add_argument("--round", required=True)
    sp.add_argument("--freeze", action="store_true", help="freeze verification.json before work")
    sp.add_argument("--mode-sensitive", action="store_true")
    sp.add_argument("--no-fail-fast", dest="no_fail_fast", action="store_true")
    sp.add_argument("--work-agent", dest="work_agent")
    sp.add_argument("--check-agent", dest="check_agent")
    sp.add_argument("--work-dispatch", dest="work_dispatch")
    sp.add_argument("--check-dispatch", dest="check_dispatch")
    sp.add_argument("--reuse-key", dest="reuse_key")

    sp = sub.add_parser("dispatch", help="generate Work/Check subagent handoff")
    sp.add_argument("--round", required=True)
    sp.add_argument("--role", required=True, choices=["work", "check"])

    sp = sub.add_parser("review", help="generate exception-first 4_review/REVIEW.md")
    sp.add_argument("--round", required=True)
    sp.add_argument("--kind", required=True, choices=sorted(REVIEW_KINDS))

    sp = sub.add_parser("decide", help="record/consume chat decision and publish release")
    sp.add_argument("--action", choices=["approve", "reject", "stale"])
    sp.add_argument("--feedback", default="")
    return p


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    try:
        if args.command == "status":
            result = cmd_status(args)
        elif args.command == "check":
            result = cmd_check(args)
        elif args.command == "dispatch":
            result = cmd_dispatch(args)
        elif args.command == "review":
            result = cmd_review(args)
        elif args.command == "decide":
            result = cmd_decide(args)
        else:
            raise HarnessError(2, "未知命令")
    except HarnessError as exc:
        print(json.dumps({"ok": False, "error": exc.message, "code": exc.code, "details": exc.details},
                         ensure_ascii=False, indent=2))
        return exc.code
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
