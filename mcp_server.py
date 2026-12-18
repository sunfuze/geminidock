#!/usr/bin/env python3
"""Stdio MCP server for gemini-app-run with dual-era (2024-11-05 / 2025-11-25 / 2026-07-28) support and Tasks."""

from __future__ import annotations

import concurrent.futures
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

SCRIPT_DIR = Path(__file__).resolve().parent
_DEFAULT_BIN = SCRIPT_DIR / "gemini-app-run"
CLI_BIN = Path(
    os.environ.get("GEMINI_APP_RUN_BIN")
    or (str(_DEFAULT_BIN) if _DEFAULT_BIN.exists() else (shutil.which("gemini-app-run") or str(_DEFAULT_BIN)))
)
STATE_DIR = Path(os.environ.get("GEMINI_APP_RUN_STATE_DIR", "/tmp/gemini-app-run-state"))

_STANDARD_PATHS = [
    "/opt/homebrew/bin",
    "/opt/homebrew/sbin",
    "/usr/local/bin",
    str(Path.home() / ".local" / "bin"),
    "/usr/bin",
    "/bin",
    "/usr/sbin",
    "/sbin",
]

DEFAULT_WAIT_SECONDS = 145.0
BACKGROUND_PROBE_SECONDS = 2.5
MAX_SYNC_WAIT_SECONDS = 165.0
BRIEF_TTL_SECONDS = 86400.0

_SEQ_LOCK = threading.Lock()
_SEQ_COUNTER = 0
_STDOUT_LOCK = threading.Lock()

SERVER_INFO = {"name": "gemini-app", "version": "1.2.0"}
PROTOCOL_VERSION = "2024-11-05"
TASK_VERSION = "2025-11-25"
MODERN_VERSION = "2026-07-28"
SUPPORTED_MODERN_VERSIONS = [MODERN_VERSION]
TASKS_EXTENSION = "io.modelcontextprotocol/tasks"
META_PROTOCOL_VERSION = "io.modelcontextprotocol/protocolVersion"
META_CLIENT_INFO = "io.modelcontextprotocol/clientInfo"
META_CLIENT_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
META_SERVER_INFO = "io.modelcontextprotocol/serverInfo"
TASK_TOOLS = ("dispatch", "followup")
TASK_TTL_MS = 86_400_000
MODERN_POLL_INTERVAL_MS = 5000
DISCOVER_TTL_MS = 3_600_000
TOOLS_LIST_TTL_MS = 300_000
MAX_ACTIVE_TASKS = 8
MCP_TASKS_SUBDIR = "mcp-tasks"
SERVER_INSTRUCTIONS = (
    "Dispatches independent coding and research tasks to local Gemini.app. "
    "When the client declares io.modelcontextprotocol/tasks, dispatch and followup "
    "return an async CreateTaskResult immediately and status stays synchronous."
)


def _next_stamp() -> str:
    global _SEQ_COUNTER
    with _SEQ_LOCK:
        _SEQ_COUNTER += 1
        seq = _SEQ_COUNTER
    return f"{int(time.time())}-{os.getpid()}-{seq}-{uuid.uuid4().hex[:8]}"


def _reap_detached_proc(proc: subprocess.Popen, out_path: Path | None = None) -> None:
    """Wait on detached background child in a daemon thread so no zombie (<defunct>) accumulates."""
    try:
        proc.wait()
    except Exception:
        pass
    finally:
        if out_path is not None:
            try:
                out_path.unlink(missing_ok=True)
            except OSError:
                pass


def _subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    cur = [p for p in env.get("PATH", "").split(":") if p]
    for p in _STANDARD_PATHS:
        if p not in cur:
            cur.append(p)
    env["PATH"] = ":".join(cur)
    return env


TOOLS = [
    {
        "name": "dispatch",
        "description": (
            "向本机 Gemini App 任务模式派发新任务。默认最多等待 145 秒，超时未完成则保留后台进程并优雅返回"
            " running 状态与 task_id/conv_id（不触发客户端 3 分钟报错）；传 background=true 可在 2.5 秒健康检查后立即后台返回。"
            "等待期间同一连接的 status 查询不会被阻塞。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "dir": {"type": "string", "description": "目标项目文件夹绝对路径"},
                "brief_text": {"type": "string", "description": "任务书正文内容"},
                "timeout": {"type": "number", "description": "后台任务自身总超时（分钟），默认 15", "default": 15},
                "timeout_min": {
                    "type": "number",
                    "description": "可选：显式指定分钟单位的后台总超时（优先于 timeout，规避部分客户端将 timeout 按毫秒解释）",
                },
                "model": {
                    "type": "string",
                    "description": "可选：指定 Gemini.app 使用的模型名称（如 Neon / Hydrogen）；不传则沿用 GEMINI_APP_DEFAULT_MODEL 或当前界面模型",
                },
                "background": {
                    "type": "boolean",
                    "description": "是否异步后台派发（仅短检不阻塞），默认 false",
                    "default": False,
                },
                "wait_seconds": {
                    "type": "number",
                    "description": "同步模式下 MCP 最多等待秒数（默认 145，上限 165；超时不杀任务，转为返回 running）",
                    "default": 145,
                },
            },
            "required": ["dir", "brief_text"],
        },
    },
    {
        "name": "followup",
        "description": (
            "在已有 Gemini App 对话（conv_id）中继续追问。默认最多等待 145 秒，超时不杀进程转为返回 running；"
            "传 background=true 可异步后台执行。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conv_id": {"type": "string", "description": "要追问的会话 ID"},
                "dir": {"type": "string", "description": "目标项目文件夹绝对路径"},
                "text": {"type": "string", "description": "追问内容"},
                "timeout": {"type": "number", "description": "后台任务自身总超时（分钟），默认 15", "default": 15},
                "timeout_min": {
                    "type": "number",
                    "description": "可选：显式指定分钟单位的后台总超时（优先于 timeout）",
                },
                "model": {
                    "type": "string",
                    "description": "可选：指定 Gemini.app 使用的模型名称（如 Neon / Hydrogen）；不传则沿用 GEMINI_APP_DEFAULT_MODEL 或当前界面模型",
                },
                "background": {
                    "type": "boolean",
                    "description": "是否异步后台派发（仅短检不阻塞），默认 false",
                    "default": False,
                },
                "wait_seconds": {
                    "type": "number",
                    "description": "同步模式下 MCP 最多等待秒数（默认 145，上限 165；超时不杀任务，转为返回 running）",
                    "default": 145,
                },
            },
            "required": ["conv_id", "dir", "text"],
        },
    },
    {
        "name": "status",
        "description": "查看 gemini-app-run 任务状态；传入 task_id 时直接返回该任务结构化状态及已生成的 result.md 内容。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "all": {"type": "boolean", "description": "是否包含全部历史任务（未传 task_id 时生效）", "default": False},
                "task_id": {"type": "string", "description": "可选，指定任务 ID（如 20261214-120416）或 PID 查询单任务详情与 result.md"},
            },
        },
    },
    {
        "name": "respond",
        "description": (
            "回答 Gemini 任务里正在等待的确认（status 返回的 pending_confirmation），例如是否允许 Gemini 访问某个目录。"
            "先把问题原文告诉用户并按用户的决定回答；choice 取 pending_confirmation.options 里的 allow 或 deny（或按钮原文）。"
            "「始终允许」会永久放行目录，只能由用户在命令行执行 gemini-app-run respond --choice always 或在宿主的确认框里选择。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "任务 ID（dispatch / status 返回的 task_id）"},
                "choice": {"type": "string", "description": "allow / deny，或 pending_confirmation.options 里的按钮原文"},
                "confirmation_id": {"type": "string", "description": "pending_confirmation.id，防止答到之后新出现的问题"},
            },
            "required": ["task_id", "choice"],
        },
    },
]

