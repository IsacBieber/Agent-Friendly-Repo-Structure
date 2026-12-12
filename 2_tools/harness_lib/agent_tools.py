"""Small MCP tool surface over the same locked workflow used by the CLI."""

from __future__ import annotations

from argparse import Namespace
from contextlib import contextmanager
import json
from pathlib import Path
import re

from .core import (
    REVIEW_KINDS, RISK_TIERS, clear_sha_cache, ensure_decision_free, locked, must,
    read_dispatch, read_json, sha_file, sha_text, write_atomic, write_intent_ack,
    write_json_atomic,
)
from .review import _create_review, cmd_decide, cmd_review
from .workflow import (
    CHECK_GUIDE, _check_current, _dispatch, _task_context, checked_round, cmd_check, cmd_status, ensure_current_round,
)


def _tool(name, description, required, **fields):
    properties = {}
    for field, options in fields.items():
        if isinstance(options, list):
            properties[field] = {"type": "string", "enum": options}
        else:
            properties[field] = {"type": options}
    return {"name": "workcheck_" + name, "description": description,
            "inputSchema": {"type": "object", "properties": properties, "required": required,
                            "additionalProperties": False}}


TOOLS = [
    _tool("status", "先读需求。用 chat_summary 一次确认任务和文件名，保存 intent_id。恢复按 next_action 继续。", []),
    _tool("dispatch", "派工。用户确认后用 role=work,init=true,confirm_intent=原 intent_id。"
          "只将 prompt 交给对应子代理。resume=true 只取回原派工。", ["role"],
          role=["work", "check"], round="string", init="boolean", confirm_intent="string",
          risk_tier=["auto", *RISK_TIERS], session_id="string", goal="string", resume="boolean", force="boolean"),
    _tool("check", "Main 冻结 plan 或低风险 auto_low，可用 review_on_pass 生成待审单。"
          "Work 预检可附 work_note，Check 独立验证可附 challenge，均使用各自的 ticket。", ["round", "mode"],
          round="string", mode=["freeze", "precheck", "auto_low", "verify", "reuse"],
          ticket="string", plan="object", challenge="object", work_note="string",
          review_on_pass="boolean", reuse_key="string", no_fail_fast="boolean"),
    _tool("review", "Main 生成验收单。展示 chat_summary 并保留 review_id，等待用户决定。", ["round", "kind"],
          round="string", kind=sorted(REVIEW_KINDS)),
    _tool("decide", "仅按用户对该验收单的明确决定批准或打回。resume 仅恢复已记录的决定。",
          ["action", "review_id"], action=["approve", "reject", "stale", "resume"],
          review_id="string", feedback="string"),
]


def _validate(name, values):
    schema = next(t["inputSchema"] for t in TOOLS if t["name"] == name)
    fields = schema["properties"]
    must(isinstance(values, dict) and set(schema["required"]) <= values.keys() <= fields.keys(),
         2, "请按工具定义提供必需参数，禁止额外参数")
    for key, value in values.items():
        field = fields[key]
        kind = {"string": str, "boolean": bool, "object": dict}[field["type"]]
        must(isinstance(value, kind) and ("enum" not in field or value in field["enum"]),
             2, f"无效参数 {key}")
    if "round" in values:
        must(re.fullmatch(r"round_\d{3,}", values["round"]), 41, "非法轮次名称")
    if "review_id" in values:
        must(re.fullmatch(r"[0-9a-f]{64}", values["review_id"]), 82, "验收单 ID 无效")


def _status(root, *, for_checker=False):
    info = cmd_status(Namespace(root=root))
    if not for_checker:
        info.pop("verified", None)
    info["round_count"] = len(info.pop("rounds", []))
    info.pop("raw_prefix_sha", None)
    return info


def _ticket(rdir, role):
    roles = ("work", "check") if role == "check" else ("work",)
    return sha_text("|".join(sha_file(rdir / "evidence" / f"dispatch_{r}.json") for r in roles))


def _bounded_lines(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit].rpartition("\n")[0] + "\n余项见原派工 prompt。"


