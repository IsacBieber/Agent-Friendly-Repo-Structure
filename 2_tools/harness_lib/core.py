"""Core constants, streaming cached hashing, atomic I/O, diffing, risk & intent state."""

from __future__ import annotations

from contextlib import contextmanager
import datetime
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import threading
import uuid

PROTOCOL = "2.2.2"
CHECK_FINAL_KINDS = {"PASS", "BLOCKED_CHECK", "BLOCKED_STALL"}
FINAL_KINDS = CHECK_FINAL_KINDS | {"BLOCKED_GATE"}
REVIEW_KINDS = FINAL_KINDS | {"PROTOCOL_FROZEN"}
CHECK_VERDICTS = {"PASS", "FAIL", "BLOCKED"}

VERIFY_TOOLS = {"pytest", "junit", "ruff", "cmd"}
VERIFY_EVIDENCE_FILES = ("stdout.log", "stderr.log", "report.xml")
TIER_RANK = {"T0_static": 0, "T1_unit": 1, "T2_integration": 2, "T3_semantic": 3}
ORACLE_TIERS = ("O3_INDEPENDENT", "O2_PROPERTY_MUTATION", "O1_STRUCTURE", "O0_SELF_CLAIM")
RISK_TIERS = ("low", "standard", "high")
TRUTH_STRINGS = {"true", "required", "yes", "1", "是"}

_CHUNK_SIZE = 1024 * 1024
_IGNORED_NAMES = {"__pycache__", ".pytest_cache", ".ruff_cache"}
_IGNORED_SUFFIXES = (".pyc", ".pyo")

_HIGH_KEYWORDS_ASCII = (
    "auth", "token", "secret", "password", "oauth", "jwt", "crypto",
    "migrat", "drop table", "production", "deploy", "rbac", "payment", "billing",
)
_HIGH_KEYWORDS_CJK = ("鉴权", "权限", "加密", "密钥", "数据库迁移", "删除生产", "支付", "安全")
_SENSITIVE_PATH_TOKENS = (
    "auth", "security", "migration", "schema", "dockerfile",
    ".github/workflows", "package.json", "pyproject.toml", "cargo.toml", "requirements",
)

# Each runner owns its cache. A probe must never clear or populate another runner's cache.
_HASHES = threading.local()


