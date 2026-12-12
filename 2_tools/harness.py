#!/usr/bin/env python3
"""Harness deterministic engine (5 internal commands: status / dispatch / check / review / decide).

Humans interact only in chat via `/workcheck`; Agents call this script for all
deterministic hashing, intent gating, scaffolding, concurrent tiered verification,
human-first review rendering, and two-phase atomic release. Python 3.9+ stdlib only.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

_TOOLS_DIR = str(Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from harness_lib import (  # noqa: E402, F401
    CHECK_FINAL_KINDS,
    CHECK_VERDICTS,
    FINAL_KINDS,
    ORACLE_TIERS,
    PROTOCOL,
    REVIEW_KINDS,
    RISK_TIERS,
    TIER_RANK,
    TRUTH_STRINGS,
    VERIFY_EVIDENCE_FILES,
    VERIFY_TOOLS,
    HarnessError,
    _check_input_freshness,
    _evaluate_round_check,
    _execute_release_from_claim,
    _find_round_for_review,
    _scaffold_next_round,
    _v_below,
    _v_evidence_hashes,
    _v_fingerprint,
    _v_frozen_state,
    _v_load_plan,
    _v_require,
    _v_run_check,
    _v_strings,
    _v_summarize,
    _v_tool_result,
    artifact_manifest,
    check_assignment_admit,
    claim_review,
    clear_sha_cache,
    cmd_check,
    cmd_decide,
    cmd_dispatch,
    cmd_review,
    cmd_status,
    diff_round_artifacts,
    diff_round_line_stats,
    ensure_decision_free,
    evidence_key,
    extract_failure_keys,
    extract_reject_feedback,
    extract_unresolved_u,
    final_review_id,
    finalize_outcome,
    gate_block_review_id,
    intent_ack_path,
    is_intent_confirmed,
    latest_verify_summary,
    locked,
    lookup_ancestor_evidence,
    make_identity,
    must,
    parse_evidence_index,
    parse_fields,
    processed_requirements,
    raw_inputs,
    raw_prefix,
    read_agent,
    read_dispatch,
    read_intent_ack,
    read_json,
    read_text,
    record_agent,
    render_decision_md,
    reset_review_entry,
    review_body,
    round_dirs,
    run_verify_action,
    sha_bytes,
    sha_file,
    sha_text,
    strip_html_comments,
    suggest_risk_tier,
    utc_now,
    verifier_fingerprint,
    verify_evidence_index,
    write_atomic,
    write_intent_ack,
    write_json_atomic,
    write_text,
)


def build_parser():
    p = argparse.ArgumentParser(prog="harness.py", description="Agent Harness internal deterministic engine")
    p.add_argument("--root", default=".", help="task workspace root")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="derive current stage and next action")

    sp = sub.add_parser("check", help="admit + seal + tiered verify + evidence check")
    sp.add_argument("--round", required=True)
    sp.add_argument("--freeze", action="store_true", help="freeze verification.json before work")
    sp.add_argument("--precheck", action="store_true", help="Work L0 precheck (admit + non-heldout T0 + artifact_sha)")
    sp.add_argument("--auto-low", dest="auto_low", action="store_true", help="low-risk deterministic fast-pass or escalation")
    sp.add_argument("--mode-sensitive", action="store_true")
    sp.add_argument("--no-fail-fast", dest="no_fail_fast", action="store_true")
    sp.add_argument("--work-agent", dest="work_agent")
    sp.add_argument("--check-agent", dest="check_agent")
    sp.add_argument("--work-dispatch", dest="work_dispatch")
    sp.add_argument("--check-dispatch", dest="check_dispatch")
    sp.add_argument("--reuse-key", dest="reuse_key")

    sp = sub.add_parser("dispatch", help="generate Work/Check subagent handoff (supports --init for Work)")
    sp.add_argument("--round", required=False, help="target round (optional when --role work --init)")
    sp.add_argument("--role", required=True, choices=["work", "check"])
    sp.add_argument("--session-id", help="host-supplied worker or reviewer session ID (stored as a digest)")
    sp.add_argument("--init", action="store_true", help="auto-scaffold next round, copy parent artifact & compute SHAs")
    sp.add_argument("--risk-tier", dest="risk_tier", default="auto", choices=["auto", *RISK_TIERS])
    sp.add_argument("--goal", default="", help="short round goal for auto-generated assignment.md")
    sp.add_argument("--force", action="store_true", help="allow re-dispatching")

    sp = sub.add_parser("review", help="generate human-first 4_review/REVIEW.md")
    sp.add_argument("--round", required=True)
    sp.add_argument("--kind", required=True, choices=sorted(REVIEW_KINDS))

    sp = sub.add_parser("decide", help="confirm intent, record chat decision, or publish release")
    sp.add_argument("--action", choices=["confirm", "approve", "reject", "stale"])
    sp.add_argument("--intent-id", help="confirm the exact task and filename presented by status")
    sp.add_argument("--review-id", help="only act on the review shown in this conversation")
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