def _handoff(root, rdir, role, verified=None):
    record = read_dispatch(rdir, role)
    ticket = _ticket(rdir, role)
    name = rdir.name
    if role == "work":
        prompt = (
            "Work 只改本轮 artifact/ 和声明的交付文件，禁读盲测、跑完整检查。"
            "按 ACTIVE 核对边界，只补读缺失材料，冲突先报告。"
            "用 workcheck_check(mode=precheck) 交接，work_note 逐项写改动、自测和未决项。同错三次停下报告。"
        )
        _, marker, extra = record["prompt"].partition("[上轮失败与负向约束")
        if marker:
            prompt += "\n" + _bounded_lines(marker + extra, 1200)
    else:
        if verified:
            rule = "核验结果符合预期，仍须对照原话独立判断是否 PASS。" if verified["ok"] else "核验未通过，禁止 PASS。"
            prompt = (
                f"续接原 Check。{rule}命令无需重跑。只读候选，禁读 Work 自述。判据见 {record['challenge_path']}。"
                "缺陷写 FAIL 并附复现依据，缺证写 BLOCKED。独立写 check.md 的结论、check_agent、artifact_sha。\n"
                + json.dumps(verified, ensure_ascii=False, separators=(",", ":"))
            )
        else:
            prompt = (
                f"Check 只读候选。{CHECK_GUIDE}"
                "workcheck_check(mode=verify) 传 challenge，独立写 check.md 的结论、check_agent、artifact_sha。"
            )
        # Reuse only the objective diff already produced for this exact dispatch.
        _, marker, diff = record["prompt"].partition("[客观 Diff")
        if marker:
            prompt += "\n" + _bounded_lines(marker + diff, 1000)
    prompt += (f"\nroot={root} round={name} agent={record['agent']} ticket={ticket}"
               f"\n无 MCP 见 3_runs/{name}/evidence/dispatch_{role}.json"
               f"\n{record.get('context') or _task_context(root, rdir, role)}")
    return {"ok": True, "round": name, "role": role, "risk_tier": record["risk_tier"],
            "ticket": ticket, "prompt": prompt, **({"next_action": "record_check"} if verified else {})}


def _dispatch_tool(root, values):
    role = values["role"]
    init = values.get("init", False)
    resume = values.get("resume", False)
    must(not (resume and (init or values.get("force"))) and (init or "round" in values),
         2, "恢复派工需指定轮次，不可同时新建或重派")
    if "session_id" in values:
        must(values["session_id"].strip(), 92, "宿主会话 ID 不能为空")
    with locked(root / "2_tools/.harness.lock"):
        ensure_decision_free(root)
        verified = None
        if "confirm_intent" in values:
            must(init and role == "work" and not values.get("force")
                 and _status(root)["stage"] == "WAIT_INTENT_CONFIRM", 95, "当前不应重复确认或建轮")
            write_intent_ack(root, expected=values["confirm_intent"])
        if resume:
            rdir = root / "3_runs" / values["round"]
            ensure_current_round(root, rdir)
            record = read_dispatch(rdir, role)
            session = values.get("session_id", "").strip()
            must(record and record.get("session_sha") == (sha_text(session) if session else None),
                 92, "没有该会话的原派工")
            must(not (rdir / f"{role}.md").exists(), 94, "该角色已交差，请查询状态")
            current = _status(root, for_checker=role == "check")
            must(current["stage"] == role.upper(), 94, "当前输入或阶段已变更，请查询状态")
            verified = current.get("verified")
        else:
            if init and "confirm_intent" not in values:
                state = _status(root)
                must(state["stage"] not in ("WORK", "CHECK", "GATE", "REVIEW", "CHECK_INVALID")
                     or state["next_action"] == "dispatch_work_init",
                     94, "已有未完成轮次，请查询 status 或恢复原派工")
            result = _dispatch(root, Namespace(root=root, **values))
            if result.get("stage") == "GATE":
                return result
            rdir = root / "3_runs" / result["round"]
        return _handoff(root, rdir, role, verified)


@contextmanager
def _submission(path: Path, value: dict):
    """Roll back only this request's own rejected draft. Never touch a locked or pre-existing input."""
    must(not path.is_symlink(), 78, "不能写入链接")
    if path.exists():
        must(read_json(path) == value, 78, f"{path.name} 已存在，拒绝覆盖")
        yield
        return
    anchor = path.with_suffix(".lock.json")
    must(not anchor.exists(), 78, "已锁定的原始判据缺失，不能重新提交")
    write_json_atomic(path, value)
    original = path.read_bytes()
    try:
        yield
    finally:
        if (not anchor.exists() and not path.is_symlink() and path.is_file()
                and path.read_bytes() == original):
            path.unlink()


