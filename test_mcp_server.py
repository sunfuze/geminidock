#!/usr/bin/env python3
"""Unit tests for mcp_server.py dual-era (2024-11-05 / 2025-11-25 / 2026-07-28) dispatch, Tasks, and status."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import mcp_server


MOCK_CLI_BODY = """import json
import os
import signal
import sys
import time
from pathlib import Path

args = sys.argv[1:]
if args and args[0] == "status":
    print("mock status ok")
    sys.exit(0)

def arg_val(flag, default=""):
    if flag in args:
        idx = args.index(flag)
        if idx + 1 < len(args):
            return args[idx + 1]
    return default

brief_path = arg_val("--brief")
brief_text = Path(brief_path).read_text(encoding="utf-8")
state_dir = Path(os.environ["TEST_STATE_DIR"])
res_file = Path(os.environ["TEST_WORK_DIR"]) / f"result-{os.getpid()}.md"

if "FAIL_FAST" in brief_text:
    sys.stderr.write("mock error exit 13\\n")
    sys.exit(13)

model_val = arg_val("--model")
timeout_val = arg_val("--timeout")

task_id = f"T-{os.getpid()}"
task_path = state_dir / "tasks" / f"{task_id}-{os.getpid()}.json"
meta = {
    "task_id": task_id,
    "pid": os.getpid(),
    "status": "running",
    "conv_id": "conv.mock.123",
    "dir": os.environ["TEST_WORK_DIR"],
    "result_path": str(res_file),
    "model_tier": model_val,
    "timeout": timeout_val,
    "brief_path": brief_path,
}
task_path.write_text(json.dumps(meta), encoding="utf-8")

def on_sigterm(signum, _frame):
    meta["status"] = "cancelled"
    meta["exit_code"] = 130
    meta["error"] = f"收到信号 {signum} 中断"
    task_path.write_text(json.dumps(meta), encoding="utf-8")
    sys.stderr.write("mock runner cancelled by SIGTERM\\n")
    sys.exit(130)

signal.signal(signal.SIGTERM, on_sigterm)

answered_choice = ""
if "CONFIRM" in brief_text:
    answer = task_path.with_name(task_path.stem + ".answer.json")
    meta["pending_confirmation"] = {
        "id": "q1", "kind": "folder_access", "title": "Allow access to mod?",
        "body": "Allow Gemini to see and control mod to complete your task?",
        "names": ["mod"], "paths": {"mod": ""}, "buttons": ["Cancel", "Allow"],
        "options": ["allow", "always", "deny"], "answer_path": str(answer), "asked_ts": time.time(),
    }
    task_path.write_text(json.dumps(meta), encoding="utf-8")
    deadline = time.time() + 10.0
    while time.time() < deadline and not answer.exists():
        time.sleep(0.05)
    if answer.exists():
        answered_choice = json.loads(answer.read_text(encoding="utf-8"))["choice"]
        answer.unlink()
    meta.pop("pending_confirmation", None)
    task_path.write_text(json.dumps(meta), encoding="utf-8")

if "CANCEL_SLOW" in brief_text:
    time.sleep(10.0)
elif "SLOW" in brief_text:
    time.sleep(1.5)

if "NOISY_STDERR" in brief_text:
    sys.stderr.write("[gemini-app-run] 模拟尾部 stderr 日志\\n")

