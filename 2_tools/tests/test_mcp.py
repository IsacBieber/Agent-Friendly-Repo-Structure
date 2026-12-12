"""Exercise the local MCP wire format, guardrails and bounded probe scheduling."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
from harness_lib import core, probes  # noqa: E402
from workcheck_mcp import Server  # noqa: E402


class RpcTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "中文 task"
        self.raw = self.root / "1_input/raw.md"
        self.processed = self.root / "1_input/processed.md"
        core.write_text(self.raw, "## Input 001\nReturn 42.\n")
        core.write_text(self.processed, "已处理至：Input 001\n- [R1][ACTIVE] Return 42.\n")
        self.server = Server(self.root)

    def call(self, name, ok=True, **fields):
        response = self.server.call("workcheck_" + name, fields)
        data = json.loads(response["content"][0]["text"])
        self.assertEqual(response["isError"], not ok, (name, data))
        return data

    def start(self):
        token = self.call("status")["intent_id"]
        work = self.call("dispatch", role="work", session_id="A", init=True, confirm_intent=token)
        self.rd = work["round"]
        self.rdir = self.root / "3_runs" / self.rd
        self.target = self.rdir / "artifact/answer.txt"
        self.plan = {
            "requirements": {"R1": "behavior"},
            "candidate_files": [self.target.relative_to(self.root).as_posix()],
            "checks": [{"id": "answer", "tool": "cmd", "requirements": ["R1"], "basis": "reference",
                        "argv": ["{python}", "-c", "from pathlib import Path; import sys; "
                                 "print(Path(sys.argv[1]).read_text().strip())",
                                 self.target.relative_to(self.root).as_posix()],
                        "expect_stdout_equals": "42\n"}],
            "controls": {"R1": {"target": "artifact/answer.txt", "source": "Return 42.",
                                "check": "answer", "bad": "41\n"}},
        }
        self.call("check", round=self.rd, mode="freeze", plan=self.plan)
        core.write_text(self.target, "42\n")
        return work

    def submit(self, work):
        res = self.call("check", round=self.rd, mode="precheck", ticket=work["ticket"],
                        work_note="R1 已完成，已自测。")
        self.assertTrue(res["submitted"])

    def test_portable_config_targets_the_requested_task(self):
        commands = []
        for profile in ("mcpServers", "opencode-v2"):
            raw = subprocess.check_output([sys.executable, "-B", str(TOOLS / "workcheck_mcp.py"), "--root",
                                           str(self.root), "--print-config", profile], timeout=20)
            cfg = json.loads(raw)
            if profile == "mcpServers":
                entry = cfg[profile]["workcheck"]
                commands.append([entry["command"], *entry["args"]])
            else:
                commands.append(cfg["mcp"]["servers"]["workcheck"]["command"])
        self.assertEqual(commands[0], commands[1])
        self.assertEqual(commands[0][-2:], ["--root", str(self.root)])
        self.assertFalse((self.root / "2_tools").exists())

    def test_real_stdio_lifecycle_and_recovery_after_bad_request(self):
        def request(i, method, params):
            return json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params})
        payload = [
            request(0, "tools/list", {}),
            request(1, "initialize", {"protocolVersion": "2025-11-25"}),
            '{"jsonrpc":"2.0","method":"notifications/initialized"}',
            request(2, "tools/list", {}),
            "not json",
            request(3, "tools/call", {"name": "other"}),
            request(4, "tools/call", {"name": "workcheck_status", "arguments": {"root": ".."}}),
            request(5, "tools/call", {"name": "workcheck_status"}),
            request(6, "ping", {}),
        ]
        proc = subprocess.run([sys.executable, "-B", str(TOOLS / "workcheck_mcp.py"), "--root", str(self.root)],
                              input=("\n".join(payload) + "\n").encode(), capture_output=True, timeout=30, check=True)
        replies = [json.loads(line) for line in proc.stdout.splitlines()]
        self.assertEqual([r["id"] for r in replies], [0, 1, 2, None, 3, 4, 5, 6])
        self.assertIn("error", replies[0])
        self.assertEqual(replies[1]["result"]["protocolVersion"], "2025-11-25")
        self.assertEqual(len(replies[2]["result"]["tools"]), 5)
        self.assertEqual(replies[3]["error"]["code"], -32700)
        self.assertEqual(replies[4]["error"]["code"], -32602)
        self.assertTrue(replies[5]["result"]["isError"])
        self.assertIn("WAIT_INTENT_CONFIRM", replies[6]["result"]["content"][0]["text"])
        self.assertEqual(replies[7]["result"], {})

    def test_late_intent_and_old_hash_never_confirm_rewritten_text(self):
        old = self.call("status")["intent_id"]
        st = self.processed.stat()
        self.processed.write_bytes(self.processed.read_bytes().replace(b"42", b"43"))
        os.utime(self.processed, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertNotEqual(self.call("status")["intent_id"], old)
        self.call("dispatch", ok=False, role="work", init=True, confirm_intent=old)
        self.assertFalse((self.root / "1_input/intent_ack.json").exists())
        self.assertFalse(core.round_dirs(self.root))

    def test_gate_and_duplicate_init_cannot_skip_review(self):
        core.write_text(self.processed, core.read_text(self.processed) + "risk_tier：high\n")
        token = self.call("status")["intent_id"]
        gate = self.call("dispatch", role="work", init=True, confirm_intent=token)
        self.assertEqual(gate["stage"], "GATE")
        self.assertNotIn("prompt", gate)
        self.call("dispatch", ok=False, role="work", init=True)
        self.call("dispatch", ok=False, role="work", round=gate["round"])
        self.assertEqual(len(core.round_dirs(self.root)), 1)

    def test_shortcut_never_approves_or_rewrites_handoff(self):
        work = self.start()
        self.assertEqual(work["prompt"].count("Return 42."), 1)
        self.call("dispatch", ok=False, role="work", init=True)
        self.call("dispatch", ok=False, role="work", round=self.rd, resume=True, session_id="B")
        saved = self.call("dispatch", role="work", round=self.rd, resume=True, session_id="A")
        self.assertEqual(saved["ticket"], work["ticket"])
        self.call("check", ok=False, mode="precheck", round=self.rd, ticket="stale", work_note="bad")
        self.assertFalse((self.rdir / "work.md").exists())
        self.submit(work)
        self.call("check", ok=False, mode="precheck", round=self.rd, ticket=work["ticket"], work_note="bad")
        review = self.call("check", mode="auto_low", review_on_pass=True, round=self.rd)
        self.assertEqual(self.call("status")["stage"], "WAIT_HUMAN")
        self.call("decide", ok=False, action="approve")
        self.call("decide", ok=False, action="approve", review_id="0"*64)
        self.assertFalse((self.root / "5_release/release_001").exists())
        self.call("decide", action="approve", review_id=review["review_id"])
        self.assertEqual(self.call("status")["stage"], "RELEASED")

    def test_direct_text_review_keeps_independent_verdict_and_user_approval(self):
        name = "结果/答案 (12月) #1 [预览].txt"
        core.write_text(self.processed, core.read_text(self.processed) +
                        f"交付目标：把结果写入文本文件。\n主文件：{name}\n")
        intent = self.call("status")
        self.assertIn("把结果写入文本文件", intent["chat_summary"])
        self.assertIn("答案 (12月)", intent["chat_summary"])
        work = self.call("dispatch", role="work", init=True, session_id="A",
                         confirm_intent=intent["intent_id"], goal="交付文本")
        self.assertIn("交付文本", work["prompt"])
        self.rd = work["round"]
        folder = self.root / "3_runs" / self.rd
        self.call("check", ok=False, mode="precheck", round=self.rd, ticket=work["ticket"], work_note="尚未生成")
        self.assertFalse((folder / "work.md").exists())
        target = folder / "artifact" / name
        core.write_text(target, "42\n")
        self.submit(work)
        self.assertEqual(self.call("status")["next_action"], "dispatch_check")
        checker = self.call("dispatch", role="check", round=self.rd, session_id="B")
        challenge = {"R1": {"source": "Return 42.", "risk": "prefix",
                            "target": "artifact/" + name, "equals": "42\n"}}
        with patch("subprocess.run", side_effect=AssertionError("unexpected child process")):
            result = self.call("check", mode="verify", round=self.rd, ticket=checker["ticket"], challenge=challenge)
        self.assertEqual(result["probes"]["direct"], {"R1": "PASS"})
        self.assertFalse((folder / "check.md").exists())
        core.write_text(folder / "check.md", f"结论：PASS\nartifact_sha：{result['artifact_sha']}\n"
                        f"check_agent：{result['check_agent']}\n")
        review = self.call("review", round=self.rd, kind="PASS")
        self.assertIn(target.as_uri(), review["chat_summary"].splitlines()[0])
        self.assertEqual(review["deliverables"], [str(target)])
        self.assertNotIn("round_001", review["chat_summary"].splitlines()[1])
        self.assertEqual(self.call("status")["chat_summary"], review["chat_summary"])
        self.assertIn("已核验 1 项需求", review["chat_summary"])
        self.assertIn("独立全文核对", core.read_text(self.root / review["review_path"]))
        self.assertFalse((self.root / "5_release/release_001").exists())
        released = self.call("decide", action="approve", review_id=review["review_id"])
        published = self.root / released["release"] / "artifact" / name
        self.assertIn(published.as_uri(), released["chat_summary"].splitlines()[0])
        self.assertEqual(released["deliverables"], [str(published)])
        self.assertEqual(self.call("status")["chat_summary"], released["chat_summary"])
        proof = core.read_json(self.root / released["vsa"])
        self.assertEqual(proof["requirements_covered"], ["R1"])
        self.assertEqual(proof["counterexamples"], {})
        self.assertEqual(proof["direct_text"], {"R1": "PASS"})

    def test_full_check_requires_its_own_ticket_and_preserves_independent_verdict(self):
        work = self.start()
        self.submit(work)
        self.call("dispatch", ok=False, role="check", round=self.rd, session_id="A")
        checker = self.call("dispatch", role="check", round=self.rd, session_id="B")
        self.assertNotIn("已完成，已自测", checker["prompt"])
        challenge = {"R1": {"risk": "prefix", "target": "artifact/answer.txt", "source": "Return 42.",
                            "bad": "142\n", "equals": "42\n"}}
        self.call("check", ok=False, mode="verify", round=self.rd, challenge=challenge, ticket=work["ticket"])
        invalid = self.call("check", ok=False, mode="verify", round=self.rd, challenge={}, ticket=checker["ticket"])
        self.assertEqual(invalid["next_action"], "correct_challenge")
        self.assertFalse(list(self.rdir.glob("evidence/challenge-*.json")))
        result = self.call("check", mode="verify", round=self.rd, ticket=checker["ticket"], challenge=challenge)
        self.assertEqual(result["probes"]["results"], {"control-R1": "PASS", "review-R1": "PASS"})
        self.server = Server(self.root)
        with patch("subprocess.run", side_effect=AssertionError("repeated check on recovery")):
            self.assertEqual(self.call("status")["next_action"], "record_check")
            self.call("dispatch", ok=False, role="check", round=self.rd, session_id="C", resume=True)
            resumed = self.call("dispatch", role="check", round=self.rd, session_id="B", resume=True)
            self.assertEqual(resumed["ticket"], checker["ticket"])
            self.assertIn(result["artifact_sha"], resumed["prompt"])
            self.call("check", ok=False, mode="verify", round=self.rd, challenge={}, ticket=checker["ticket"])
        self.assertFalse((self.rdir / "check.md").exists())
        self.call("review", ok=False, round=self.rd, kind="PASS")
        core.write_text(self.rdir / "check.md", f"结论：PASS\nartifact_sha：{result['artifact_sha']}\n"
                        f"check_agent：{result['check_agent']}\n")
        review = self.call("review", round=self.rd, kind="PASS")
        self.server = Server(self.root)
        self.assertEqual(self.call("status")["chat_summary"], review["chat_summary"])
        st = self.target.stat()
        self.target.write_bytes(b"43\n")
        os.utime(self.target, ns=(st.st_atime_ns, st.st_mtime_ns))
        stale = self.call("status")
        self.assertEqual(stale["stage"], "STALE_REVIEW")
        self.assertNotIn("chat_summary", stale)
        self.call("decide", ok=False, action="approve", review_id=review["review_id"])

    def test_failure_does_not_generate_review(self):
        work = self.start()
        self.target.write_bytes(b"43\n")
        self.submit(work)
        result = self.call("check", ok=False, mode="auto_low", round=self.rd, review_on_pass=True)
        self.assertTrue(result["needs_llm_check"])
        self.assertIn("answer", result["failures"])
        self.assertFalse((self.root / "4_review/decision.md").exists())
        checker = self.call("dispatch", role="check", round=self.rd, session_id="B")
        challenge = {"R1": {"source": "Return 42.", "risk": "wrong number",
                            "target": "artifact/answer.txt", "equals": "42\n"}}
        self.call("check", ok=False, mode="verify", round=self.rd, ticket=checker["ticket"], challenge=challenge)
        resumed = self.call("dispatch", role="check", round=self.rd, session_id="B", resume=True)
        self.assertIn("禁止 PASS", resumed["prompt"])
        self.assertIn("R1 FAIL", resumed["prompt"])
        (self.rdir / "evidence/index.md").write_bytes(b"")
        self.assertNotEqual(self.call("status")["next_action"], "record_check")

    def test_server_refuses_mixed_verifier_versions(self):
        with patch("workcheck_mcp.verifier_fingerprint", return_value="changed"):
            self.assertEqual(self.call("status", ok=False)["code"], 51)


class ProbeConcurrencyTests(unittest.TestCase):
    def test_workers_do_not_share_hash_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "sample"
            target.write_bytes(b"aa")
            before = target.stat()
            core.sha_file(target)
            target.write_bytes(b"bb")
            os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
            with ThreadPoolExecutor(max_workers=1) as pool:
                self.assertEqual(pool.submit(core.sha_file, target).result(), core.sha_bytes(b"bb"))
            core.clear_sha_cache()

    def test_bounded_pool_uses_private_directories_and_preserves_order(self):
        barrier = threading.Barrier(2, timeout=10)
        paths, temporary = set(), set()
        lock = threading.Lock()
        running = peak = 0

        def capture(workspace, check, folder, *, scratch):
            nonlocal running, peak
            with lock:
                paths.add(workspace)
                temporary.add(scratch)
                running += 1
                peak = max(peak, running)
            try:
                barrier.wait()
                return (workspace / "answer").read_bytes()
            finally:
                with lock:
                    running -= 1

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "answer").write_bytes(b"42")
            jobs = {key: {"target": "answer", "bad": key, "check": {}} for key in ("B", "A", "C")}
            spec = {"jobs": jobs, "files": ["answer"]}
            attempt = root / "evidence"
            attempt.mkdir()
            with patch.dict(os.environ, WORKCHECK_PROBE_WORKERS="2"), patch.object(os, "cpu_count", return_value=8), \
                    patch.object(probes, "_v_run_check", side_effect=capture):
                pairs = probes._run_probes(root, spec, attempt)
            self.assertEqual(peak, 2)
            self.assertEqual((len(paths), len(temporary)), (6, 6))
            self.assertFalse(any(path.exists() for path in paths | temporary))
            self.assertEqual(list(pairs), list(jobs))
            self.assertEqual(pairs["A"], {"actual": b"42", "negative": b"A"})
            self.assertEqual((root / "answer").read_bytes(), b"42")

    def test_copy_mutation_fails_in_parallel_and_serial_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "answer").write_bytes(b"42")
            job = {"target": "answer", "bad": "41", "check": {
                "tool": "cmd", "argv": ["{python}", "-c", "open('answer','w').write('tampered')"]}}
            for setting in ("1", "4", "0"):
                attempt = root / setting
                attempt.mkdir()
                with patch.dict(os.environ, WORKCHECK_PROBE_WORKERS=setting), self.assertRaises(core.HarnessError):
                    probes._run_probes(root, {"jobs": {"R1": job}, "files": ["answer"]}, attempt)
                self.assertEqual((root / "answer").read_bytes(), b"42")
                self.assertFalse(list(attempt.glob("**/probe-receipt.json")))