# 回答文件只允许写在任务状态目录下。
_PENDING_PUBLIC_KEYS = ("id", "kind", "title", "body", "names", "paths", "options", "asked_at")


def _public_pending(pending: Any) -> dict:
    if not isinstance(pending, dict):
        return {}
    return {k: pending[k] for k in _PENDING_PUBLIC_KEYS if k in pending}


def _write_confirmation_answer(task_id: str, choice: str, confirmation_id: str = "", by: str = "mcp") -> tuple[bool, str, dict]:
    meta = _find_task_by_id(task_id)
    pending = meta.get("pending_confirmation") if isinstance(meta.get("pending_confirmation"), dict) else None
    if not pending:
        return False, f"任务 {task_id} 没有待回答的确认", {}
    if confirmation_id and confirmation_id != pending.get("id"):
        return False, f"确认 ID 不符：当前待回答的是 {pending.get('id')}「{pending.get('title')}」", pending
    if choice not in (pending.get("options") or []):
        return False, f"无效选项 {choice!r}，可选：{', '.join(pending.get('options') or [])}", pending
    path = Path(str(pending.get("answer_path") or "")).resolve()
    tasks_dir = (STATE_DIR / "tasks").resolve()
    if path.parent != tasks_dir or not path.name.endswith(".answer.json"):
        return False, "任务状态里的回答路径不合法", pending
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"id": pending.get("id"), "choice": choice, "by": by, "at": _timestamp()}, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)
    return True, "", pending


_CHOICE_LABELS = {"allow": "本次允许", "always": "始终允许（以后访问该目录自动放行）", "deny": "拒绝"}


def _runner_meta(runner_task_id: str = "", runner_pid: int = 0) -> dict:
    meta = _find_task_by_id(runner_task_id) if runner_task_id else {}
    if not meta and runner_pid > 0:
        meta = _find_task_by_pid(runner_pid)
    return meta


def _client_supports_elicitation(meta: dict) -> bool:
    caps = meta.get(META_CLIENT_CAPABILITIES) if isinstance(meta, dict) else None
    return isinstance(caps, dict) and isinstance(caps.get("elicitation"), dict)


def _input_request_key(runner_meta: dict, pending: dict) -> str:
    # 同一任务内 pending.id 递增，加上 runner 任务 ID 保证 key 在任务生命周期内唯一。
    return f"{runner_meta.get('task_id') or 'task'}-{pending.get('id')}"


def _elicitation_request(pending: dict) -> dict:
    opts = [str(o) for o in (pending.get("options") or [])]
    lines = [f"Gemini 请求确认：{pending.get('title')}"]
    if pending.get("body"):
        lines.append(str(pending["body"]))
    paths = pending.get("paths") if isinstance(pending.get("paths"), dict) else {}
    for name in pending.get("names") or []:
        lines.append(f"- {name}：{paths.get(name) or '完整路径未知（尚未关联）'}")
    return {
        "method": "elicitation/create",
        "params": {
            "mode": "form",
            "message": "\n".join(lines),
            "requestedSchema": {
                "type": "object",
                "properties": {
                    "choice": {
                        "type": "string",
                        "title": "选择",
                        "description": "；".join(f"{o} = {_CHOICE_LABELS.get(o, o)}" for o in opts),
                        "enum": opts,
                    }
                },
                "required": ["choice"],
            },
        },
    }


def _attach_pending_confirmation(payload: dict, runner_meta: dict, req_meta: dict) -> None:
    """runner 在等确认时：声明了 elicitation 的客户端转成 input_required，其他客户端在 statusMessage 里说明。"""
    if payload.get("status") != "working":
        return
    pending = runner_meta.get("pending_confirmation") if isinstance(runner_meta.get("pending_confirmation"), dict) else None
    if not pending:
        return
    if _client_supports_elicitation(req_meta):
        payload["status"] = "input_required"
        payload["statusMessage"] = f"Gemini 在等确认：{pending.get('title')}"
        payload["inputRequests"] = {_input_request_key(runner_meta, pending): _elicitation_request(pending)}
    else:
        payload["statusMessage"] = (
            f"Gemini 在等确认：{pending.get('title')}。把问题告诉用户，按用户决定调用 "
            f"respond(task_id={runner_meta.get('task_id')}, choice=...)；可选 {', '.join(pending.get('options') or [])}。"
        )