res_file.write_text(f"状态: ok\\nmodel={model_val}\\ntimeout={timeout_val}\\nchoice={answered_choice}\\n\\n## 结果\\nMock OK\\n\\nDONE\\n", encoding="utf-8")
meta["status"] = "done"
task_path.write_text(json.dumps(meta), encoding="utf-8")
print(str(res_file))
"""


def _modern_meta(version: str = "2026-07-28", with_tasks: bool = True) -> dict:
    caps: dict = {}
    if with_tasks:
        caps["extensions"] = {"io.modelcontextprotocol/tasks": {}}
    return {
        "io.modelcontextprotocol/protocolVersion": version,
        "io.modelcontextprotocol/clientInfo": {"name": "test-client", "version": "1.0.0"},
        "io.modelcontextprotocol/clientCapabilities": caps,
    }


class McpServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="test-geminidock-mcp-"))
        self.state_dir = self.tmp / "state"
        (self.state_dir / "tasks").mkdir(parents=True)
        self.mock_bin = self.tmp / "mock-gemini-app-run"
        self.mock_bin.write_text(f"#!{sys.executable}\n{MOCK_CLI_BODY}", encoding="utf-8")
        self.mock_bin.chmod(0o755)

        self.orig_cli = mcp_server.CLI_BIN
        self.orig_state = mcp_server.STATE_DIR
        self.orig_probe = mcp_server.BACKGROUND_PROBE_SECONDS
        self.orig_env = (os.environ.get("TEST_STATE_DIR"), os.environ.get("TEST_WORK_DIR"))

        mcp_server.CLI_BIN = self.mock_bin
        mcp_server.STATE_DIR = self.state_dir
        mcp_server.BACKGROUND_PROBE_SECONDS = 0.8
        os.environ["TEST_STATE_DIR"] = str(self.state_dir)
        os.environ["TEST_WORK_DIR"] = str(self.tmp)

    def tearDown(self) -> None:
        mcp_server.CLI_BIN = self.orig_cli
        mcp_server.STATE_DIR = self.orig_state
        mcp_server.BACKGROUND_PROBE_SECONDS = self.orig_probe
        for k, v in zip(("TEST_STATE_DIR", "TEST_WORK_DIR"), self.orig_env):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_modern_task_relays_confirmation_as_elicitation(self) -> None:
        """runner 等确认时：声明 elicitation 的客户端看到 input_required，tasks/update 的回答写回 runner；
        没声明 elicitation 的客户端仍是 working，statusMessage 提示调用 respond。"""
        env = dict(os.environ, GEMINI_APP_RUN_BIN=str(self.mock_bin), GEMINI_APP_RUN_STATE_DIR=str(self.state_dir))
        with subprocess.Popen([sys.executable, mcp_server.__file__], env=env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
            rid = [0]

            def call(method, meta, **params):
                rid[0] += 1
                params["_meta"] = meta
                proc.stdin.write(json.dumps(dict(jsonrpc="2.0", id=rid[0], method=method, params=params)) + "\n")
                proc.stdin.flush()
                while True:
                    msg = json.loads(proc.stdout.readline())
                    if msg.get("id") == rid[0]:
                        return msg

            def poll(tid, meta, until):
                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline:
                    res = call("tasks/get", meta, taskId=tid)["result"]
                    if until(res):
                        return res
                    time.sleep(0.1)
                self.fail(f"task {tid} never reached expected state")

            watchdog = threading.Timer(30, proc.kill)
            watchdog.start()
            try:
                plain = _modern_meta(with_tasks=True)
                elicit = _modern_meta(with_tasks=True)
                elicit["io.modelcontextprotocol/clientCapabilities"]["elicitation"] = {"form": {}}

                tid = call("tools/call", elicit, name="dispatch",
                           arguments={"dir": str(self.tmp), "brief_text": "CONFIRM"})["result"]["taskId"]
                # 没声明 elicitation：保持 working，只在 statusMessage 里提示。
                res = poll(tid, plain, lambda r: "Allow access to mod?" in (r.get("statusMessage") or ""))
                self.assertEqual(res["status"], "working")
                self.assertNotIn("inputRequests", res)
                self.assertIn("respond(", res["statusMessage"])

                res = poll(tid, elicit, lambda r: r["status"] == "input_required")
                self.assertEqual(res["resultType"], "complete")
                (key, req), = res["inputRequests"].items()
                self.assertEqual(req["method"], "elicitation/create")
                schema = req["params"]["requestedSchema"]["properties"]["choice"]
                self.assertEqual(schema["enum"], ["allow", "always", "deny"])
                self.assertIn("Allow access to mod?", req["params"]["message"])

                # 未知 key 被忽略；cancel 表示稍后再答，也不写回答。
                self.assertEqual(call("tasks/update", elicit, taskId=tid,
                                      inputResponses={"bogus": {"action": "accept", "content": {"choice": "deny"}}})["result"]["resultType"], "complete")
                call("tasks/update", elicit, taskId=tid, inputResponses={key: {"action": "cancel"}})
                self.assertEqual(poll(tid, elicit, lambda r: True)["status"], "input_required")

                # 用户在宿主里选「始终允许」：写回 runner，任务完成。
                call("tasks/update", elicit, taskId=tid,
                     inputResponses={key: {"action": "accept", "content": {"choice": "always"}}})
                done = poll(tid, elicit, lambda r: r["status"] == "completed")
                self.assertIn("choice=always", done["result"]["content"][0]["text"])
            finally:
                watchdog.cancel()
                proc.stdin.close()
                proc.wait(timeout=10)

    def test_modern_2026_07_28_over_stdio(self) -> None:
        env = dict(
            os.environ,
            GEMINI_APP_RUN_BIN=str(self.mock_bin),
            GEMINI_APP_RUN_STATE_DIR=str(self.state_dir),
        )
        with subprocess.Popen(
            [sys.executable, mcp_server.__file__],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        ) as proc:
            def send(rid, method, **params):
                packet = dict(jsonrpc="2.0", id=rid, method=method, params=params)
                proc.stdin.write(json.dumps(packet) + "\n")
                proc.stdin.flush()

            def read():
                return json.loads(proc.stdout.readline())

            watchdog = threading.Timer(15, proc.kill)
            watchdog.start()
            try:
                # 1. server/discover
                send(1, "server/discover", _meta=_modern_meta())
                disc = read()["result"]
                self.assertEqual(disc["resultType"], "complete")
                self.assertIn("2026-07-28", disc["supportedVersions"])
                self.assertIn("tools", disc["capabilities"])
                self.assertIn("io.modelcontextprotocol/tasks", disc["capabilities"]["extensions"])
                self.assertIn("ttlMs", disc)
                self.assertEqual(disc["cacheScope"], "public")
                self.assertEqual(disc["_meta"]["io.modelcontextprotocol/serverInfo"]["name"], "gemini-app")

                # 2. Unsupported protocol version -> -32022
                send(2, "server/discover", _meta=_modern_meta(version="1999-01-01"))
                err = read()["error"]
                self.assertEqual(err["code"], -32022)
                self.assertIn("2026-07-28", err["data"]["supported"])
                self.assertEqual(err["data"]["requested"], "1999-01-01")

                # 3. tools/list (modern)
                send(3, "tools/list", _meta=_modern_meta())
                tl = read()["result"]
                self.assertEqual(tl["resultType"], "complete")
                self.assertEqual(tl["cacheScope"], "public")
                self.assertIn("ttlMs", tl)
                self.assertEqual({t["name"] for t in tl["tools"]}, {"dispatch", "followup", "status", "respond"})

                # 4. dispatch with tasks extension -> CreateTaskResult (working) -> completed with inlined result
                send(
                    4,
                    "tools/call",
                    name="dispatch",
                    arguments={"dir": str(self.tmp), "brief_text": "SLOW"},
                    _meta=_modern_meta(with_tasks=True),
                )
                created = read()["result"]
                self.assertEqual(created["resultType"], "task")
                self.assertEqual(created["status"], "working")
                self.assertEqual(created["pollIntervalMs"], 5000)
                self.assertGreater(created["ttlMs"], 0)
                tid = created["taskId"]

                # Poll immediately -> still working
                send(5, "tasks/get", taskId=tid, _meta=_modern_meta(with_tasks=True))
                working = read()["result"]
                self.assertEqual(working["resultType"], "complete")
                self.assertEqual(working["status"], "working")

                # status stays synchronous during active task
                send(6, "tools/call", name="status", arguments={"all": False}, _meta=_modern_meta(with_tasks=True))
                st = read()["result"]
                self.assertEqual(st["resultType"], "complete")
                self.assertFalse(st["isError"])
                self.assertIn("mock status ok", st["content"][0]["text"])

                # Wait until completed
                completed = None
                deadline = time.monotonic() + 5.0
                rid = 100
                while time.monotonic() < deadline:
                    rid += 1
                    send(rid, "tasks/get", taskId=tid, _meta=_modern_meta(with_tasks=True))
                    resp = read()["result"]
                    if resp["status"] == "completed":
                        completed = resp
                        break
                    time.sleep(0.15)
                self.assertIsNotNone(completed)
                self.assertEqual(completed["resultType"], "complete")
                self.assertIn("Mock OK", completed["result"]["content"][0]["text"])
                self.assertFalse(completed["result"]["isError"])

                # 5a. missing required arguments -> -32602, no task created
                send(
                    70,
                    "tools/call",
                    name="followup",
                    arguments={"dir": str(self.tmp), "text": "x"},
                    _meta=_modern_meta(with_tasks=True),
                )
                bad = read()
                self.assertEqual(bad["error"]["code"], -32602)
                self.assertIn("conv_id", bad["error"]["message"])

                # 5b. runner failure is a tool error: completed + isError (spec forbids failed)
                send(
                    7,
                    "tools/call",
                    name="followup",
                    arguments={"conv_id": "abc", "dir": str(self.tmp), "text": "FAIL_FAST"},
                    _meta=_modern_meta(with_tasks=True),
                )
                fail_tid = read()["result"]["taskId"]
                failed = None
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    rid += 1
                    send(rid, "tasks/get", taskId=fail_tid, _meta=_modern_meta(with_tasks=True))
                    resp = read()["result"]
                    if resp["status"] != "working":
                        failed = resp
                        break
                    time.sleep(0.1)
                self.assertIsNotNone(failed)
                self.assertEqual(failed["status"], "completed")
                self.assertNotIn("error", failed)
                self.assertTrue(failed["result"]["isError"])
                self.assertIn("exit 13", failed["result"]["content"][0]["text"])

                # 6. tasks/cancel -> empty ack -> SIGTERM runner -> cancelled
                send(
                    8,
                    "tools/call",
                    name="dispatch",
                    arguments={"dir": str(self.tmp), "brief_text": "CANCEL_SLOW"},
                    _meta=_modern_meta(with_tasks=True),
                )
                cancel_tid = read()["result"]["taskId"]
                # Wait briefly so mock runner starts and writes its task JSON & installs SIGTERM handler
                time.sleep(0.4)
                send(9, "tasks/cancel", taskId=cancel_tid, _meta=_modern_meta(with_tasks=True))
                ack = read()["result"]
                self.assertEqual(ack["resultType"], "complete")

                cancelled = None
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    rid += 1
                    send(rid, "tasks/get", taskId=cancel_tid, _meta=_modern_meta(with_tasks=True))
                    resp = read()["result"]
                    if resp["status"] == "cancelled":
                        cancelled = resp
                        break
                    time.sleep(0.1)
                self.assertIsNotNone(cancelled)
                # Confirm the runner task file recorded cancelled status
                cancel_idx = json.loads((self.state_dir / "mcp-tasks" / f"{cancel_tid}.json").read_text(encoding="utf-8"))
                runner_pid = cancel_idx["runner_pid"]
                runner_meta = mcp_server._find_task_by_pid(runner_pid)
                self.assertEqual(runner_meta.get("status"), "cancelled")

                # 7. tasks/update -> empty ack
                send(10, "tasks/update", taskId=tid, inputResponses={}, _meta=_modern_meta(with_tasks=True))
                upd = read()["result"]
                self.assertEqual(upd["resultType"], "complete")

                # 8. Missing tasks extension -> -32021 on tasks/get
                send(11, "tasks/get", taskId=tid, _meta=_modern_meta(with_tasks=False))
                miss_err = read()["error"]
                self.assertEqual(miss_err["code"], -32021)
                self.assertIn("io.modelcontextprotocol/tasks", miss_err["data"]["requiredCapabilities"]["extensions"])

                # 9. Modern dispatch WITHOUT tasks extension -> NEVER returns CreateTaskResult
                send(
                    12,
                    "tools/call",
                    name="dispatch",
                    arguments={"dir": str(self.tmp), "brief_text": "SLOW_NO_EXT", "wait_seconds": 0.3},
                    _meta=_modern_meta(with_tasks=False),
                )
                no_ext_res = read()["result"]
                self.assertEqual(no_ext_res["resultType"], "complete")
                self.assertNotIn("taskId", no_ext_res)
                parsed = json.loads(no_ext_res["content"][0]["text"])
                self.assertEqual(parsed["status"], "running")

                # 10. Unknown taskId -> -32602
                send(13, "tasks/get", taskId="does-not-exist", _meta=_modern_meta(with_tasks=True))
                self.assertEqual(read()["error"]["code"], -32602)

                proc.stdin.close()
                self.assertEqual(proc.stdout.read(), "")
                self.assertEqual(proc.wait(), 0)
            finally:
                watchdog.cancel()
                if proc.poll() is None:
                    proc.kill()

    def test_modern_task_disk_recovery_after_restart(self) -> None:
        """Simulate server restart: tasks/get recovers a completed task from disk JSON + result.md."""
        res_file = self.tmp / "result-recovered.md"
        res_file.write_text("状态: ok\n\n## 结果\nRecovered OK\n\nDONE\n", encoding="utf-8")
        runner_meta = {
            "task_id": "T-RECOVER-1",
            "pid": 999999,
            "status": "done",
            "conv_id": "conv.recovered.1",
            "dir": str(self.tmp),
            "result_path": str(res_file),
            "finished_at": "2026-12-17T00:00:00Z",
        }
        (self.state_dir / "tasks" / "T-RECOVER-1-999999.json").write_text(json.dumps(runner_meta), encoding="utf-8")
        mcp_tasks_dir = self.state_dir / "mcp-tasks"
        mcp_tasks_dir.mkdir(parents=True, exist_ok=True)
        tid = "mcp-recover-id-1"
        idx = {
            "taskId": tid,
            "status": "working",
            "createdAt": "2026-12-17T00:00:00Z",
            "lastUpdatedAt": "2026-12-17T00:00:00Z",
            "ttlMs": 86_400_000,
            "runner_pid": 999999,
            "runner_task_id": "T-RECOVER-1",
            "cancel_requested": False,
        }
        (mcp_tasks_dir / f"{tid}.json").write_text(json.dumps(idx), encoding="utf-8")

        recovered = mcp_server._load_modern_task_from_disk(tid)
        self.assertIsNotNone(recovered)
        self.assertEqual(recovered["task"]["status"], "completed")
        self.assertIn("Recovered OK", recovered["result"]["content"][0]["text"])

    def test_task_notifications_over_stdio(self) -> None:
        env = dict(os.environ, GEMINI_APP_RUN_BIN=str(self.mock_bin),
                   GEMINI_APP_RUN_STATE_DIR=str(self.state_dir))
        with subprocess.Popen([sys.executable, mcp_server.__file__], env=env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
            def send(rid, method, **params):
                packet = dict(jsonrpc="2.0", id=rid, method=method, params=params)
                proc.stdin.write(json.dumps(packet) + "\n")
                proc.stdin.flush()

            def read():
                return json.loads(proc.stdout.readline())

            watchdog = threading.Timer(12, proc.kill)
            watchdog.start()
            try:
                send(1, "initialize", protocolVersion="2025-11-25", capabilities={})
                caps = read()["result"]["capabilities"]
                self.assertIn("call", caps["tasks"]["requests"]["tools"])
                send(2, "tools/list")
                tools = {t["name"]: t for t in read()["result"]["tools"]}
                self.assertEqual(tools["dispatch"]["execution"]["taskSupport"], "optional")
                self.assertNotIn("execution", tools["status"])
                send(3, "tools/call", name="dispatch", task={},
                     arguments={"dir": str(self.tmp), "brief_text": "SLOW", "wait_seconds": 0.1})
                task = read()["result"]["task"]
                self.assertEqual(task["status"], "working")
                tid = task["taskId"]
                send(4, "tasks/result", taskId=tid)
                send(5, "ping")
                self.assertEqual(read()["id"], 5)
                send(6, "tools/call", name="followup", task={},
                     arguments={"dir": str(self.tmp), "text": "FAIL_FAST", "conv_id": "abc"})
                failed = read()["result"]["task"]["taskId"]
                self.assertNotEqual(tid, failed)
                events = [read() for _ in range(3)]
                notes = [e for e in events if "id" not in e]
                self.assertEqual({n["method"] for n in notes}, {"notifications/tasks/status"})
                self.assertEqual({n["params"]["taskId"]: n["params"]["status"] for n in notes},
                                 {tid: "completed", failed: "failed"})
                result = next(e["result"] for e in events if e.get("id") == 4)
                self.assertIn("Mock OK", result["content"][0]["text"])
                self.assertEqual(result["_meta"]["io.modelcontextprotocol/related-task"]["taskId"], tid)
                send(7, "tasks/get", taskId=tid)
                self.assertEqual(read()["result"]["status"], "completed")
                send(8, "tasks/result", taskId=failed)
                self.assertTrue(read()["result"]["isError"])
                send(9, "tasks/get", taskId="absent")
                self.assertEqual(read()["error"]["code"], -32602)
                send(10, "tools/call", name="status", task={})
                self.assertEqual(read()["error"]["code"], -32601)
                send(11, "tools/call", name="dispatch",
                     arguments={"dir": str(self.tmp), "brief_text": "ordinary"})
                self.assertEqual(read()["id"], 11)
                send(12, "tools/call", name="dispatch", task={"ttl": -1}, arguments={})
                self.assertEqual(read()["error"]["code"], -32602)
                proc.stdin.close()
                self.assertEqual(proc.stdout.read(), "")
                self.assertEqual(proc.wait(), 0)
            finally:
                watchdog.cancel()
                if proc.poll() is None:
                    proc.kill()

    def test_status_shows_pending_confirmation_and_respond_writes_answer(self) -> None:
        """status 带出待确认问题；respond 写回答文件，拒绝 always、无效选项和过期的确认 ID。"""
        tasks_dir = self.state_dir / "tasks"
        answer = tasks_dir / "T-CONF-111.answer.json"
        state = {
            "task_id": "T-CONF", "status": "running", "pid": 111,
            "pending_confirmation": {
                "id": "q1", "kind": "folder_access", "title": "Allow access to mod?",
                "body": "Allow Gemini to see and control mod", "names": ["mod"],
                "paths": {"mod": "/Users/x/go/pkg/mod"}, "options": ["allow", "always", "deny"],
                "answer_path": str(answer), "asked_ts": 1.0,
            },
        }
        (tasks_dir / "T-CONF-111.json").write_text(json.dumps(state), encoding="utf-8")

        def call(name, **args):
            return mcp_server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                              "params": {"name": name, "arguments": args}})["result"]

        st = json.loads(call("status", task_id="T-CONF")["content"][0]["text"])
        self.assertEqual(st["pending_confirmation"]["title"], "Allow access to mod?")
        self.assertNotIn("answer_path", st["pending_confirmation"])
        self.assertIn("respond", st["message"])

        self.assertTrue(call("respond", task_id="T-CONF", choice="always")["isError"])
        self.assertTrue(call("respond", task_id="T-CONF", choice="bogus")["isError"])
        self.assertTrue(call("respond", task_id="T-CONF", choice="allow", confirmation_id="q9")["isError"])
        self.assertFalse(answer.exists())

        res = call("respond", task_id="T-CONF", choice="allow", confirmation_id="q1")
        self.assertFalse(res.get("isError"), res)
        self.assertEqual(json.loads(answer.read_text(encoding="utf-8"))["choice"], "allow")

        # 回答路径被改到任务目录以外时拒绝写入。
        state["pending_confirmation"]["answer_path"] = str(self.tmp / "elsewhere.answer.json")
        (tasks_dir / "T-CONF-111.json").write_text(json.dumps(state), encoding="utf-8")
        self.assertTrue(call("respond", task_id="T-CONF", choice="deny")["isError"])
        self.assertFalse((self.tmp / "elsewhere.answer.json").exists())

    def test_tools_list_schema(self) -> None:
        resp = mcp_server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tools = {t["name"]: set(t["inputSchema"]["properties"].keys()) for t in resp["result"]["tools"]}
        self.assertEqual(set(tools.keys()), {"dispatch", "followup", "status", "respond"})
        self.assertTrue({"task_id", "choice", "confirmation_id"}.issubset(tools["respond"]))
        self.assertTrue({"dir", "brief_text", "timeout", "timeout_min", "model", "background", "wait_seconds"}.issubset(tools["dispatch"]))
        self.assertTrue({"conv_id", "dir", "text", "timeout", "timeout_min", "model", "background", "wait_seconds"}.issubset(tools["followup"]))
        self.assertTrue({"all", "task_id"}.issubset(tools["status"]))

    def test_sync_fast_task_returns_done(self) -> None:
        res = mcp_server._run_dispatch(str(self.tmp), "FAST_TASK", 5, wait_seconds=5)
        self.assertFalse(res.get("isError"))
        data = json.loads(res["content"][0]["text"])
        self.assertEqual(data["status"], "done")
        self.assertEqual(data["conv_id"], "conv.mock.123")
        self.assertIn("Mock OK", data["result"])

    def test_sync_wait_seconds_hands_off_without_killing(self) -> None:
        res = mcp_server._run_dispatch(str(self.tmp), "SLOW_SYNC", 5, wait_seconds=0.4)
        self.assertFalse(res.get("isError"))
        data = json.loads(res["content"][0]["text"])
        self.assertEqual(data["status"], "running")
        self.assertTrue(data["task_id"].startswith("T-"))

        time.sleep(1.8)
        st = json.loads(mcp_server._run_status(task_id=data["task_id"])["content"][0]["text"])
        self.assertEqual(st["status"], "done")
        self.assertIn("Mock OK", st["result"])

    def test_background_dispatch_and_status_lookup(self) -> None:
        res = mcp_server._run_dispatch(str(self.tmp), "SLOW_BG", 5, background=True)
        self.assertFalse(res.get("isError"))
        data = json.loads(res["content"][0]["text"])
        self.assertEqual(data["status"], "running")
        self.assertGreater(data["pid"], 0)

        time.sleep(1.8)
        by_tid = json.loads(mcp_server._run_status(task_id=data["task_id"])["content"][0]["text"])
        by_pid = json.loads(mcp_server._run_status(task_id=str(data["pid"]))["content"][0]["text"])
        self.assertEqual(by_tid["status"], "done")
        self.assertEqual(by_pid["task_id"], data["task_id"])
        self.assertIn("Mock OK", by_tid["result"])

    def test_background_captures_fast_failure(self) -> None:
        res = mcp_server._run_dispatch(str(self.tmp), "FAIL_FAST", 5, background=True)
        self.assertTrue(res.get("isError"), res)
        self.assertIn("exit 13", res["content"][0]["text"])

    def test_status_missing_task_id_returns_error(self) -> None:
        res = mcp_server._run_status(task_id="non-existent-task-id")
        self.assertTrue(res.get("isError"))

    def test_model_and_timeout_min_and_stderr_isolation(self) -> None:
        resp = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {
                    "name": "dispatch",
                    "arguments": {
                        "dir": str(self.tmp),
                        "brief_text": "FAST_TASK NOISY_STDERR",
                        "timeout": 99,
                        "timeout_min": 22,
                        "model": "Neon",
                        "wait_seconds": 5,
                    },
                },
            }
        )
        res = resp["result"]
        self.assertFalse(res.get("isError"), res)
        data = json.loads(res["content"][0]["text"])
        self.assertEqual(data["status"], "done")
        self.assertEqual(data.get("model_tier"), "Neon")
        self.assertIn("model=Neon", data["result"])
        self.assertIn("timeout=22.0", data["result"])
        self.assertIn("Mock OK", data["result"])

    def test_same_second_background_dispatches_do_not_clobber_files(self) -> None:
        mcp_server.BACKGROUND_PROBE_SECONDS = 0.2
        r1 = mcp_server._run_dispatch(str(self.tmp), "SLOW_ONE", 5, background=True)
        r2 = mcp_server._run_dispatch(str(self.tmp), "SLOW_TWO", 5, background=True)
        d1 = json.loads(r1["content"][0]["text"])
        d2 = json.loads(r2["content"][0]["text"])
        self.assertEqual(d1["status"], "running")
        self.assertEqual(d2["status"], "running")
        self.assertNotEqual(d1["log_path"], d2["log_path"])
        self.assertNotEqual(d1["pid"], d2["pid"])
        time.sleep(1.8)

    def test_concurrent_status_not_blocked_by_long_dispatch_on_same_stdio_pipe(self) -> None:
        """Issue #5: 同一 stdio 连接上，长时 dispatch 等待期间发来的 status 必须立即返回而不排队阻塞。"""
        mcp_script = Path(__file__).resolve().parent / "mcp_server.py"
        env = os.environ.copy()
        env["GEMINI_APP_RUN_BIN"] = str(self.mock_bin)
        env["GEMINI_APP_RUN_STATE_DIR"] = str(self.state_dir)
        env["TEST_STATE_DIR"] = str(self.state_dir)
        env["TEST_WORK_DIR"] = str(self.tmp)

        proc = subprocess.Popen(
            [sys.executable, str(mcp_script)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
                    }
                )
                + "\n"
            )
            proc.stdin.flush()
            init_resp = json.loads(proc.stdout.readline())
            self.assertEqual(init_resp["id"], 1)
            self.assertEqual(init_resp["result"]["protocolVersion"], "2024-11-05")
            self.assertNotIn("tasks", init_resp["result"]["capabilities"])

            t0 = time.monotonic()
            proc.stdin.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "dispatch",
                            "arguments": {"dir": str(self.tmp), "brief_text": "SLOW_CONCURRENT", "wait_seconds": 5},
                        },
                    }
                )
                + "\n"
            )
            proc.stdin.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "status", "arguments": {"all": False}},
                    }
                )
                + "\n"
            )
            proc.stdin.flush()

            first_msg = json.loads(proc.stdout.readline())
            t_first = time.monotonic() - t0
            second_msg = json.loads(proc.stdout.readline())
            t_second = time.monotonic() - t0

            # status (id=3) 必须抢在 1.5s 的 dispatch (id=2) 完成前返回
            self.assertEqual(first_msg["id"], 3, (first_msg, second_msg))
            self.assertLess(t_first, 0.8, f"status took too long: {t_first:.2f}s")
            self.assertEqual(second_msg["id"], 2)
            self.assertGreaterEqual(t_second, 1.3)
            self.assertEqual(json.loads(second_msg["result"]["content"][0]["text"])["status"], "done")
        finally:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            proc.wait(timeout=5)
            for s in (proc.stdout, proc.stderr):
                if s:
                    s.close()


if __name__ == "__main__":
    unittest.main()
