"""Local stdio MCP server. One trusted task root and one serial request stream per client."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from harness_lib.agent_tools import TOOLS, invoke
from harness_lib.core import HarnessError, clear_sha_cache, must, verifier_fingerprint


VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")


def _error(req_id, code, message):
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


class Server:
    def __init__(self, root: Path):
        self.root = root.resolve(strict=True)
        self.phase = "new"
        clear_sha_cache()
        self.version = verifier_fingerprint()

    def call(self, name, values):
        # Admission and publication remain serialized by the same OS lock as the CLI.
        # The process survives a request. Its verifier and any cached file hashes must not drift.
        clear_sha_cache()
        try:
            must(self.version == verifier_fingerprint(), 51, "验证器已升级，请重启本地 MCP 连接")
            result = invoke(self.root, name, values)
        except HarnessError as exc:
            result = {"ok": False, "error": exc.message, "code": exc.code, "details": exc.details}
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            result = {"ok": False, "error": str(exc), "code": 1}
        finally:
            clear_sha_cache()
        content = json.dumps(result, ensure_ascii=False, separators=(",", ":"), default=str)
        return {"content": [{"type": "text", "text": content}], "isError": not result.get("ok", True)}

    def handle(self, msg):
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            return _error(None, -32600, "Invalid Request")
        method = msg["method"]
        if "id" not in msg:
            if method == "notifications/initialized" and self.phase == "initializing":
                self.phase = "ready"
            return None
        req_id = msg["id"]
        if type(req_id) not in (str, int):
            return _error(None, -32600, "Invalid request ID")
        params = msg.get("params", {})
        if not isinstance(params, dict):
            return _error(req_id, -32602, "Invalid params")
        if method == "ping":
            result = {}
        elif method == "initialize" and self.phase == "new":
            requested = params.get("protocolVersion")
            if not isinstance(requested, str):
                return _error(req_id, -32602, "Missing protocolVersion")
            result = {
                "protocolVersion": requested if requested in VERSIONS else VERSIONS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "workcheck", "version": "1.0.0"},
                "instructions": "仅在用户要求使用 WorkCheck 时调用。先查询状态，开工与发布分别等待用户确认。",
            }
            self.phase = "initializing"
        elif self.phase != "ready":
            return _error(req_id, -32600, "Initialize the session first")
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            name = params.get("name")
            if not any(t["name"] == name for t in TOOLS):
                return _error(req_id, -32602, "Unknown tool")
            result = self.call(name, params.get("arguments", {}))
        else:
            return _error(req_id, -32601, "Method not found")
        return {"jsonrpc": "2.0", "id": req_id, "result": result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="existing trusted task directory")
    parser.add_argument("--print-config", choices=["mcpServers", "opencode-v2"],
                        help="print local client JSON and exit without changing settings")
    args = parser.parse_args()
    if not args.root.is_dir():
        parser.error("--root must point to an existing directory")
    if args.print_config:
        command = [sys.executable, "-B", str(Path(__file__).resolve()), "--root", str(args.root.resolve())]
        if args.print_config == "opencode-v2":
            config = {"mcp": {"servers": {"workcheck": {"type": "local", "command": command}}}}
        else:
            config = {"mcpServers": {"workcheck": {"command": command[0], "args": command[1:]}}}
        print(json.dumps(config, indent=2))
        return
    server = Server(args.root)
    for line in sys.stdin.buffer:
        try:
            msg = json.loads(line.decode("utf-8"))
        except (ValueError, RecursionError):
            reply = _error(None, -32700, "Parse error")
        else:
            try:
                reply = server.handle(msg)
            except Exception as exc:
                print(f"WorkCheck request failed: {type(exc).__name__}", file=sys.stderr, flush=True)
                reply = _error(msg.get("id"), -32603, "Internal error") if isinstance(msg, dict) and "id" in msg else None
        if reply is not None:
            sys.stdout.buffer.write(json.dumps(reply, separators=(",", ":")).encode("utf-8") + b"\n")
            sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