def _apply_input_responses(runner_meta: dict, responses: Any) -> None:
    pending = runner_meta.get("pending_confirmation") if isinstance(runner_meta.get("pending_confirmation"), dict) else None
    if not pending or not isinstance(responses, dict):
        return
    resp = responses.get(_input_request_key(runner_meta, pending))
    if not isinstance(resp, dict):
        return  # 未发出、已回答或已被替换的 key 按规范忽略
    action = resp.get("action")
    choice = ""
    if action == "accept":
        content = resp.get("content") if isinstance(resp.get("content"), dict) else {}
        choice = str(content.get("choice") or next((v for v in content.values() if isinstance(v, str)), ""))
    elif action == "decline" and "deny" in (pending.get("options") or []):
        choice = "deny"
    # cancel：用户选择稍后再答，保持等待。
    if choice:
        _write_confirmation_answer(str(runner_meta.get("task_id") or ""), choice, str(pending.get("id") or ""), by="mcp-elicitation")


def _run_respond(task_id: str, choice: str, confirmation_id: str = "") -> dict:
    tid = (task_id or "").strip()
    c = (choice or "").strip()
    if c == "always":
        return {"isError": True, "content": [{"type": "text", "text": (
            "「始终允许」会永久放行目录，需要用户本人确认：请让用户执行 "
            f"`gemini-app-run respond --task-id {tid} --choice always`，或在支持 MCP 任务确认的宿主里选择。"
            "本次只想放行可改用 choice=allow。"
        )}]}
    ok, err, pending = _write_confirmation_answer(tid, c, (confirmation_id or "").strip())
    if not ok:
        return {"isError": True, "content": [{"type": "text", "text": err}]}
    text = f"已提交「{c}」：{pending.get('title')}。runner 下次检查会话时会点击，之后用 status(task_id) 查看进度。"
    return {"content": [{"type": "text", "text": text}]}


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _is_runner_pid(pid: int) -> bool:
    """Guard against PID reuse: only signal a live process whose command line is our runner."""
    try:
        out = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return Path(CLI_BIN).name in out


def _terminate_runner_pid(pid: int) -> bool:
    """Send SIGTERM strictly to the runner PID so gemini-app-run can stop the conversation and release its lease."""
    if pid <= 0 or not _is_runner_pid(pid):
        return False
    try:
        os.kill(pid, signal.SIGTERM)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return False


def _cleanup_old_files(folder: Path, max_age_sec: float = BRIEF_TTL_SECONDS) -> None:
    if not folder.is_dir():
        return
    cutoff = time.time() - max_age_sec
    for item in folder.iterdir():
        try:
            if item.is_file() and item.stat().st_mtime < cutoff:
                item.unlink()
        except OSError:
            continue