def _check_tool(root, values):
    mode = values["mode"]
    valid = {"freeze": {"plan"}, "precheck": {"ticket", "work_note"}, "verify": {"ticket", "challenge", "no_fail_fast"},
             "auto_low": {"review_on_pass", "no_fail_fast"}, "reuse": {"reuse_key"}}
    must(values.keys() <= valid[mode] | {"round", "mode"}, 2, "当前检查模式不接受所传参数")
    args = Namespace(root=root, round=values["round"], freeze=mode == "freeze", precheck=mode == "precheck",
                     auto_low=mode == "auto_low", no_fail_fast=values.get("no_fail_fast", False))
    if mode == "reuse":
        args.reuse_key = values.get("reuse_key")
        must(args.reuse_key, 2, "缺少 reuse_key")
        return cmd_check(args)
    rdir = root / "3_runs" / args.round
    with checked_round(root, rdir):
        submission = None
        if mode == "freeze" and "plan" in values:
            must(not (rdir / "verification.lock.json").exists(), 51, "计划已冻结")
            submission = (rdir / "verification.json", values["plan"])
        if mode in ("precheck", "verify"):
            role = "work" if args.precheck else "check"
            must(read_dispatch(rdir, role) and values.get("ticket") == _ticket(rdir, role),
                 93, "派工凭据缺失或已过期")
            work = read_dispatch(rdir, "work")
            if args.precheck:
                if "work_note" in values:
                    must(values["work_note"].strip() and not (rdir / "work.md").exists(),
                         93, "需提供交接说明且不可覆盖已有 work.md")
            else:
                check = read_dispatch(rdir, "check")
                args.work_agent, args.work_dispatch = work["agent"], work["dispatch_id"]
                args.check_agent, args.check_dispatch = check["agent"], check["dispatch_id"]
                if "challenge" in values:
                    must(re.fullmatch("[a-f0-9]{32}", args.check_dispatch), 93, "派工记录无效")
                    submission = (rdir / "evidence" / f"challenge-{args.check_dispatch}.json", values["challenge"])
        if submission:
            with _submission(*submission):
                result = _check_current(root, rdir, args)
            manual = result.get("probes", {}).get("details", {}).get("manual")
            if not result.get("ok") and not submission[0].exists() and not manual:
                result["next_action"] = "correct_plan" if args.freeze else "correct_challenge"
        else:
            result = _check_current(root, rdir, args)
        if result.get("ok") and mode == "precheck" and "work_note" in values:
            note = "\n".join("> " + line for line in values["work_note"].splitlines())
            write_atomic(rdir / "work.md",
                         f"work_agent：{work['agent']}\nartifact_sha：{result['artifact_sha']}\n\n{note}\n")
            return {"ok": True, "round": args.round, "submitted": True, "next_action": result["next_action"]}
        if result.get("fastpass") and values.get("review_on_pass"):
            clear_sha_cache()
            review = _create_review(root, Namespace(round=args.round, kind="PASS"))
            return {"ok": True, "fastpass": True, "probes": result["probes"],
                    **review, "next_action": "wait_human_in_chat"}
        if mode in ("verify", "auto_low"):
            machine = result.get("machine_verify") or {}
            compact = {k: result[k] for k in ("ok", "round", "probes", "fastpass", "needs_llm_check", "reasons",
                                              "next_action", "guidance")
                       if k in result}
            compact["machine"] = {k: machine[k] for k in ("verdict", "requirements", "error") if k in machine}
            if mode == "verify":
                compact.update(check_agent=args.check_agent, artifact_sha=result["seal"]["artifact_sha"])
            if not result["ok"]:
                compact["errors"] = (result.get("admit") or {}).get("errors", []) + (result.get("evidence") or {}).get("errors", [])
                failures = [(k, v) for k, v in machine.get("checks", {}).items() if v["status"] != "PASS"]
                compact["failure_count"] = len(failures)
                compact["failures"] = {
                    k: v["status"] if v.get("heldout") else (v.get("failure_summary") or v["status"])[:500]
                    for k, v in failures[:4]
                }
                if result.get("seal") and not result["seal"]["sealed"]:
                    compact["errors"].append("候选封存校验未通过")
            return compact
        return result


def invoke(root: Path, name: str, values: dict) -> dict:
    _validate(name, values)
    if name == "workcheck_status":
        return _status(root)
    if name == "workcheck_dispatch":
        return _dispatch_tool(root, values)
    if name == "workcheck_check":
        return _check_tool(root, values)
    args = Namespace(root=root, **values)
    if name == "workcheck_review":
        return cmd_review(args)
    if args.action == "resume":
        args.action = None
    return cmd_decide(args)