class HarnessError(Exception):
    def __init__(self, code: int, message: str, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


def must(cond, code: int, msg: str, details=None) -> None:
    if not cond:
        raise HarnessError(code, msg, details)


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def clear_sha_cache() -> None:
    """Reset this thread's hashes between requests and before end-of-run verification."""
    _HASHES.cache = {}


def sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha_text(text: str) -> str:
    return sha_bytes(text.encode("utf-8"))


def sha_file(path: Path) -> str:
    """Streaming 1MB-chunked SHA-256 with per-thread (path, mtime_ns, size) cache."""
    resolved = path.resolve()
    st = resolved.stat()
    key = (str(resolved), st.st_mtime_ns, st.st_size)
    if not hasattr(_HASHES, "cache"):
        clear_sha_cache()
    cached = _HASHES.cache.get(key)
    if cached is not None:
        return cached
    h = hashlib.sha256()
    with resolved.open("rb") as handle:
        while True:
            chunk = handle.read(_CHUNK_SIZE)
            if not chunk:
                break
            h.update(chunk)
    digest = h.hexdigest()
    _HASHES.cache[key] = digest
    return digest


def verifier_fingerprint() -> str:
    """Deterministic digest covering harness.py and all modules inside harness_lib/."""
    tools_dir = Path(__file__).resolve().parent.parent
    files = []
    for name in ("harness.py", "workcheck_mcp.py"):
        entry = tools_dir / name
        if entry.is_file():
            files.append((name, entry))
    lib_dir = tools_dir / "harness_lib"
    if lib_dir.is_dir():
        for py in sorted(lib_dir.glob("*.py")):
            files.append((f"harness_lib/{py.name}", py))
    lines = [f"{rel}:{sha_file(p)}" for rel, p in files]
    return sha_text("\n".join(lines))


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
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
            except OSError as exc:
                raise HarnessError(70, "工作区锁暂不可用，请查看 status 后重试") from exc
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


def strip_html_comments(text: str) -> str:
    return re.sub(r"<!--.*?-->", "", text, flags=re.S)


def processed_requirements(text: str) -> dict:
    """Use one contract parser for dispatch, plan freezing, checks and release."""
    clean = strip_html_comments(text)
    prefix = r"^\s*(?:(?:[-*+]|\d+[.)])\s*)?"
    req = {}
    for number, line in enumerate(clean.splitlines(), 1):
        if not re.search(r"\[R\d+", line, re.I):
            continue
        if not re.match(prefix + r"\[R\d+", line, re.I) and not re.search(r"\[R\d+\]\[", line, re.I):
            continue
        m = re.fullmatch(prefix + r"\[(R[1-9][0-9]*)\]\[(ACTIVE|SUPERSEDED(?:\s+[^\]]+)?)\]\s*(\S.*)", line)
        must(m, 26, f"第 {number} 行需求格式无效，需使用 - [R1][ACTIVE] 正文 或 SUPERSEDED 标记")
        rid, status, body = m.groups()
        must(not re.search(r"\[R\d+\]\[", body, re.I), 26, f"第 {number} 行包含多条需求，请逐行声明")
        must(rid not in req, 26, f"第 {number} 行需求编号 {rid} 重复，每个编号只能声明一次")
        req[rid] = {
            "status": "ACTIVE" if status == "ACTIVE" else "SUPERSEDED",
            "text": body.strip(),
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


def render_decision_md(
    kind: str,
    rid: str,
    review_sha: str,
    decision: str = "PENDING",
    feedback: str = "无。",
) -> str:
    fb = (feedback or "").strip() or "无。"
    return "\n".join([
        "# 人工决策",
        "",
        f"review_kind：{kind}",
        f"review_id：{rid}",
        f"review_sha：{review_sha}",
        "",
        f"决策：{decision}",
        "",
        "允许值：PENDING / APPROVE / REJECT",
        "",
        "## 反馈",
        "",
        fb,
        "",
    ])


def pending_claim(root: Path) -> Path | None:
    review = root / "4_review"
    if (review / "decision.md").exists() or not (review / "REVIEW.md").is_file():
        return None
    rid = parse_fields(read_text(review / "REVIEW.md")).get("review_id", "")
    if not re.fullmatch(r"[0-9a-f]{64}", rid):
        return None
    hist = review / "history" / rid
    return hist if (hist / "decision.claimed.md").is_file() else None


def ensure_decision_free(root: Path) -> None:
    decision_path = root / "4_review" / "decision.md"
    if not decision_path.is_file():
        must(pending_claim(root) is None, 70, "上一份人工决定仍在处理，请先运行 decide 恢复")
        return
    dec = parse_fields(read_text(decision_path))
    rid = dec.get("review_id", "NONE")
    dv = dec.get("决策", dec.get("decision", "PENDING"))
    if rid not in ("NONE", "") or dv != "PENDING":
        raise HarnessError(70, "已有未归档的人工决定，禁止静默覆盖", {"review_id": rid, "decision": dv})


def _committed_releases(root: Path) -> list[Path]:
    base = root / "5_release"
    return sorted(
        (p for p in base.glob("release_*") if re.fullmatch(r"release_\d{3,}", p.name) and p.is_dir()),
        key=lambda p: int(p.name.split("_")[1]),
    )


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


def read_dispatch(rdir: Path, role: str) -> dict:
    path = rdir / "evidence" / ("dispatch_%s.json" % role)
    if not path.is_file():
        return {}
    try:
        data = read_json(path)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


def round_dirs(root: Path) -> list[Path]:
    base = root / "3_runs"
    if not base.is_dir():
        return []
    return sorted(
        (p for p in base.iterdir() if re.fullmatch(r"round_\d{3,}", p.name) and p.is_dir()),
        key=lambda p: int(p.name[6:]),
    )


def raw_inputs(raw_path: Path):
    data = raw_path.read_bytes()
    must(b"\r" not in data, 21, "raw.md 含 CRLF；协议要求 UTF-8 + LF")
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HarnessError(21, "raw.md 不是合法 UTF-8", {"error": str(exc)})
    heads = list(re.finditer(rb"^## Input ([0-9]{3,})(?:\n|\Z)", data, re.M))
    sections = []
    for i, m in enumerate(heads):
        num = m.group(1).decode("ascii")
        start = m.start()
        end = heads[i + 1].start() if i + 1 < len(heads) else len(data)
        sections.append((num, start, end))
    numbers = [int(n) for n, _, _ in sections]
    must(numbers == sorted(set(numbers)), 22, "raw.md Input 编号重复或乱序", {"inputs": numbers})
    return data, sections


def raw_prefix(root: Path, cursor: str) -> dict:
    return input_prefix(*raw_inputs(root / "1_input/raw.md"), cursor)


def input_prefix(data: bytes, sections: list, cursor: str) -> dict:
    """Derive the cursor and digest from the same read of the original input."""
    nums = [s[0] for s in sections]
    cur = "000" if cursor in ("000", "Input 000") else cursor.replace("Input ", "")
    must(cur == "000" or cur in nums, 23, "游标 Input 不存在于 raw.md", {"cursor": cursor, "inputs": nums})
    if cur == "000":
        return {"cursor": "Input 000", "start": 0, "end": 0, "sha256": sha_bytes(b"")}
    idx = nums.index(cur)
    end = sections[idx][2]
    return {"cursor": f"Input {cur}", "start": 0, "end": end, "sha256": sha_bytes(data[:end])}


def _is_ignored_artifact(rel: str) -> bool:
    parts = rel.split("/")
    if any(p in _IGNORED_NAMES for p in parts):
        return True
    return rel.endswith(_IGNORED_SUFFIXES)


def _external_candidate_files(root: Path, rdir: Path) -> list[str]:
    vpath = rdir / "verification.json"
    if not vpath.is_file():
        return []
    try:
        plan = json.loads(vpath.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    cfiles = plan.get("candidate_files")
    if not isinstance(cfiles, list):
        return []
    root_res = root.resolve()
    rdir_res = rdir.resolve()
    ext = []
    for name in cfiles:
        if not isinstance(name, str) or not name.strip():
            continue
        p = Path(name)
        if p.anchor:
            continue
        res = (root_res / p).resolve()
        if res == root_res or not res.is_relative_to(root_res):
            continue
        if res.is_relative_to(rdir_res):
            continue
        if res.is_file() or res.is_symlink():
            ext.append(res.relative_to(root_res).as_posix())
    return sorted(set(ext))


def artifact_manifest(
    artifact: Path,
    mode_sensitive: bool = False,
    root: Path | None = None,
    external_files: list[str] | None = None,
) -> tuple[str, str]:
    entries = []
    if artifact.is_dir():
        for p in artifact.rglob("*"):
            r = p.relative_to(artifact).as_posix()
            if _is_ignored_artifact(r):
                continue
            if p.is_symlink():
                entries.append((r.encode("utf-8"), f"link  {os.readlink(p)}  {r}"))
            elif p.is_file():
                entries.append((r.encode("utf-8"), f"{sha_file(p)}  {p.stat().st_size}  {r}"))
                if mode_sensitive:
                    entries.append(((r + "#mode").encode("utf-8"), f"mode  {oct(p.stat().st_mode & 0o777)[2:]}  {r}"))
    if root is not None and external_files:
        root_res = root.resolve()
        for rel in sorted(set(external_files)):
            if _is_ignored_artifact(rel):
                continue
            p = (root_res / rel).resolve()
            if not p.is_relative_to(root_res):
                continue
            key = f"external:{rel}".encode("utf-8")
            if p.is_symlink():
                entries.append((key, f"extlink  {os.readlink(p)}  {rel}"))
            elif p.is_file():
                entries.append((key, f"external  {sha_file(p)}  {p.stat().st_size}  {rel}"))
                if mode_sensitive:
                    entries.append((f"external:{rel}#mode".encode("utf-8"), f"extmode  {oct(p.stat().st_mode & 0o777)[2:]}  {rel}"))
    entries.sort(key=lambda x: x[0])
    text = "".join(line + "\n" for _, line in entries)
    return sha_bytes(text.encode("utf-8")), text


def _artifact_file_map(artifact: Path) -> dict:
    files = {}
    if artifact.is_dir():
        for p in artifact.rglob("*"):
            r = p.relative_to(artifact).as_posix()
            if _is_ignored_artifact(r):
                continue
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


def _read_text_lines_safe(path: Path) -> tuple[bool, list[str]]:
    if not path.is_file():
        return True, []
    with path.open("rb") as handle:
        head = handle.read(8192)
        if b"\x00" in head:
            return False, []
    text = path.read_text(encoding="utf-8", errors="replace")
    return True, text.splitlines()


def diff_round_line_stats(rdir: Path, parent_dir: Path | None) -> dict:
    """Compute per-file +added/-deleted line counts against parent_dir/artifact using difflib."""
    d = diff_round_artifacts(rdir, parent_dir)
    cur_root = rdir / "artifact"
    prev_root = (parent_dir / "artifact") if parent_dir and parent_dir.is_dir() else None
    files = []
    tot_add = 0
    tot_del = 0

    for status, rels in (("added", d["added"]), ("modified", d["modified"]), ("deleted", d["deleted"])):
        for rel in rels:
            cur_p = cur_root / rel
            prev_p = (prev_root / rel) if prev_root else None
            if status == "added":
                is_txt, lines = _read_text_lines_safe(cur_p)
                add_n, del_n = (len(lines), 0) if is_txt else (0, 0)
            elif status == "deleted":
                is_txt, lines = _read_text_lines_safe(prev_p) if prev_p else (True, [])
                add_n, del_n = (0, len(lines)) if is_txt else (0, 0)
            else:
                ok_c, cur_lines = _read_text_lines_safe(cur_p)
                ok_p, prev_lines = _read_text_lines_safe(prev_p) if prev_p else (True, [])
                is_txt = ok_c and ok_p
                if is_txt:
                    matcher = difflib.SequenceMatcher(None, prev_lines, cur_lines)
                    unchanged = sum(block.size for block in matcher.get_matching_blocks())
                    add_n, del_n = len(cur_lines) - unchanged, len(prev_lines) - unchanged
                else:
                    add_n, del_n = 0, 0
            tot_add += add_n
            tot_del += del_n
            files.append({
                "path": rel,
                "status": status,
                "added_lines": add_n,
                "deleted_lines": del_n,
                "binary": not is_txt,
            })

    return {
        "files": files,
        "totals": {
            "files_changed": len(files),
            "added_lines": tot_add,
            "deleted_lines": tot_del,
            "deleted_files": len(d["deleted"]),
        },
    }


def make_identity(root: Path, rdir: Path) -> dict:
    meta = parse_fields(read_text(rdir / "meta.md"))
    must(meta.get("round_id") == rdir.name, 30, "meta.round_id 与目录不一致")
    mode_sensitive = str(meta.get("mode_sensitive", "")).strip().lower() in ("true", "yes", "1")
    input_sha = sha_file(rdir / "input.md") if (rdir / "input.md").is_file() else "NONE"
    assignment_sha = sha_file(rdir / "assignment.md") if (rdir / "assignment.md").is_file() else "NONE"
    gate_path = rdir / "gate.md"
    gate_sha = sha_file(gate_path) if gate_path.is_file() else meta.get("gate_sha", "NONE")
    ext_files = _external_candidate_files(root, rdir)
    artifact_sha, _ = (
        artifact_manifest(rdir / "artifact", mode_sensitive=mode_sensitive, root=root, external_files=ext_files)
        if (rdir / "artifact").is_dir() or ext_files
        else ("NONE", "")
    )
    check_sha = sha_file(rdir / "check.md") if (rdir / "check.md").is_file() else "NONE"
    index_sha = sha_file(rdir / "evidence" / "index.md") if (rdir / "evidence" / "index.md").is_file() else "NONE"
    parts = [PROTOCOL, rdir.name, input_sha, assignment_sha, gate_sha, artifact_sha]
    # Keep historical IDs stable for rounds predating host session binding.
    work = read_dispatch(rdir, "work")
    if "session_sha" in work:
        for role in ("work", "check"):
            dispatch_file = rdir / "evidence" / f"dispatch_{role}.json"
            parts.append(sha_file(dispatch_file) if dispatch_file.is_file() else "NONE")
    proof = rdir / "evidence/probe-receipt.json"
    if proof.is_file():
        parts.append(sha_file(proof))
    candidate = sha_text("|".join(parts))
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


def _is_sensitive_path(path_str: str) -> bool:
    low = path_str.replace("\\", "/").lower()
    return any(tok in low for tok in _SENSITIVE_PATH_TOKENS)


def suggest_risk_tier(
    proc_text: str,
    changed_files: list[str] | None = None,
    external_files: list[str] | None = None,
    deleted_files: int = 0,
) -> tuple[str, list[str]]:
    """Deterministically classify task risk_tier (low / standard / high) + reasons."""
    clean = strip_html_comments(proc_text or "")
    fields = parse_fields(clean)
    explicit = str(fields.get("risk_tier", fields.get("风险分级", ""))).strip().lower()
    reasons = []
    high_triggers = []

    if explicit == "high":
        high_triggers.append("explicit:high")
    if re.search(r"\[U\d+\]\[BLOCKING\]", clean):
        high_triggers.append("blocking_U")

    reqs = processed_requirements(clean)
    active_reqs = [v for v in reqs.values() if v["status"] == "ACTIVE"]
    if len(active_reqs) >= 5:
        high_triggers.append(f"active_reqs={len(active_reqs)}>=5")

    low_clean = clean.lower()
    for kw in _HIGH_KEYWORDS_ASCII:
        if re.search(rf"\b{re.escape(kw)}", low_clean):
            high_triggers.append(f"keyword:{kw}")
            break
    for kw in _HIGH_KEYWORDS_CJK:
        if kw in clean:
            high_triggers.append(f"keyword:{kw}")
            break

    all_paths = list(changed_files or []) + list(external_files or [])
    for p in all_paths:
        if _is_sensitive_path(p):
            high_triggers.append(f"sensitive_path:{p}")
            break
    if deleted_files > 0:
        high_triggers.append(f"deleted_files={deleted_files}")
    if changed_files is not None and len(changed_files) > 8:
        high_triggers.append(f"changed_files={len(changed_files)}>8")

    if high_triggers:
        return "high", high_triggers

    reasons.append(f"active_reqs={len(active_reqs)}")
    if external_files:
        reasons.append(f"external_files={len(external_files)}")
    if changed_files is not None:
        reasons.append(f"changed_files={len(changed_files)}")

    if explicit == "standard":
        return "standard", ["explicit:standard", *reasons]

    if (
        len(active_reqs) <= 2
        and not external_files
        and (changed_files is None or len(changed_files) <= 3)
    ):
        return "low", reasons
    return "standard", reasons


def intent_ack_path(root: Path) -> Path:
    return root / "1_input" / "intent_ack.json"


def read_intent_ack(root: Path) -> dict:
    p = intent_ack_path(root)
    if not p.is_file():
        return {}
    try:
        data = read_json(p)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def is_intent_confirmed(root: Path, target_sha: str | None = None) -> tuple[bool, dict]:
    proc_path = root / "1_input" / "processed.md"
    if not proc_path.is_file():
        return False, {"reason": "processed.md missing"}
    current_sha = sha_file(proc_path)
    if target_sha is not None and target_sha != current_sha:
        return False, {"reason": "processed.md 与本轮输入不一致"}
    ack = read_intent_ack(root)
    if ack.get("processed_sha") != current_sha:
        return False, {"reason": "缺少当前 processed.md 的意图确认", "expected_sha": current_sha}
    raw_path = root / "1_input" / "raw.md"
    if not raw_path.is_file() or ack.get("raw_prefix_sha") != sha_file(raw_path):
        return False, {"reason": "确认后原始输入已变更或缺失"}
    return True, {"ack": ack, "expected_sha": current_sha}


def intent_id(raw_sha: str, processed_sha: str) -> str:
    return sha_text(f"{raw_sha}:{processed_sha}")


def write_intent_ack(root: Path, note: str = "", *, expected: str | None = None) -> dict:
    proc_path = root / "1_input" / "processed.md"
    must(proc_path.is_file(), 24, "缺少 1_input/processed.md，无法确认意图")
    proc_text = proc_path.read_bytes().decode("utf-8")
    fields = parse_fields(proc_text)
    cur = fields.get("已处理至", "Input 000")
    m = re.search(r"(\d{3,})", cur)
    cursor = m.group(1) if m else "000"
    raw_path = root / "1_input" / "raw.md"
    must(raw_path.is_file(), 25, "缺少 1_input/raw.md，无法确认意图")
    raw, sections = raw_inputs(raw_path)
    must(bool(sections), 25, "原始输入缺少 ## Input NNN 标题")
    raw_max = sections[-1][0]
    must(cursor == raw_max, 25,
         f"原始输入为 Input {raw_max}，当前已处理至 Input {cursor}，请先更新 processed.md")
    suggested_tier, risk_reasons = suggest_risk_tier(proc_text)
    record = {
        "processed_sha": sha_text(proc_text),
        "cursor": f"Input {cursor}",
        "raw_prefix_sha": sha_bytes(raw),
        "suggested_risk_tier": suggested_tier,
        "risk_reasons": risk_reasons,
        "note": (note or "").strip() or "confirmed",
        "confirmed_at": utc_now(),
    }
    if expected is not None:
        must(intent_id(record["raw_prefix_sha"], record["processed_sha"]) == expected,
             95, "用户看到的意图已改变，请重新核对当前需求")
    write_json_atomic(intent_ack_path(root), record)
    return record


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
            if re.match(r"^-\s*dependencies\s*[:：]\s*$", line.strip()):
                in_deps = True
                continue
            if in_deps and line.startswith("  - "):
                m_dep = re.match(r"^\s*-\s+(.+?)\s*[:：]\s*([0-9a-fA-F]{64})\s*$", line)
                if m_dep:
                    k, v = m_dep.group(1).strip(), m_dep.group(2).strip()
                    if k != "NONE":
                        deps[k] = v
                    continue
                body = line[4:]
                k, _, v = body.partition("：") if "：" in body else body.rpartition(":")
                if k.strip() != "NONE" and v.strip():
                    deps[k.strip()] = v.strip()
                continue
            m = re.match(r"^-\s*([A-Za-z_][A-Za-z0-9_]*)\s*[:：]\s*(.*)$", line)
            if m:
                f[m.group(1)] = m.group(2).strip()
                in_deps = False
        f["id"] = eid
        f["dependencies"] = deps
        entries.append(f)
    return entries


def _requirement_kinds(rdir: Path, input_text: str) -> dict[str, str]:
    kinds = {}
    vpath = rdir / "verification.json"
    if vpath.is_file():
        try:
            plan = json.loads(read_text(vpath))
            if isinstance(plan.get("requirements"), dict):
                for k, v in plan["requirements"].items():
                    if isinstance(v, str):
                        kinds[k] = v
        except (OSError, ValueError):
            pass
    for rid, info in processed_requirements(input_text).items():
        if rid in kinds:
            continue
        low = info["line"].lower()
        if "[structure]" in low:
            kinds[rid] = "structure"
        elif "[manual]" in low:
            kinds[rid] = "manual"
        else:
            kinds[rid] = "behavior"
    return kinds


def verify_evidence_index(root: Path, rdir: Path) -> dict:
    index_path = rdir / "evidence" / "index.md"
    if not index_path.is_file():
        return {"checked": 0, "ok": True, "errors": [], "index_sha": "NONE", "entries": []}
    entries = parse_evidence_index(index_path)
    errors = []
    input_text = read_text(rdir / "input.md") if (rdir / "input.md").is_file() else ""
    req_kinds = _requirement_kinds(rdir, input_text) if input_text else {}
    requirements = processed_requirements(input_text)
    checked_files = {}
    for f in entries:
        eid = f["id"]
        deps = f["dependencies"]
        if not deps:
            errors.append(f"{eid}: dependencies 不能为空")
        oracle_tier = f.get("oracle_tier", "O0_SELF_CLAIM")
        if oracle_tier not in ORACLE_TIERS:
            errors.append(f"{eid}: 非法 oracle_tier {oracle_tier}")
        rid = f.get("requirement_id", "")
        if f.get("outcome") == "passed" and rid:
            rkind = req_kinds.get(rid, "behavior")
            if rkind == "behavior" and oracle_tier in ("O0_SELF_CLAIM", "O1_STRUCTURE"):
                errors.append(f"{eid}: oracle_tier {oracle_tier} 不能证明 behavior 需求 {rid}")
        out_path = f.get("output")
        if out_path and out_path != "NONE":
            p = (root / out_path).resolve()
            if not p.is_file():
                errors.append(f"{eid}: 输出文件缺失")
            elif sha_file(p) != f.get("output_sha256"):
                errors.append(f"{eid}: 输出哈希不符")
        for dep, expected in deps.items():
            if dep not in checked_files:
                p = root / dep
                checked_files[dep] = sha_file(p) if p.is_file() else None
            if checked_files[dep] is None:
                errors.append(f"{eid}: 依赖缺失 {dep}")
            elif checked_files[dep] != expected:
                errors.append(f"{eid}: 依赖变化 {dep}")
        if rid:
            req_line = requirements.get(rid, {}).get("line")
            if not req_line:
                errors.append(f"{eid}: 要求 {rid} 不存在于 input.md")
            elif sha_text(req_line) != f.get("requirement_sha"):
                errors.append(f"{eid}: 要求文本已变化")
        key = evidence_key(
            rid,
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


def check_round_intent(root: Path, meta: dict, input_sha: str) -> tuple[bool, dict]:
    confirmed, info = is_intent_confirmed(root, input_sha)
    if confirmed and meta.get("raw_prefix_sha", info["ack"]["raw_prefix_sha"]) != info["ack"]["raw_prefix_sha"]:
        return False, {"reason": "本轮原始输入与当前确认不一致，请按最新输入新建轮次"}
    return confirmed, info


def gate_error(rdir: Path, meta: dict, input_sha: str) -> str | None:
    gate = rdir / "gate.md"
    if not gate.is_file():
        if meta.get("risk_tier") == "high" or suggest_risk_tier(read_text(rdir / "input.md"))[0] == "high":
            return "高风险或阻塞项需要先完成 gate.md"
        return None
    fields = parse_fields(read_text(gate))
    if fields.get("input_sha") != input_sha:
        return "gate.input_sha 与本轮输入不一致"
    if fields.get("结论") != "ADMIT":
        return "Gate 尚未给出 ADMIT"
    return None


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
    if input_sha == "NONE":
        return {"ok": False, "errors": ["缺少 input.md"]}
    confirmed, info = check_round_intent(root, meta, input_sha)
    if not confirmed:
        errors.append(info["reason"])
    gate_problem = gate_error(rdir, meta, input_sha)
    if gate_problem:
        errors.append(gate_problem)
    dispatch = read_dispatch(rdir, "work")
    if "gate_sha" in dispatch:
        current_gate = sha_file(rdir / "gate.md") if (rdir / "gate.md").is_file() else "NONE"
        if current_gate != dispatch["gate_sha"]:
            errors.append("派工后 Gate 已变更")
    if fields.get("input_sha") not in (None, input_sha):
        errors.append("assignment.input_sha 与 input.md 不一致")
    if meta.get("input_sha") not in (None, input_sha):
        errors.append("meta.input_sha 与 input.md 不一致")
    proc = processed_requirements(read_text(rdir / "input.md"))
    active = {rid for rid, v in proc.items() if v["status"] == "ACTIVE"}
    if not active:
        errors.append("本轮缺少 ACTIVE 需求")
    listed = set(re.findall(r"\bR\d+\b", strip_html_comments(text)))
    missing = sorted(active - listed)
    if missing:
        errors.append("未覆盖 ACTIVE R：" + ", ".join(missing))
    if meta.get("assignment_sha") not in (None, "NONE") and meta.get("assignment_sha") != sha_file(assignment_path):
        errors.append("assignment_sha 与 meta 冻结锚点不一致")
    return {"ok": not errors, "errors": errors}