def _read_json_safe(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _find_task_by_pid(pid: int) -> dict:
    tasks_dir = STATE_DIR / "tasks"
    if not tasks_dir.is_dir():
        return {}
    for path in sorted(tasks_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        data = _read_json_safe(path)
        if data.get("pid") == pid:
            return data
    return {}


def _find_conv_id_for_result(result_path: str) -> str:
    tasks_dir = STATE_DIR / "tasks"
    if not tasks_dir.is_dir() or not result_path:
        return ""
    for path in sorted(tasks_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        data = _read_json_safe(path)
        if data.get("result_path") == result_path and data.get("conv_id"):
            return str(data["conv_id"])
    return ""


def _read_text_safe(path_str: str) -> str:
    if not path_str:
        return ""
    p = Path(path_str)
    if p.is_file():
        return p.read_text(encoding="utf-8", errors="replace")
    return ""


def _resolve_timeout_minutes(args: dict) -> float:
    raw = args.get("timeout_min")
    if raw is None:
        raw = args.get("timeout", 15)
    return float(raw)


def _build_running_payload(pid: int, task_meta: dict, conv_id: str, log_path: Path, reason: str) -> dict:
    found_cid = conv_id or str(task_meta.get("conv_id") or "")
    result_path = str(task_meta.get("result_path") or "")
    return {
        "status": "running",
        "pid": pid,
        "task_id": str(task_meta.get("task_id") or ""),
        "conv_id": found_cid,
        "result_path": result_path,
        "log_path": str(log_path),
        "message": reason,
    }


def _build_done_payload(task_meta: dict, result_path: str, conv_id: str = "") -> dict:
    result_text = _read_text_safe(result_path)
    found_cid = conv_id or str(task_meta.get("conv_id") or "") or _find_conv_id_for_result(result_path)
    payload = {
        "status": "done",
        "task_id": str(task_meta.get("task_id") or ""),
        "result_path": result_path,
        "conv_id": found_cid,
        "result": result_text,
    }
    if task_meta.get("model_tier"):
        payload["model_tier"] = str(task_meta["model_tier"])
    return payload


def _extract_error_message(result: dict) -> str:
    content = result.get("content")
    if isinstance(content, list) and content:
        first = content[0]
        if isinstance(first, dict) and first.get("text"):
            return str(first["text"]).strip()
    return "Tool execution failed"


def _mcp_tasks_dir() -> Path:
    return STATE_DIR / MCP_TASKS_SUBDIR


def _save_modern_task_record(record: dict) -> None:
    tid = str(record.get("taskId") or "").strip()
    if not tid:
        return
    try:
        tasks_dir = _mcp_tasks_dir()
        tasks_dir.mkdir(parents=True, exist_ok=True)
        path = tasks_dir / f"{tid}.json"
        tmp = tasks_dir / f".{tid}.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def _modern_meta() -> dict:
    return {META_SERVER_INFO: SERVER_INFO}


def _modern_result(payload: dict, result_type: str = "complete") -> dict:
    out = dict(payload)
    out["resultType"] = result_type
    out["_meta"] = _modern_meta()
    return out


def _is_modern_request(req: dict) -> bool:
    if req.get("method") == "server/discover":
        return True
    params = req.get("params")
    if isinstance(params, dict):
        meta = params.get("_meta")
        if isinstance(meta, dict) and META_PROTOCOL_VERSION in meta:
            return True
    return False


def _client_supports_tasks(meta: dict) -> bool:
    caps = meta.get(META_CLIENT_CAPABILITIES)
    if not isinstance(caps, dict):
        return False
    exts = caps.get("extensions")
    if not isinstance(exts, dict):
        return False
    return isinstance(exts.get(TASKS_EXTENSION), dict)


_REQUIRED_TOOL_ARGS = {"dispatch": ("dir", "brief_text"), "followup": ("dir", "text", "conv_id")}


def _missing_tool_args(name: str, args: Any) -> list[str]:
    """Reject bad arguments before creating a task, so they surface as -32602 instead of a dead task."""
    if not isinstance(args, dict):
        return list(_REQUIRED_TOOL_ARGS.get(name, ()))
    return [k for k in _REQUIRED_TOOL_ARGS.get(name, ()) if not isinstance(args.get(k), str) or not args[k].strip()]


def _missing_tasks_capability_error() -> dict:
    return {
        "code": -32021,
        "message": "Missing required client capability",
        "data": {"requiredCapabilities": {"extensions": {TASKS_EXTENSION: {}}}},
    }


def _unsupported_version_error(requested: Any) -> dict:
    return {
        "code": -32022,
        "message": "Unsupported protocol version",
        "data": {"supported": SUPPORTED_MODERN_VERSIONS, "requested": str(requested)},
    }


def _run_dispatch(
    project_dir: str,
    brief_text: str,
    timeout: float,
    conv_id: str = "",
    background: bool = False,
    wait_seconds: float = DEFAULT_WAIT_SECONDS,
    model: str = "",
    wait_for_exit: bool = False,
    on_proc: Callable[[subprocess.Popen], None] | None = None,
) -> dict:
    briefs_dir = STATE_DIR / "mcp-briefs"
    logs_dir = STATE_DIR / "mcp-logs"
    briefs_dir.mkdir(parents=True, exist_ok=True)
    logs_dir.mkdir(parents=True, exist_ok=True)
    _cleanup_old_files(briefs_dir)
    _cleanup_old_files(logs_dir)

    stamp = _next_stamp()
    brief_path = briefs_dir / f"brief-{stamp}.md"
    brief_path.write_text(brief_text, encoding="utf-8")
    out_path = logs_dir / f"out-{stamp}.log"
    log_path = logs_dir / f"run-{stamp}.log"

    cmd = [str(CLI_BIN), "--dir", project_dir, "--brief", str(brief_path), "--timeout", str(timeout)]
    if conv_id:
        cmd.extend(["--conv-id", conv_id])
    if (model or "").strip():
        cmd.extend(["--model", model.strip()])

    out_file = out_path.open("w", encoding="utf-8")
    log_file = log_path.open("w", encoding="utf-8")
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=out_file,
            stderr=log_file,
            text=True,
            env=_subprocess_env(),
            start_new_session=True,
        )
    finally:
        out_file.close()
        log_file.close()

    if on_proc is not None:
        try:
            on_proc(proc)
        except Exception:
            pass

    effective_wait = BACKGROUND_PROBE_SECONDS if background else min(max(0.1, float(wait_seconds)), MAX_SYNC_WAIT_SECONDS)
    deadline = time.monotonic() + effective_wait
    rc = proc.wait() if wait_for_exit else None
    while rc is None:
        rc = proc.poll()
        if rc is not None:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.25, remaining))

    task_meta = _find_task_by_pid(proc.pid)
    if rc is None:
        # 仍在后台运行：短暂探测一次已落盘的 task_id/conv_id，若探测期间已退出则直接转入完成/报错分支
        if not task_meta:
            probe_end = time.monotonic() + 0.5
            while time.monotonic() < probe_end:
                rc = proc.poll()
                if rc is not None:
                    break
                task_meta = _find_task_by_pid(proc.pid)
                if task_meta:
                    break
                time.sleep(0.05)
        else:
            rc = proc.poll()

    if rc is None:
        threading.Thread(target=_reap_detached_proc, args=(proc, out_path), daemon=True).start()
        reason = (
            "任务已转入后台执行，请勿重派；稍后调用 status(task_id=...) 或读取 result_path 验收。"
            if background
            else f"已等待 {effective_wait:.0f}s 任务仍在后台运行（已避免触发 3 分钟 MCP 超时），请勿重派；稍后调用 status(task_id=...) 查看进度。"
        )
        payload = _build_running_payload(proc.pid, task_meta, conv_id, log_path, reason)
        return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}]}

    # 进程已结束：清理临时 brief 与 stdout 暂存并读取结果
    stdout_text = _read_text_safe(str(out_path)).strip()
    stderr_text = _read_text_safe(str(log_path)).strip()
    try:
        brief_path.unlink(missing_ok=True)
        out_path.unlink(missing_ok=True)
    except OSError:
        pass

    if rc != 0:
        err = stderr_text or stdout_text or f"exit {rc}"
        return {"isError": True, "content": [{"type": "text", "text": f"执行失败 (exit {rc}): {err}"}]}

    # stdout 与 stderr 已分离，优先取 stdout 最后一行，再回退 task_meta.result_path，彻底不受 stderr 提示日志干扰
    result_path = ""
    if stdout_text:
        cand = stdout_text.splitlines()[-1].strip()
        if cand and (Path(cand).is_file() or not task_meta.get("result_path")):
            result_path = cand
    if not result_path:
        result_path = str(task_meta.get("result_path") or "")

    payload = _build_done_payload(task_meta, result_path, conv_id=conv_id)
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}]}


