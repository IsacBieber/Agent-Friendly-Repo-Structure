"""End-to-end regression cases for the five public harness commands."""

import contextlib
import io
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import harness as h  # noqa: E402
from harness_lib import probes, review, verify  # noqa: E402


class RoundTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name).resolve()
        self.raw = self.root / "1_input/raw.md"
        self.proc = self.root / "1_input/processed.md"
        h.write_text(self.raw, "## Input 001\nReturn 42.\n")
        h.write_text(self.proc, "# 项目：answer\n已处理至：Input 001\n- [R1][ACTIVE] Return 42.\n")

    def cli(self, *args, success=True):
        output = io.StringIO()
        h.clear_sha_cache()
        with contextlib.redirect_stdout(output):
            code = h.main(["--root", str(self.root), *args])
        data = json.loads(output.getvalue())
        self.assertEqual(code == 0, success, (args, data))
        return data

    def begin(self, *options):
        self.cli("decide", "--action", "confirm")
        self.dispatch = self.cli("dispatch", "--init", "--role", "work", *options)
        self.name = self.dispatch["round"]
        self.rdir = self.root / "3_runs" / self.name

    def plan(self, *, heldout=False, expected=None, reusable=False, fresh=False, overrides=None, valid=True,
             controls=None):
        command = (
            "from pathlib import Path; "
            "p=Path('3_runs/count'); p.write_text((p.read_text() if p.exists() else '')+'x'); "
            "folder=sorted(Path('3_runs').glob('round_*'))[-1]; "
            "import sys; sys.stdout.buffer.write((folder/'artifact/answer.txt').read_bytes())"
        )
        plan = {
            "requirements": {"R1": "behavior"},
            "controls": controls if controls is not None else {
                "R1": {"source": "Return 42.", "target": "artifact/answer.txt", "bad": "41\n", "check": "answer"},
            },
            "candidate_files": [f"3_runs/{self.name}/artifact/answer.txt"],
            "checks": [{
                "id": "answer", "tool": "cmd", "requirements": ["R1"],
                "heldout": heldout, "basis": "The answer should equal the reference.",
                "argv": ["{python}", "-c", command],
                "watch_paths": ["./answer.txt"] if reusable else [],
                "fresh": fresh,
                **({"expect_stdout_equals": "42\n"} if expected is None else {"expect_stdout_contains": expected}),
            }],
        }
        if overrides:
            plan["checks"][0].update(overrides)
        h.write_json_atomic(self.rdir / "verification.json", plan)
        return self.cli("check", "--round", self.name, "--freeze", success=valid)

    def work(self, answer="42\n"):
        h.write_text(self.rdir / "artifact/answer.txt", answer)
        self.seal = self.cli("check", "--round", self.name, "--precheck")["artifact_sha"]
        h.write_text(self.rdir / "work.md",
                     f"work_agent：{self.dispatch['agent']}\nartifact_sha：{self.seal}\n")

    def fastpass(self, **options):
        self.begin()
        self.plan(**options)
        self.work()
        result = self.cli("check", "--round", self.name, "--auto-low")
        self.assertTrue(result["fastpass"])
        return result

    def ready(self):
        self.fastpass()
        return self.cli("review", "--round", self.name, "--kind", "PASS")

    def challenge(self, **changes):
        return {"R1": {"source": "Return 42.", "risk": "Partial matches can accept 142.",
                       "target": "artifact/answer.txt", "bad": "142\n", "equals": "42\n", **changes}}

    def check_as_reviewer(self, success=True, checker=None, challenge=None):
        if checker is None:
            checker = self.cli("dispatch", "--role", "check", "--round", self.name)
        h.write_json_atomic(self.root / checker["challenge_path"], self.challenge() if challenge is None else challenge)
        result = self.cli("check", "--round", self.name,
                          "--work-agent", self.dispatch["agent"], "--check-agent", checker["agent"],
                          "--work-dispatch", self.dispatch["dispatch_id"], "--check-dispatch", checker["dispatch_id"],
                          success=success)
        h.write_text(self.rdir / "check.md",
                     f"结论：{result['machine_verify']['verdict']}\ncheck_agent：{checker['agent']}\n"
                     f"artifact_sha：{self.seal}\n")
        return result

    def test_host_session_binding_and_redaction(self):
        self.begin("--session-id", "worker-session-id")
        self.plan()
        self.work()
        args = ("dispatch", "--role", "check", "--round", self.name)
        self.cli(*args, "--session-id", "worker-session-id", success=False)
        self.cli(*args, success=False)
        checker = self.cli(*args, "--session-id", "reviewer-session-id")
        for dispatch in self.rdir.glob("evidence/dispatch_*.json"):
            self.assertNotIn("-session-id", h.read_text(dispatch))
        self.check_as_reviewer(checker=checker)
        self.cli("review", "--round", self.name, "--kind", "PASS")
        self.assertIn("不同会话", h.read_text(self.root / "4_review/REVIEW.md"))
        path = self.rdir / "evidence/dispatch_check.json"
        h.write_json_atomic(path, {**h.read_json(path), "session_sha": h.sha_text("changed")})
        self.cli("decide", "--action", "approve", success=False)

    def test_check_dispatch_bound_to_candidate(self):
        self.begin()
        self.plan()
        self.work()
        checker = self.cli("dispatch", "--role", "check", "--round", self.name)
        self.work("42 changed\n")
        self.cli("check", "--round", self.name, "--work-agent", self.dispatch["agent"],
                 "--check-agent", checker["agent"], "--work-dispatch", self.dispatch["dispatch_id"],
                 "--check-dispatch", checker["dispatch_id"], success=False)
        self.assertFalse((self.root / "3_runs/count").exists())
        self.cli("check", "--round", self.name, "--auto-low", success=False)
        self.work()
        replacement = self.cli("dispatch", "--role", "check", "--round", self.name, "--force")
        self.check_as_reviewer(checker=replacement)

    def test_stdout_strict_match_and_command_record(self):
        self.begin()
        self.plan(expected="", valid=False)
        self.plan(overrides={"expect_stdout_equal": "42"}, valid=False)
        self.plan(expected="42", overrides={"expect_stdout_equals": "42"}, valid=False)
        self.plan(expected="", overrides={
            "expect_stdout_equals": "42\n",
            "argv": ["{python}", "-c", "from pathlib import Path\n"
                     f"print(Path('3_runs/{self.name}/artifact/answer.txt').read_text().strip())"],
        })
        self.work("142\n")
        fail = self.cli("check", "--round", self.name, "--auto-low", success=False)
        self.assertEqual(fail["machine_verify"]["verdict"], "FAIL")
        self.work()
        self.assertTrue(self.cli("check", "--round", self.name, "--auto-low")["fastpass"])
        self.cli("review", "--round", self.name, "--kind", "PASS")

    def test_streamed_stdout_rules(self):
        log = self.root / "stdout.log"
        def match(**rule):
            return verify._v_tool_result("cmd", self.root, 0, rule)[0]
        data = "a" * 65535 + "严谨\r\n"
        log.write_bytes(data.encode())
        self.assertEqual(match(expect_stdout_contains=["a严谨", "谨\n"]), "PASS")
        self.assertEqual(match(expect_stdout_equals=data.replace("\r", "")), "PASS")
        self.assertEqual(match(expect_stdout_equals=data.rstrip()), "FAIL")
        self.assertEqual(match(expect_stdout_equals=""), "FAIL")
        log.write_bytes(b"")
        self.assertEqual(match(expect_stdout_equals=""), "PASS")
        log.write_bytes(b"\xff")
        self.assertEqual(match(expect_stdout_equals="\ufffd"), "CHECK_ERROR")

    def test_junit_checks_each_suite_and_exit_code(self):
        cases = [
            ('<testsuite tests="99"><testcase/></testsuite>', 0, "CHECK_ERROR"),
            ('<testsuite tests="x"/>', 0, "CHECK_ERROR"),
            ('<testsuite><testcase/></testsuite>', 1, "CHECK_ERROR"),
            ('<testsuite><testcase><error/></testcase></testsuite>', 1, "CHECK_ERROR"),
            ('<testsuite><testcase><failure/><skipped/></testcase></testsuite>', 1, "CHECK_ERROR"),
            ('<testsuite><testcase><x:failure xmlns:x="x"/></testcase></testsuite>', 0, "CHECK_ERROR"),
            ('<testsuite tests="0"/>', 5, "UNVERIFIED"),
            ('<testsuite><testcase><skipped/></testcase></testsuite>', 0, "UNVERIFIED"),
            ('<testsuite><testcase><failure/></testcase></testsuite>', 1, "FAIL"),
            ('<testsuites tests="2"><testsuite tests="1"><testcase/></testsuite>'
             '<testsuite tests="1"><testcase/></testsuite></testsuites>', 0, "PASS"),
            ('<testsuites tests="2"><testsuite tests="2"><testcase/></testsuite>'
             '<testsuite tests="0"><testcase/></testsuite></testsuites>', 0, "CHECK_ERROR"),
            ('<testsuites><testsuite><testcase/></testsuite>', 0, "CHECK_ERROR"),
        ]
        for body, rc, expected in cases:
            with self.subTest(body=body, rc=rc):
                h.write_text(self.root / "report.xml", body)
                self.assertEqual(verify._v_tool_result("junit", self.root, rc)[0], expected)

    def test_junit_failure_excerpt_is_bounded(self):
        case = '<testcase name="columns"><failure message="mismatch">expected ABC</failure></testcase>'
        h.write_text(self.root / "report.xml", "<testsuite>" + case * 100 + "</testsuite>")
        details = []
        status, note = verify._v_tool_result("pytest", self.root, 1, details=details)
        self.assertEqual(status, "FAIL")
        self.assertEqual(len(details), 8)
        message = verify._v_failure_summary("pytest", self.root, status, note, details)
        self.assertIn("100 test cases failed", message)
        self.assertIn("expected ABC", message)

    def test_late_reply_cannot_decide_a_new_review(self):
        old = self.ready()["review_id"]
        self.cli("decide", "--action", "stale", "--review-id", old)
        current = self.ready()["review_id"]
        self.assertNotEqual(old, current)
        for action in ("approve", "reject", "stale"):
            result = self.cli("decide", "--action", action, "--review-id", old, success=False)
            self.assertEqual(result["code"], 82)
            self.assertEqual(self.cli("status")["review_id"], current)
        self.assertEqual(h.read_text(self.raw), "## Input 001\nReturn 42.\n")
        result = self.cli("decide", "--action", "approve", "--review-id", current)
        self.assertEqual(result["outcome"], "APPROVED")

    def test_pending_and_published_evidence_is_read_only(self):
        rid = self.ready()["review_id"]
        index = self.rdir / "evidence/index.md"
        original = index.read_bytes()
        self.cli("dispatch", "--role", "work", "--init", success=False)
        for stage in ("WAIT_HUMAN", "RELEASED"):
            self.cli("check", "--round", self.name, "--auto-low", success=False)
            self.cli("dispatch", "--role", "check", "--round", self.name, "--force", success=False)
            self.assertEqual(index.read_bytes(), original)
            self.assertEqual(self.cli("status")["stage"], stage)
            if stage == "WAIT_HUMAN":
                self.cli("decide", "--action", "approve", "--review-id", rid)
        old = self.name
        self.begin()
        self.cli("check", "--round", old, "--auto-low", success=False)
        self.assertEqual(h.read_text(self.root / "3_runs/count"), "x")

    def test_round_trip_and_terminal_status(self):
        self.ready()
        released = self.cli("decide", "--action", "approve")
        self.assertEqual(released["release"], "5_release/release_001")
        self.assertEqual(h.read_text(self.root / released["release"] / "artifact/answer.txt"), "42\n")
        self.assertEqual(h.read_text(self.root / "3_runs/count"), "x")
        self.assertEqual(self.cli("status")["stage"], "RELEASED")

    def test_raw_edit_requires_confirmation_again(self):
        self.cli("decide", "--action", "confirm")
        h.write_text(self.raw, "## Input 001\nReturn 43.\n")
        self.cli("dispatch", "--init", "--role", "work", success=False)
        self.assertFalse(h.round_dirs(self.root))

    def test_invalid_requirements_leave_no_partial_round(self):
        h.write_text(self.proc, "已处理至：Input 001\nNo active requirements.\n")
        self.cli("decide", "--action", "confirm")
        self.cli("dispatch", "--init", "--role", "work", success=False)
        self.assertFalse(h.round_dirs(self.root))

    def test_gate_precedes_work_even_if_low_requested(self):
        h.write_text(self.proc, h.read_text(self.proc) + "risk_tier：high\n")
        self.cli("decide", "--action", "confirm")
        result = self.cli("dispatch", "--init", "--role", "work", "--risk-tier", "low")
        rd = self.root / "3_runs" / result["round"]
        self.assertFalse((rd / "evidence/dispatch_work.json").exists())
        self.assertEqual(self.cli("status")["stage"], "GATE")
        h.write_text(rd / "gate.md", "结论：ADMIT\ninput_sha：stale\n")
        self.cli("dispatch", "--round", rd.name, "--role", "work", success=False)
        h.write_text(rd / "gate.md", f"结论：ADMIT\ninput_sha：{h.sha_file(rd / 'input.md')}\n")
        self.assertIn("prompt", self.cli("dispatch", "--round", rd.name, "--role", "work"))

    def test_recompiled_input_cannot_approve_old_review(self):
        self.ready()
        h.write_text(self.raw, h.read_text(self.raw) + "## Input 002\nReturn 43.\n")
        h.write_text(self.proc, "已处理至：Input 002\n- [R1][ACTIVE] Return 43.\n")
        self.cli("decide", "--action", "confirm")
        self.cli("decide", "--action", "approve", success=False)
        self.assertFalse((self.root / "5_release/release_001").exists())

    def test_evidence_change_blocks_approval_and_allows_reject(self):
        self.ready()
        log = next(self.rdir.glob("evidence/run-*/answer/stdout.log"))
        h.write_text(log, "changed\n")
        self.cli("decide", "--action", "approve", success=False)
        self.assertFalse((self.root / "5_release/release_001").exists())
        self.cli("decide", "--action", "reject", "--feedback", "Please verify again.")
        self.assertEqual(h.read_text(self.raw).count("## Input 002"), 1)

    def test_invalid_work_seal_does_not_run_checks(self):
        self.begin()
        self.plan()
        self.work()
        h.write_text(self.rdir / "artifact/answer.txt", "other")
        self.cli("check", "--round", self.name, "--auto-low", success=False)
        self.assertFalse((self.root / "3_runs/count").exists())

    def test_heldout_failure_does_not_disclose_expected_value_to_work(self):
        self.begin()
        self.plan(heldout=True, expected="hidden-reference")
        self.work()
        self.assertFalse((self.root / "3_runs/count").exists())
        self.check_as_reviewer(success=False)
        self.assertEqual(h.read_text(self.root / "3_runs/count"), "x")
        check = self.rdir / "check.md"
        h.write_text(check, h.read_text(check) + "未通过项：hidden-reference\nfailure_key：hidden-reference\n")
        work = self.cli("dispatch", "--init", "--role", "work")
        self.assertNotIn("hidden-reference", work["prompt"])
        assignment = self.root / "3_runs" / work["round"] / "assignment.md"
        self.assertNotIn("hidden-reference", h.read_text(assignment))
        self.assertIn("盲测", work["prompt"])

    def test_modified_frozen_plan_cannot_run_during_precheck(self):
        self.begin()
        self.plan(heldout=True)
        path = self.rdir / "verification.json"
        plan = h.read_json(path)
        plan["checks"][0].update(heldout=False, tier="T0_static")
        h.write_json_atomic(path, plan)
        self.cli("check", "--round", self.name, "--precheck", success=False)
        self.assertFalse((self.root / "3_runs/count").exists())

    def test_rework_stops_at_same_failure(self):
        for _ in range(2):
            self.begin()
            self.plan()
            self.work("41\n")
            self.check_as_reviewer(success=False)
            check = self.rdir / "check.md"
            h.write_text(check, h.read_text(check) + "failure_key：wrong-answer\n")
        self.assertEqual(self.cli("status")["stage"], "BLOCKED_STALL")
        self.cli("dispatch", "--init", "--role", "work", success=False)
        self.assertEqual(len(h.round_dirs(self.root)), 2)
        report = self.cli("review", "--round", self.name, "--kind", "BLOCKED_STALL")
        self.assertNotIn("通过**", report["chat_summary"])
        self.cli("decide", "--action", "approve", success=False)
        self.assertEqual(h.parse_fields(h.read_text(self.root / "4_review/decision.md"))["决策"], "PENDING")

    def test_evidence_uses_bound_receipt_instead_of_directory_time(self):
        self.fastpass()
        original = next(self.rdir.glob("evidence/run-*/receipt.json"))
        extra = self.rdir / "evidence/run-spare/receipt.json"
        h.write_json_atomic(extra, {})
        self.assertEqual(h.latest_verify_summary(self.root, self.rdir)["verdict"], "PASS")
        h.write_text(original, h.read_text(original) + " ")
        self.cli("review", "--round", self.name, "--kind", "PASS", success=False)

    def test_reuse_requires_unchanged_watched_content_and_honors_fresh(self):
        self.fastpass(reusable=True)
        reused = self.fastpass(reusable=True)
        self.assertEqual(reused["machine_verify"]["checks"]["answer"]["reused_from"], "round_001")
        self.assertEqual(h.read_text(self.root / "3_runs/count"), "x")
        self.fastpass(reusable=True, fresh=True)
        self.assertEqual(h.read_text(self.root / "3_runs/count"), "xx")
        self.fastpass(reusable=True)
        self.begin()
        self.plan(reusable=True)
        self.work("41\n")
        result = self.cli("check", "--round", self.name, "--auto-low", success=False)
        self.assertEqual(result["machine_verify"]["verdict"], "FAIL")

    def test_unknown_watch_path_never_reuses_a_pass(self):
        typo = {"watch_paths": ["./answr.txt"]}
        self.fastpass(overrides=typo)
        self.begin()
        self.plan(overrides=typo)
        self.work("41\n")
        result = self.cli("check", "--round", self.name, "--auto-low", success=False)
        self.assertEqual(result["machine_verify"]["verdict"], "FAIL")
        self.assertEqual(h.read_text(self.root / "3_runs/count"), "xx")

    def test_basis_and_exact_output_changes_invalidate_reuse(self):
        self.fastpass(reusable=True)
        self.fastpass(reusable=True, overrides={"basis": "New acceptance rule"})
        self.assertEqual(h.read_text(self.root / "3_runs/count"), "xx")
        self.fastpass(reusable=True, expected="", overrides={"expect_stdout_equals": "42\n"})
        self.begin()
        self.plan(reusable=True, expected="", overrides={"expect_stdout_equals": "42"})
        self.work()
        result = self.cli("check", "--round", self.name, "--auto-low", success=False)
        self.assertEqual(result["machine_verify"]["verdict"], "FAIL")
        self.assertEqual(h.read_text(self.root / "3_runs/count"), "xxxx")

    def test_watch_index_matches_only_declared_files_and_directories(self):
        files = {"3_runs/round_002/artifact/src/answer.txt": "sha", "external/demo.py": "sha"}
        tracked = verify._candidate_map("round_002", files)
        known = verify._reusable_watches("round_002", tracked, {"src/other.txt"})
        for path in ("./src/answer.txt", "external", "external/demo.py"):
            self.assertTrue(verify._watch_is_covered(path, known))
        for path in ("src", "src/other.txt", "typo", "../src", "external/*.py", "external/demo"):
            self.assertFalse(verify._watch_is_covered(path, known))

    def test_unwatched_artifact_and_helper_invalidate_cache(self):
        for external in (False, True):
            with self.subTest(external=external):
                command = ("from pathlib import Path; "
                           "p=sorted(Path('3_runs').glob('round_*'))[-1]/'artifact'; "
                           + ("b=Path('bonus.txt'); " if external else "b=p/'bonus.txt'; ")
                           + "print(int((p/'answer.txt').read_text())+(int(b.read_text()) if b.exists() else 0))")
                for value in ("0", "1"):
                    self.begin()
                    self.plan(reusable=True, overrides={"argv": ["{python}", "-c", command],
                                                       "expect_stdout_equals": "42\n"})
                    h.write_text((self.root if external else self.rdir / "artifact") / "bonus.txt", value)
                    self.work()
                    # Extra artifacts require independent review even when the command passes.
                    result = self.check_as_reviewer(success=value == "0")
                    check = result["machine_verify"]["checks"]["answer"]
                    self.assertNotIn("reused_from", check)
                    self.assertEqual(check["status"], "PASS" if value == "0" else "FAIL")

    def test_reused_evidence_cannot_outlive_undeclared_input_change(self):
        self.fastpass(reusable=True)
        result = self.fastpass(reusable=True)
        self.assertIn("reused_from", result["machine_verify"]["checks"]["answer"])
        h.write_text(self.root / "new_helper.py", "value = 9\n")
        self.cli("review", "--round", self.name, "--kind", "PASS", success=False)

    def test_explicit_evidence_key_obeys_dependency_changes(self):
        self.fastpass(reusable=True)
        key = h.parse_evidence_index(self.rdir / "evidence/index.md")[0]["evidence_key"]
        self.begin()
        self.plan(reusable=True)
        self.work()
        args = ("check", "--round", self.name, "--reuse-key", key)
        self.assertTrue(self.cli(*args)["reused"])
        h.write_text(self.root / "helper.ini", "mode = strict")
        self.assertFalse(self.cli(*args)["reused"])

    def test_pytest_control_must_report_assertion_not_exception(self):
        report = self.root / "report.xml"
        for body, expected in [
            ('<failure message="assert 41 == 42"/>', True),
            ('<failure message="ValueError: invalid integer"/>', False),
            ('<failure type="AssertionError"/><skipped/>', False),
        ]:
            h.write_text(report, f"<testsuite><testcase>{body}</testcase></testsuite>")
            self.assertEqual(probes._assertion_failed(report), expected)

    def test_constant_check_and_negative_crash_never_fastpass(self):
        for script, status in [
            ("print(42)", "NEGATIVE_ACCEPTED"),
            ("from pathlib import Path; p=sorted(Path('3_runs').glob('round_*'))[-1]; "
             "assert int((p/'artifact/answer.txt').read_text()) == 42; print(42)", "CONTROL_ERROR"),
        ]:
            with self.subTest(status=status):
                self.begin()
                self.plan(overrides={"argv": ["{python}", "-c", script], "expect_stdout_equals": "42\n"})
                self.work()
                answer = self.rdir / "artifact/answer.txt"
                before = answer.read_bytes()
                result = self.cli("check", "--round", self.name, "--auto-low", success=False)
                self.assertEqual(result["machine_verify"]["verdict"], "PASS")
                self.assertEqual(result["probes"]["results"]["control-R1"], status)
                self.assertTrue(result["needs_llm_check"])
                self.assertEqual(answer.read_bytes(), before)
                self.assertFalse((self.rdir / "check.md").exists())

    def test_weak_or_unanchored_expectation_requires_independent_check(self):
        for opts in ({"expected": "42"}, {"controls": {}}, {"overrides": {"expect_stdout_equals": "142\n\n"}}):
            self.begin()
            self.plan(**opts)
            self.work("142\n")
            result = self.cli("check", "--round", self.name, "--auto-low", success=False)
            self.assertFalse(result["fastpass"])
            self.assertTrue(result["needs_llm_check"])
            self.assertFalse((self.root / "3_runs/count").exists())

    def test_fastpass_must_verify_the_delivered_text_not_just_transformed_stdout(self):
        for value in ("142\n", " 42\n", "42\n\n"):
            with self.subTest(value=value):
                self.begin()
                self.plan(overrides={"argv": ["{python}", "-c",
                    "from pathlib import Path; import sys; print(Path(sys.argv[1]).read_text().strip()[-2:])",
                    f"3_runs/{self.name}/artifact/answer.txt"]})
                self.work(value)
                result = self.cli("check", "--round", self.name, "--auto-low", success=False)
                self.assertEqual(result["machine_verify"]["verdict"], "PASS")
                self.assertEqual(result["probes"]["direct"]["R1"], "TEXT_MISMATCH")
                self.assertTrue(result["needs_llm_check"])
                self.assertFalse((self.rdir / "check.md").exists())

    def test_fastpass_cannot_use_a_superseded_quote_or_a_substring(self):
        for original, current, cite in [
            ("Return 42.", "Return 43.", "Return 42."),
            ("Return 42.", "Return 42.5.", "42"),
            ("Return 42.", "Return -42.", "42"),
            ("Return 42.", "Return 142.", "42"),
        ]:
            with self.subTest(current=current):
                h.write_text(self.raw, f"## Input 001\n{original}\n## Input 002\n{current}\n")
                h.write_text(self.proc, f"已处理至：Input 002\n- [R1][ACTIVE] {current} 来源：Input 002\n")
                self.begin()
                self.plan(controls={"R1": {"source": cite, "target": "artifact/answer.txt",
                                          "bad": "41\n", "check": "answer"}})
                self.work()
                result = self.cli("check", "--round", self.name, "--auto-low", success=False)
                self.assertFalse(result["fastpass"])
                self.assertFalse((self.root / "3_runs/count").exists())

    def test_unchecked_extra_artifact_escalates_even_below_file_limit(self):
        self.begin()
        self.plan()
        h.write_text(self.rdir / "artifact/other.txt", "unverified")
        self.work()
        result = self.cli("check", "--round", self.name, "--auto-low", success=False)
        self.assertTrue(result["needs_llm_check"])
        self.assertFalse((self.root / "3_runs/count").exists())
        self.assertFalse((self.rdir / "check.md").exists())

    def test_duplicate_and_malformed_requirement_ids_cannot_silently_disappear(self):
        original = h.read_text(self.proc)
        for line in ("- [R1][ACTIVE] Another", "- [R1][SUPERSEDED by R2] Changed",
                     "- [R2][ACTVE] Missing", "- [R2][ACTIVE] ", "- [R02][ACTIVE] Ambiguous"):
            with self.subTest(line=line):
                h.write_text(self.proc, original + line + "\n")
                self.cli("decide", "--action", "confirm", success=False)
                self.assertFalse((self.root / "1_input/intent_ack.json").exists())
                self.assertFalse(h.round_dirs(self.root))

    def test_independent_counterexample_overrules_green_machine_and_handwritten_pass(self):
        self.begin()
        self.plan(expected="42")
        self.work("142\n")
        result = self.check_as_reviewer(success=False)
        self.assertEqual(result["machine_verify"]["verdict"], "PASS")
        self.assertEqual(result["probes"]["results"]["review-R1"], "CANDIDATE_EQUALS_NEGATIVE")
        # The helper deliberately writes the primary test's PASS even when the probe fails.
        self.assertEqual(h.parse_fields(h.read_text(self.rdir / "check.md"))["结论"], "PASS")
        failure = self.cli("review", "--round", self.name, "--kind", "PASS", success=False)
        self.assertEqual(failure["code"], 78)

    def test_reviewer_can_catch_wrong_answer_outside_the_prepared_negative(self):
        self.begin()
        self.plan(expected="42", controls={})
        self.work("420\n")
        result = self.check_as_reviewer(success=False)
        self.assertEqual(result["machine_verify"]["verdict"], "PASS")
        self.assertEqual(result["probes"]["results"]["review-R1"], "EXPECTED_RESULT_MISMATCH")

    def test_blocked_report_does_not_mistake_weak_test_for_success(self):
        self.begin()
        self.plan(overrides={"argv": ["{python}", "-c", "print(42)"], "expect_stdout_equals": "42\n"})
        self.work()
        result = self.check_as_reviewer(success=False)
        self.assertEqual(result["probes"]["results"]["control-R1"], "NEGATIVE_ACCEPTED")
        path = self.rdir / "check.md"
        h.write_text(path, h.read_text(path).replace("结论：PASS", "结论：BLOCKED"))
        self.cli("review", "--round", self.name, "--kind", "BLOCKED_CHECK")
        report = h.read_text(self.root / "4_review/REVIEW.md")
        self.assertIn("NEGATIVE_ACCEPTED", report)
        self.assertIn("| R1 | Return 42. | 未通过 |", report)
        self.assertNotIn("无缺口", report)

    def test_reviewer_must_cite_raw_and_supply_distinct_valid_challenge(self):
        self.begin()
        self.plan()
        self.work()
        checker = self.cli("dispatch", "--role", "check", "--round", self.name)
        self.assertEqual(self.cli("status")["next_action"], "prepare_challenge")
        for invalid in ({}, self.challenge(source="invented requirement"), self.challenge(bad="41\n"),
                        self.challenge(target="../input.md"), self.challenge(risk="")):
            result = self.check_as_reviewer(success=False, checker=checker, challenge=invalid)
            self.assertFalse(result["probes"]["ok"])
            self.assertFalse((self.root / "3_runs/count").exists())
        self.check_as_reviewer(checker=checker)
        self.check_as_reviewer(checker=checker, challenge=self.challenge(equals="changed"), success=False)
        self.assertEqual(h.read_text(self.root / "3_runs/count"), "x")

    def test_probe_evidence_and_challenge_are_rechecked_at_approval(self):
        self.begin()
        self.plan()
        self.work()
        reviewer = self.cli("dispatch", "--role", "check", "--round", self.name)
        self.check_as_reviewer(checker=reviewer)
        self.cli("review", "--round", self.name, "--kind", "PASS")
        self.assertIn("复核者另设的判据覆盖 R1", h.read_text(self.root / "4_review/REVIEW.md"))
        request = self.root / reviewer["challenge_path"]
        h.write_json_atomic(request, self.challenge(risk="post hoc"))
        self.cli("decide", "--action", "approve", success=False)
        h.write_json_atomic(request, self.challenge())
        log = next(self.rdir.glob("evidence/probe-*/review-R1/negative/stdout.log"))
        log.write_bytes(b"tampered")
        self.cli("decide", "--action", "approve", success=False)
        self.assertFalse((self.root / "5_release/release_001").exists())

    def test_tampered_parent_is_not_inherited(self):
        self.fastpass()
        h.write_text(self.rdir / "artifact/answer.txt", "tampered\n")
        self.begin()
        self.assertFalse((self.rdir / "artifact/answer.txt").exists())

    def test_independent_check_identity_and_release_chain(self):
        self.ready()
        self.cli("decide", "--action", "approve")
        self.begin()
        self.plan()
        self.work()
        self.check_as_reviewer()
        check = self.rdir / "check.md"
        original = h.read_text(check)
        h.write_text(check, original.replace("check_agent：", "check_agent：wrong-"))
        self.cli("review", "--round", self.name, "--kind", "PASS", success=False)
        h.write_text(check, original)
        self.cli("review", "--round", self.name, "--kind", "PASS")
        result = self.cli("decide", "--action", "approve")
        self.assertEqual(h.read_json(self.root / result["vsa"])["supersedes"], "release_001")
        self.assertEqual(h.read_json(self.root / result["vsa"])["counterexamples"],
                         {"review-R1": "PASS", "control-R1": "PASS"})

    def test_large_change_escalates_before_launch(self):
        self.begin()
        self.plan()
        for i in range(3):
            h.write_text(self.rdir / f"artifact/{i}.txt", "extra\n")
        self.work()
        result = self.cli("check", "--round", self.name, "--auto-low", success=False)
        self.assertTrue(result["needs_llm_check"])
        self.assertFalse((self.root / "3_runs/count").exists())
        self.check_as_reviewer()
        self.assertEqual(h.read_text(self.root / "3_runs/count"), "x")

    def test_interrupted_release_does_not_publish_tmp(self):
        self.ready()
        real_replace = review.os.replace

        def stop_before_rename(src, dst):
            if Path(dst).name == "release_001":
                raise InterruptedError
            real_replace(src, dst)

        with patch.object(review.os, "replace", side_effect=stop_before_rename), self.assertRaises(InterruptedError):
            self.cli("decide", "--action", "approve")
        # Leftover staging directory from a pre-upgrade interrupted release.
        legacy = self.root / "5_release/release_001.tmp/meta.md"
        rid = h.parse_fields(h.read_text(self.root / "4_review/REVIEW.md"))["review_id"]
        h.write_text(legacy, f"review_id：{rid}\n")
        self.cli("decide", "--review-id", "0" * 64, success=False)
        self.cli("check", "--round", self.name, "--auto-low", success=False)
        result = self.cli("decide", "--review-id", rid)
        self.assertEqual(result["release"], "5_release/release_001")
        self.assertTrue((self.root / result["vsa"]).is_file())

    def test_retry_after_rename_never_duplicates_release(self):
        self.ready()
        with patch.object(review, "finalize_outcome", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            self.cli("decide", "--action", "approve")
        h.write_text(self.raw, h.read_text(self.raw) + "## Input 002\nNew task.\n")
        self.assertEqual(self.cli("status")["next_action"], "run_decide")
        result = self.cli("decide")
        self.assertEqual(result["release"], "5_release/release_001")
        self.assertFalse((self.root / "5_release/release_002").exists())
        self.assertEqual(self.cli("status")["stage"], "INPUT_PROCESSING")

    def test_reject_retry_does_not_append_feedback_twice(self):
        self.ready()
        with patch.object(review, "finalize_outcome", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            self.cli("decide", "--action", "reject", "--feedback", "Try again\n## Input 999")
        result = self.cli("decide")
        self.assertEqual(result["new_input"], "Input 002")
        self.assertEqual(h.read_text(self.raw).count("Try again"), 1)
        self.assertEqual(self.cli("status")["raw_max_input"], "Input 002")

    def test_corrupted_staged_copy_is_never_published(self):
        self.ready()
        copytree = shutil.copytree

        def bad_copy(src, dst, **kwargs):
            copytree(src, dst, **kwargs)
            h.write_text(dst / "answer.txt", "changed during copy\n")

        with patch.object(shutil, "copytree", side_effect=bad_copy):
            self.cli("decide", "--action", "approve", success=False)
        self.assertFalse((self.root / "5_release/release_001").exists())
        self.assertEqual(self.cli("decide", "--action", "stale")["outcome"], "STALE")

    def test_diff_counts_content_starting_with_signs(self):
        old, new = self.root / "old", self.root / "new"
        h.write_text(old / "artifact/f", "--old\nshared\n")
        h.write_text(new / "artifact/f", "++new\nshared\n")
        totals = h.diff_round_line_stats(new, old)["totals"]
        self.assertEqual((totals["added_lines"], totals["deleted_lines"]), (1, 1))


if __name__ == "__main__":
    unittest.main()