def _find_task_by_id(tid: str) -> dict:
    tasks_dir = STATE_DIR / "tasks"
    if not tasks_dir.is_dir() or not tid:
        return {}
    exact = tasks_dir / f"{tid}.json"
    if exact.is_file():
        return _read_json_safe(exact)
    for path in sorted(tasks_dir.glob(f"{tid}*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        data = _read_json_safe(path)
        if str(data.get("task_id") or "") == tid:
            return data
    for path in sorted(tasks_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        data = _read_json_safe(path)
        if str(data.get("task_id") or "") == tid or str(data.get("pid") or "") == tid:
            return data
    return {}


def _load_modern_task_from_disk(tid: str) -> dict | None:
    """Recover a modern task snapshot from mcp-tasks/<tid>.json and/or runner state under STATE_DIR/tasks/."""
    if not tid or "/" in tid or ".." in tid:
        return None
    idx_path = _mcp_tasks_dir() / f"{tid}.json"
    idx = _read_json_safe(idx_path) if idx_path.is_file() else {}
    runner_tid = str(idx.get("runner_task_id") or "") if idx else tid
    runner_pid = int(idx.get("runner_pid") or 0) if idx else 0

    runner_meta = _find_task_by_id(runner_tid) if runner_tid else {}
    if not runner_meta and runner_pid > 0:
        runner_meta = _find_task_by_pid(runner_pid)
    if not idx and not runner_meta:
        return None

    created_at = str(idx.get("createdAt") or runner_meta.get("started_at") or _timestamp())
    updated_at = str(idx.get("lastUpdatedAt") or runner_meta.get("finished_at") or created_at)
    ttl_ms = idx.get("ttlMs", TASK_TTL_MS)
    task: dict[str, Any] = {
        "taskId": tid,
        "status": str(idx.get("status") or "working"),
        "createdAt": created_at,
        "lastUpdatedAt": updated_at,
        "ttlMs": ttl_ms,
        "pollIntervalMs": MODERN_POLL_INTERVAL_MS,
    }
    if idx.get("statusMessage"):
        task["statusMessage"] = str(idx["statusMessage"])

    result = idx.get("result") if isinstance(idx.get("result"), dict) else None
    error = idx.get("error") if isinstance(idx.get("error"), dict) else None
    cancel_requested = bool(idx.get("cancel_requested"))

    # If the saved MCP record is already terminal, return it directly.
    if task["status"] in ("completed", "failed", "cancelled"):
        out: dict[str, Any] = {"task": task, "runner_pid": runner_pid, "index": idx}
        if result is not None:
            out["result"] = result
        if error is not None:
            out["error"] = error
        return out

    # Otherwise derive the latest state from the runner JSON file on disk.
    r_status = str(runner_meta.get("status") or "")
    r_pid = int(runner_meta.get("pid") or runner_pid or 0)
    if r_status == "done":
        result_path = str(runner_meta.get("result_path") or "")
        payload = _build_done_payload(runner_meta, result_path)
        task["status"] = "completed"
        task.pop("statusMessage", None)
        task["lastUpdatedAt"] = str(runner_meta.get("finished_at") or updated_at)
        result = {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}], "isError": False}
    elif r_status == "cancelled" or (cancel_requested and not _pid_alive(r_pid)):
        task["status"] = "cancelled"
        task["statusMessage"] = "Task cancelled by client"
        task["lastUpdatedAt"] = str(runner_meta.get("finished_at") or updated_at)
    elif r_status in ("failed", "timeout", "exited") or (r_pid > 0 and not _pid_alive(r_pid)):
        # A runner failure is a tool-level error, not a JSON-RPC fault: the Tasks
        # extension requires `completed` with `isError: true` for it.
        if r_status in ("failed", "timeout", "exited"):
            msg = str(runner_meta.get("error") or f"Runner exited with status {r_status}")
        else:
            msg = "Runner process exited unexpectedly"
        task["status"] = "completed"
        task["statusMessage"] = msg
        task["lastUpdatedAt"] = str(runner_meta.get("finished_at") or updated_at)
        result = {"content": [{"type": "text", "text": f"执行失败: {msg}"}], "isError": True}
    else:
        task["status"] = "working"

    out = {"task": task, "runner_pid": r_pid, "index": idx}
    if result is not None:
        out["result"] = result
    if error is not None:
        out["error"] = error
    return out


def _run_status(show_all: bool = False, task_id: str = "") -> dict:
    tid = (task_id or "").strip()
    if tid:
        meta = _find_task_by_id(tid)
        if not meta:
            return {"isError": True, "content": [{"type": "text", "text": f"未找到任务记录：{tid}"}]}
        result_path = str(meta.get("result_path") or "")
        result_text = _read_text_safe(result_path)
        payload = {
            "task_id": str(meta.get("task_id") or tid),
            "status": meta.get("status") or meta.get("app_state") or "unknown",
            "conv_id": meta.get("conv_id") or "",
            "dir": meta.get("dir") or "",
            "pid": meta.get("pid"),
            "elapsed_sec": meta.get("elapsed_sec"),
            "error": meta.get("error") or "",
            "exit_code": meta.get("exit_code"),
            "result_path": result_path,
            "result": result_text,
        }
        if meta.get("model_tier"):
            payload["model_tier"] = str(meta["model_tier"])
        pending = _public_pending(meta.get("pending_confirmation"))
        if pending:
            payload["pending_confirmation"] = pending
            payload["message"] = (
                f"Gemini 在等确认：{pending.get('title')}。把问题告诉用户，按用户决定调用 "
                f"respond(task_id, choice)；可选 {', '.join(pending.get('options') or [])}。"
            )
        if meta.get("confirmations"):
            payload["confirmations"] = meta["confirmations"]
        return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}]}

    cmd = [str(CLI_BIN), "status"]
    if show_all:
        cmd.append("--all")
    proc = subprocess.run(cmd, capture_output=True, text=True, env=_subprocess_env())
    text = (proc.stdout or proc.stderr or "").strip()
    return {
        "isError": proc.returncode != 0,
        "content": [{"type": "text", "text": text or f"exit {proc.returncode}"}],
    }


def handle_request(
    req: dict,
    *,
    wait_for_exit: bool = False,
    on_proc: Callable[[subprocess.Popen], None] | None = None,
) -> dict | None:
    method = req.get("method")
    req_id = req.get("id")
    params = req.get("params") or {}

    if method == "notifications/initialized" or req_id is None:
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == "dispatch":
            res = _run_dispatch(
                args["dir"],
                args["brief_text"],
                _resolve_timeout_minutes(args),
                wait_for_exit=wait_for_exit,
                background=bool(args.get("background", False)),
                wait_seconds=float(args.get("wait_seconds", DEFAULT_WAIT_SECONDS)),
                model=str(args.get("model") or ""),
                on_proc=on_proc,
            )
        elif name == "followup":
            res = _run_dispatch(
                args["dir"],
                args["text"],
                _resolve_timeout_minutes(args),
                conv_id=args["conv_id"],
                wait_for_exit=wait_for_exit,
                background=bool(args.get("background", False)),
                wait_seconds=float(args.get("wait_seconds", DEFAULT_WAIT_SECONDS)),
                model=str(args.get("model") or ""),
                on_proc=on_proc,
            )
        elif name == "respond":
            res = _run_respond(
                str(args.get("task_id", "")),
                str(args.get("choice", "")),
                str(args.get("confirmation_id", "")),
            )
        elif name == "status":
            res = _run_status(
                bool(args.get("all", False)),
                task_id=str(args.get("task_id", "")),
            )
        else:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown tool: {name}"}}
        return {"jsonrpc": "2.0", "id": req_id, "result": res}

    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def _emit_json(payload: dict) -> None:
    line = json.dumps(payload, ensure_ascii=False) + "\n"
    with _STDOUT_LOCK:
        sys.stdout.write(line)
        sys.stdout.flush()


def _dispatch_worker(req: dict) -> None:
    try:
        resp = handle_request(req)
    except Exception as exc:
        req_id = req.get("id")
        if req_id is None:
            return
        resp = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": f"Internal error: {exc}"}}
    if resp is not None:
        _emit_json(resp)


class TaskSession:
    """Dual-era stdio request router sharing one task table, concurrency cap, and runner helpers."""

    def __init__(self):
        self.enabled = False
        self.lock = threading.Lock()
        self.tasks: dict[str, dict[str, Any]] = {}

    def _prune_expired_locked(self, now: float) -> None:
        for tid, entry in list(self.tasks.items()):
            if entry["final"] is not None and entry["expires"] <= now:
                del self.tasks[tid]

    def _active_count_locked(self) -> int:
        return sum(entry["final"] is None for entry in self.tasks.values())

    def _modern_task_result(self, entry: dict[str, Any], req_meta: dict | None = None) -> dict:
        payload = dict(entry["task"])
        if payload.get("status") == "working":
            runner = _runner_meta(str(entry.get("runner_task_id") or ""), int(entry.get("runner_pid") or 0))
            _attach_pending_confirmation(payload, runner, req_meta or {})
        status = payload.get("status")
        final = entry.get("final") or {}
        if status == "completed" and "result" in final:
            payload["result"] = final["result"]
        elif status == "failed" and "error" in final:
            payload["error"] = final["error"]
        return _modern_result(payload, result_type="complete")

    def _persist_modern_entry(self, entry: dict[str, Any]) -> None:
        task = entry["task"]
        final = entry.get("final") or {}
        record: dict[str, Any] = {
            "taskId": task["taskId"],
            "status": task["status"],
            "createdAt": task["createdAt"],
            "lastUpdatedAt": task["lastUpdatedAt"],
            "ttlMs": task["ttlMs"],
            "runner_pid": int(entry.get("runner_pid") or 0),
            "runner_task_id": str(entry.get("runner_task_id") or ""),
            "cancel_requested": bool(entry.get("cancel_requested")),
        }
        if task.get("statusMessage"):
            record["statusMessage"] = task["statusMessage"]
        if task["status"] == "completed" and "result" in final:
            record["result"] = final["result"]
        elif task["status"] == "failed" and "error" in final:
            record["error"] = final["error"]
        _save_modern_task_record(record)

    def _modern_sync_worker(self, req: dict) -> None:
        rid = req.get("id")
        try:
            resp = handle_request(req)
            if resp is None:
                return
            if "error" in resp:
                _emit_json(resp)
                return
            res = dict(resp["result"])
            res["isError"] = bool(res.get("isError", False))
            _emit_json({"jsonrpc": "2.0", "id": rid, "result": _modern_result(res, result_type="complete")})
        except Exception as exc:
            if rid is None:
                return
            _emit_json({"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": f"Internal error: {exc}"}})

    def _handle_modern(self, req: dict, pool: concurrent.futures.ThreadPoolExecutor | None = None) -> bool:
        method = req.get("method")
        params = req.get("params") or {}
        rid = req.get("id")
        response: dict[str, Any] = {"jsonrpc": "2.0", "id": rid}

        meta = params.get("_meta")
        if not isinstance(meta, dict):
            _emit_json({**response, "error": {"code": -32602, "message": f"Missing required _meta field: {META_PROTOCOL_VERSION}"}})
            return True

        req_version = meta.get(META_PROTOCOL_VERSION)
        if not isinstance(req_version, str) or not req_version:
            _emit_json({**response, "error": {"code": -32602, "message": f"Missing required _meta field: {META_PROTOCOL_VERSION}"}})
            return True
        if req_version != MODERN_VERSION:
            _emit_json({**response, "error": _unsupported_version_error(req_version)})
            return True

        if not isinstance(meta.get(META_CLIENT_CAPABILITIES), dict):
            _emit_json({**response, "error": {"code": -32602, "message": f"Missing required _meta field: {META_CLIENT_CAPABILITIES}"}})
            return True

        if method == "server/discover":
            result = _modern_result(
                {
                    "supportedVersions": SUPPORTED_MODERN_VERSIONS,
                    "capabilities": {
                        "tools": {},
                        "extensions": {TASKS_EXTENSION: {}},
                    },
                    "instructions": SERVER_INSTRUCTIONS,
                    "ttlMs": DISCOVER_TTL_MS,
                    "cacheScope": "public",
                }
            )
            _emit_json({**response, "result": result})
            return True

        if method == "ping":
            _emit_json({**response, "result": _modern_result({})})
            return True

        if method == "tools/list":
            result = _modern_result(
                {
                    "tools": TOOLS,
                    "ttlMs": TOOLS_LIST_TTL_MS,
                    "cacheScope": "public",
                }
            )
            _emit_json({**response, "result": result})
            return True

        if method == "tools/call":
            name = params.get("name")
            if name in TASK_TOOLS and _client_supports_tasks(meta):
                missing = _missing_tool_args(name, params.get("arguments"))
                if missing:
                    _emit_json({**response, "error": {"code": -32602, "message": f"Missing required arguments for {name}: {', '.join(missing)}"}})
                    return True
                with self.lock:
                    now = time.monotonic()
                    self._prune_expired_locked(now)
                    if self._active_count_locked() >= MAX_ACTIVE_TASKS:
                        _emit_json({**response, "error": {"code": -32603, "message": "Too many active tasks"}})
                        return True
                    _cleanup_old_files(_mcp_tasks_dir())
                    tid = uuid.uuid4().hex
                    stamp = _timestamp()
                    task = {
                        "taskId": tid,
                        "status": "working",
                        "statusMessage": f"Dispatched {name} to gemini-app-run.",
                        "createdAt": stamp,
                        "lastUpdatedAt": stamp,
                        "ttlMs": TASK_TTL_MS,
                        "pollIntervalMs": MODERN_POLL_INTERVAL_MS,
                    }
                    entry: dict[str, Any] = {
                        "era": "modern",
                        "task": task,
                        "expires": now + TASK_TTL_MS / 1000,
                        "final": None,
                        "waiting": [],
                        "proc": None,
                        "runner_pid": 0,
                        "runner_task_id": "",
                        "cancel_requested": False,
                    }
                    self.tasks[tid] = entry
                    self._persist_modern_entry(entry)
                    _emit_json({**response, "result": _modern_result(task, result_type="task")})
                    threading.Thread(target=self._run, args=(tid, req), daemon=True).start()
                    return True
            if pool is not None:
                pool.submit(self._modern_sync_worker, req)
            else:
                self._modern_sync_worker(req)
            return True

        if method in ("tasks/get", "tasks/update", "tasks/cancel"):
            if not _client_supports_tasks(meta):
                _emit_json({**response, "error": _missing_tasks_capability_error()})
                return True
            tid = params.get("taskId")
            if not isinstance(tid, str) or not tid:
                _emit_json({**response, "error": {"code": -32602, "message": "Invalid or missing taskId"}})
                return True

            if method == "tasks/get":
                with self.lock:
                    self._prune_expired_locked(time.monotonic())
                    entry = self.tasks.get(tid)
                    if entry and entry.get("era") == "modern":
                        _emit_json({**response, "result": self._modern_task_result(entry, meta)})
                        return True
                recovered = _load_modern_task_from_disk(tid)
                if not recovered:
                    _emit_json({**response, "error": {"code": -32602, "message": f"Task not found: {tid}"}})
                    return True
                payload = dict(recovered["task"])
                if payload["status"] == "completed" and "result" in recovered:
                    payload["result"] = recovered["result"]
                elif payload["status"] == "failed" and "error" in recovered:
                    payload["error"] = recovered["error"]
                elif payload["status"] == "working":
                    idx = recovered.get("index") or {}
                    runner = _runner_meta(str(idx.get("runner_task_id") or ""), int(recovered.get("runner_pid") or 0))
                    _attach_pending_confirmation(payload, runner, meta)
                _emit_json({**response, "result": _modern_result(payload, result_type="complete")})
                return True

            if method == "tasks/update":
                with self.lock:
                    entry = self.tasks.get(tid)
                    exists = bool(entry and entry.get("era") == "modern")
                    runner_ref = (str(entry.get("runner_task_id") or ""), int(entry.get("runner_pid") or 0)) if exists else None
                recovered = None if exists else _load_modern_task_from_disk(tid)
                if not exists and not recovered:
                    _emit_json({**response, "error": {"code": -32602, "message": f"Task not found: {tid}"}})
                    return True
                if runner_ref is None:
                    idx = recovered.get("index") or {}
                    runner_ref = (str(idx.get("runner_task_id") or ""), int(recovered.get("runner_pid") or 0))
                _apply_input_responses(_runner_meta(*runner_ref), params.get("inputResponses"))
                _emit_json({**response, "result": _modern_result({})})
                return True

            # tasks/cancel: cooperative SIGTERM to runner PID only
            target_pid = 0
            with self.lock:
                entry = self.tasks.get(tid)
                if entry and entry.get("era") == "modern":
                    if entry["final"] is not None:
                        _emit_json({**response, "result": _modern_result({})})
                        return True
                    entry["cancel_requested"] = True
                    target_pid = int(entry.get("runner_pid") or 0)
                    if entry.get("proc") is not None:
                        target_pid = int(entry["proc"].pid or target_pid)
                    self._persist_modern_entry(entry)
                    _emit_json({**response, "result": _modern_result({})})
                    if target_pid > 0:
                        _terminate_runner_pid(target_pid)
                    return True

            recovered = _load_modern_task_from_disk(tid)
            if not recovered:
                _emit_json({**response, "error": {"code": -32602, "message": f"Task not found: {tid}"}})
                return True
            if recovered["task"]["status"] == "working":
                r_pid = int(recovered.get("runner_pid") or 0)
                idx = dict(recovered.get("index") or {})
                if r_pid > 0:
                    _terminate_runner_pid(r_pid)
                idx.update(
                    {
                        "taskId": tid,
                        "status": "cancelled" if (r_pid <= 0 or not _pid_alive(r_pid)) else "working",
                        "statusMessage": "Task cancelled by client",
                        "createdAt": recovered["task"]["createdAt"],
                        "lastUpdatedAt": _timestamp(),
                        "ttlMs": recovered["task"].get("ttlMs", TASK_TTL_MS),
                        "runner_pid": r_pid,
                        "cancel_requested": True,
                    }
                )
                _save_modern_task_record(idx)
            _emit_json({**response, "result": _modern_result({})})
            return True

        _emit_json({**response, "error": {"code": -32601, "message": f"Method not found: {method}"}})
        return True

    def receive(self, req: dict, pool: concurrent.futures.ThreadPoolExecutor | None = None) -> bool:
        """Handle modern stateless RPCs and legacy 2025-11-25 task RPCs on the reader thread."""
        method = req.get("method")
        params = req.get("params") or {}
        rid = req.get("id")
        if rid is None:
            return False
        response = {"jsonrpc": "2.0", "id": rid}
        if not isinstance(params, dict):
            _emit_json({**response, "error": {"code": -32602, "message": "Expected params object"}})
            return True

        # Modern 2026-07-28 stateless path (server/discover or per-request _meta protocolVersion)
        if _is_modern_request(req):
            return self._handle_modern(req, pool=pool)

        # Legacy handshake path (2024-11-05 / 2025-11-25)
        if method == "initialize":
            self.enabled = params.get("protocolVersion") == TASK_VERSION
            if self.enabled:
                result = handle_request(req)["result"]
                result["protocolVersion"] = TASK_VERSION
                result["capabilities"]["tasks"] = {"requests": {"tools": {"call": {}}}}
                _emit_json({**response, "result": result})
                return True
        if not self.enabled:
            return False
        if method == "tools/list":
            tools = [
                dict(t, execution={"taskSupport": "optional"}) if t["name"] in TASK_TOOLS else t
                for t in TOOLS
            ]
            _emit_json({**response, "result": {"tools": tools}})
            return True
        create = method == "tools/call" and "task" in params
        if not create and method not in ("tasks/get", "tasks/result"):
            return False

        with self.lock:
            now = time.monotonic()
            self._prune_expired_locked(now)
            if create:
                if params.get("name") not in TASK_TOOLS:
                    response["error"] = {"code": -32601, "message": "Tool does not support tasks"}
                elif not self._valid_options(params["task"]):
                    response["error"] = {"code": -32602, "message": "Invalid task options"}
                elif self._active_count_locked() >= MAX_ACTIVE_TASKS:
                    response["error"] = {"code": -32000, "message": "Too many active tasks"}
                else:
                    tid = uuid.uuid4().hex
                    stamp = _timestamp()
                    task = {
                        "taskId": tid,
                        "status": "working",
                        "createdAt": stamp,
                        "lastUpdatedAt": stamp,
                        "ttl": TASK_TTL_MS,
                        "pollInterval": 2000,
                    }
                    self.tasks[tid] = {
                        "era": "legacy",
                        "task": task,
                        "expires": now + TASK_TTL_MS / 1000,
                        "final": None,
                        "waiting": [],
                        "proc": None,
                        "runner_pid": 0,
                        "runner_task_id": "",
                        "cancel_requested": False,
                    }
                    # Publish the ID before even a fast failure can emit a notification.
                    _emit_json({**response, "result": {"task": task}})
                    threading.Thread(target=self._run, args=(tid, req), daemon=True).start()
                    return True
            else:
                tid = params.get("taskId")
                entry = self.tasks.get(tid) if isinstance(tid, str) else None
                if not entry or entry.get("era") != "legacy":
                    response["error"] = {"code": -32602, "message": "Unknown taskId"}
                elif method == "tasks/get":
                    response["result"] = entry["task"]
                elif entry["final"]:
                    response.update(entry["final"])
                else:
                    # Complete deferred requests on transition, keeping ping/status responsive.
                    entry["waiting"].append(response)
                    return True
            _emit_json(response)
        return True

    @staticmethod
    def _valid_options(options) -> bool:
        if not isinstance(options, dict):
            return False
        ttl = options.get("ttl", 0)
        return type(ttl) is int and ttl >= 0

    def _run(self, tid: str, req: dict) -> None:
        with self.lock:
            entry = self.tasks[tid]
            era = entry.get("era", "legacy")
            if era == "modern" and entry.get("cancel_requested"):
                entry["task"].update(status="cancelled", statusMessage="Task cancelled by client", lastUpdatedAt=_timestamp())
                entry["final"] = {}
                self._persist_modern_entry(entry)
                return

        def on_proc(proc: subprocess.Popen) -> None:
            with self.lock:
                cur = self.tasks.get(tid)
                if cur is None:
                    return
                cur["proc"] = proc
                cur["runner_pid"] = proc.pid
                if era == "modern":
                    self._persist_modern_entry(cur)
                if cur.get("cancel_requested"):
                    _terminate_runner_pid(proc.pid)

        try:
            result = handle_request(req, wait_for_exit=True, on_proc=on_proc)["result"]
            if era == "legacy":
                result["_meta"] = {"io.modelcontextprotocol/related-task": {"taskId": tid}}
                final: dict[str, Any] = {"result": result}
                status = "failed" if result.get("isError") else "completed"
                status_message = ""
            else:
                # Runner failures are tool-level errors. The Tasks extension forbids
                # `failed` for them: report `completed` with `isError: true`.
                is_error = bool(result.get("isError"))
                final = {"result": {"content": result.get("content", []), "isError": is_error}}
                status = "completed"
                status_message = _extract_error_message(result) if is_error else ""
        except Exception as exc:
            final = {"error": {"code": -32603, "message": str(exc)}}
            status = "failed"
            status_message = str(exc)

        with self.lock:
            entry = self.tasks[tid]
            runner_pid = int(entry.get("runner_pid") or 0)
            if runner_pid > 0 and not entry.get("runner_task_id"):
                meta = _find_task_by_pid(runner_pid)
                if meta.get("task_id"):
                    entry["runner_task_id"] = str(meta["task_id"])

            if era == "modern":
                if entry.get("cancel_requested"):
                    entry["task"].update(
                        status="cancelled",
                        statusMessage="Task cancelled by client",
                        lastUpdatedAt=_timestamp(),
                    )
                    entry["final"] = {}
                else:
                    update_fields: dict[str, Any] = {"status": status, "lastUpdatedAt": _timestamp()}
                    if status_message:
                        update_fields["statusMessage"] = status_message
                    else:
                        entry["task"].pop("statusMessage", None)
                    entry["task"].update(update_fields)
                    entry["final"] = final
                self._persist_modern_entry(entry)
                return

            # Legacy 2025-11-25 notification and deferred tasks/result completion
            entry["task"].update(status=status, lastUpdatedAt=_timestamp())
            entry["final"] = final
            try:
                _emit_json({"jsonrpc": "2.0", "method": "notifications/tasks/status", "params": entry["task"]})
                for response in entry["waiting"]:
                    _emit_json({**response, **final})
            except (OSError, ValueError):
                # The stdio client disconnected. Runner output remains on disk.
                pass
            entry["waiting"].clear()


def main() -> int:
    session = TaskSession()
    # 轻量并发处理 tools/call，确保长时 dispatch/followup 等待期间同一 stdio 连接上的 status/ping 立即响应
    with concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="mcp-worker") as pool:
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as exc:
                _emit_json({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}})
                continue
            if session.receive(req, pool=pool):
                continue
            method = req.get("method")
            if method == "tools/call":
                pool.submit(_dispatch_worker, req)
            else:
                _dispatch_worker(req)
    return 0


if __name__ == "__main__":
    sys.exit(main())
