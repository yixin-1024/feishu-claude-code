"""
本地调用 Claude Code CLI 的统一入口。

两种后端：
  - "pty"   （默认）→ claude_pty.run_claude：在 PTY 里跑交互式 claude，结构化
                       事件靠 tail ~/.claude/projects/<cwd>/<sid>.jsonl 拿到。
                       不依赖 --print，可以保留 slash 命令 / 权限 UX / plan
                       mode 等交互式 Claude Code 的完整行为。
  - "print" → 本文件 _run_claude_print：经典 `claude --print --output-format
              stream-json` 子进程模式，按 token 级 delta 解析。

通过 CLAUDE_RUNNER 环境变量切换，默认 pty。

两种模式共享：
  - 复用 ~/.claude/ 中已有的 Max 订阅登录凭证
  - 相同的对外签名：run_claude(message, session_id, ...) →
        (full_text, new_session_id, used_fresh_session_fallback)
  - 相同的回调协议：on_text_chunk / on_tool_use / on_process_start / on_usage
"""

import asyncio
import json
import os
import subprocess as sp
import sys
import uuid
from collections.abc import Callable
from typing import Any

import compact_window
import session_branch
from bot_config import (
    CLAUDE_CLI,
    CLAUDE_EFFORT_LEVELS,
    CLAUDE_WALL_CLOCK_LIMIT_DEFAULT,
    PERMISSION_MODE,
    resolve_claude_wall_clock_limit,
)

# ── 后端选择 ──────────────────────────────────────────────────
# 默认走 PTY 后端；线上要回退到 -p 时设置 CLAUDE_RUNNER=print
_RUNNER_BACKEND = os.getenv("CLAUDE_RUNNER", "pty").strip().lower()

IDLE_TIMEOUT = 300  # 5 分钟无输出且无子进程 → 视为挂死
# CLI 压缩上下文（对话太长时自动做，也可能是用户发的 /compact）期间报给卡片的状态文字，
# 走 on_status 的 "compact" 档。
COMPACTING_LABEL = "🗜 压缩上下文中"
_CHECK_INTERVAL = 30  # 静默时每 30 秒检查一次子进程
# 有子进程但 Claude 端持续无新输出的"卡死"上限。
# 专治 tail -f / watch / npm run dev：子进程一直在但 Claude 端再也不产出。
# 留得比 IDLE_TIMEOUT 宽，避免误杀正常长编译/长安装。
STUCK_CHILD_TIMEOUT = int(os.getenv("STUCK_CHILD_TIMEOUT_SEC", "3600"))  # 1 小时
# 单轮 wall-clock 最终保险：无论是否还在产出，都会强杀，防 runaway loop。
# 默认 60 分钟，可用 CLAUDE_WALL_CLOCK_LIMIT_SEC（或 <PROFILE>_ 前缀）改；设 0 = 永不。
# 具体解析见 bot_config.resolve_claude_wall_clock_limit。
WALL_CLOCK_LIMIT = CLAUDE_WALL_CLOCK_LIMIT_DEFAULT  # 兼容旧引用；实际取值按 env 动态解析


def _has_children(pid: int) -> bool:
    """进程是否有活跃子进程（说明在跑 bash 命令、编译等）。"""
    try:
        result = sp.run(["pgrep", "-P", str(pid)], capture_output=True, timeout=5, check=False)
        return result.returncode == 0
    except Exception:
        return False


def _extract_text_content(value) -> str:
    """Extract final assistant text from Claude CLI result payload."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(item.get("text", ""))
        return "".join(parts)
    return ""


# 用量墙 / 限流：重试无益，得等配额恢复。
_RATE_LIMIT_PATTERNS = (
    "rate_limit",
    "rate limit",
    "usage limit",
    "session limit",
    "quota exceeded",
    "resource_exhausted",
    "resource has been exhausted",
    "429 too many requests",
    "error 429",
)

# 模型侧 safeguards 拦截（"Fable 5's safeguards flagged this message ...
# change your model"）：同一模型重试 / 续跑必然再被拦，不属于瞬时抖动。
# dispatcher 对它有专项处理：不重试，自动降级模型后 resume 续跑。
_SAFEGUARDS_ERR_PATTERNS = ("safeguards flagged",)


def is_safeguards_error_text(blob: str) -> bool:
    """错误文本是否为模型 safeguards 拦截（换模型才有救，重试无益）。"""
    low = (blob or "").lower()
    return any(p in low for p in _SAFEGUARDS_ERR_PATTERNS)


# --resume 的 session 已经不在本机：Claude Code 默认 cleanupPeriodDays=30 会删
# ~/.claude/projects/*/<sid>.jsonl，而 thread→session 绑定永不过期，老话题一回消息
# 就拿几十天前的 sid 去 resume。CLI 返回 subtype=error_during_execution +
# duration_ms=0 + errors=["No conversation found with session ID: …"]（退出码 0，
# result 为空），光看 subtype 完全看不出真因。重试同一个 sid 必然再挂，只能换新 session。
_SESSION_MISSING_ERR_PATTERNS = ("no conversation found with session id",)


def is_session_missing_error_text(blob: str) -> bool:
    """错误文本是否为「resume 的 session 已不存在」（换新 session 才有救）。"""
    low = (blob or "").lower()
    return any(p in low for p in _SESSION_MISSING_ERR_PATTERNS)


class ClaudeConfigError(RuntimeError):
    """CLI 启动失败时仍可能给出一个新 session_id，不能用它替换原话题的会话。"""

    cc_session_id = None
    cc_retryable_resume = False

    def __init__(self):
        super().__init__("Claude Code 无法解析本机配置文件的 JSON，本轮未能启动。请在配置修复后重发原消息。")


def _is_config_json_error(blob: str) -> bool:
    low = blob.lower()
    return (
        "configuration error in" in low
        and ".claude.json" in low
        and ("json parse error" in low or "unable to parse json" in low)
    )


# 重试无益的错误：认证 / 余额 / 请求本身不合法 / CLI 参数错。命中这些才不自动续跑；
# 其余一律按「上游瞬时抖动」处理（流中断、5xx、overloaded、连接被掐、CLI 自己炸…），
# 因为崩溃前的 session JSONL 是干净可 --resume 的，续跑基本能恢复。
# ⚠️ 这里是「黑名单」而不是「白名单」：上游错误文案变来变去（"Response stalled
# mid-stream" / "Connection closed mid-response" / …），白名单漏一个就等于中断不续跑。
_FATAL_ERR_PATTERNS = (_RATE_LIMIT_PATTERNS + _SAFEGUARDS_ERR_PATTERNS + _SESSION_MISSING_ERR_PATTERNS) + (
    "invalid api key",
    "invalid_api_key",
    "authentication_error",
    "authentication failed",
    "permission_error",
    "credit balance",
    "prompt is too long",
    "context_length",
    "invalid_request_error",
    "unknown option",
    "unknown argument",
)


def is_fatal_error_text(blob: str, status=None) -> bool:
    """错误文本 / HTTP 状态码是否属于「重试无益」（不该自动续跑）。

    4xx（除 408/409/425/429 这类可重试的）视为请求侧问题；429 与文案里的用量墙
    信号同样算 fatal。其余（5xx、无状态码的流中断、连接错误）都算瞬时抖动。
    """
    low = (blob or "").lower()
    if isinstance(status, int) and 400 <= status < 500 and status not in (408, 409, 425):
        return True
    return _is_config_json_error(low) or any(p in low for p in _FATAL_ERR_PATTERNS)


def _extract_errors_text(data: dict) -> str:
    """把 result 事件的 errors[] 摊平成一行文本；没有就返回空串。"""
    errors = data.get("errors")
    if isinstance(errors, str):
        return errors.strip()
    if not isinstance(errors, list):
        return ""
    parts = []
    for item in errors:
        if isinstance(item, str):
            piece = item.strip()
        elif isinstance(item, dict):
            piece = str(item.get("message") or item.get("error") or item).strip()
        else:
            piece = str(item).strip()
        if piece:
            parts.append(piece)
    return "; ".join(parts)


def _classify_result_error(data: dict, text: str):
    """判断 stream-json 的 result 事件是不是错误结果。

    返回 (人类可读错误消息, 是否瞬时可 resume 恢复)；正常结果返回 None。
    字段以实测 CLI 2.1.201 为准：subtype='success'/'error_during_execution'…、
    is_error=bool、api_error_status=int|None、result=错误文本（流中断时是
    "API Error: Response stalled mid-stream. ..." 或 "API Error: Connection closed
    mid-response. ..."，此时 subtype 可能仍是 'success' 只有 is_error=true）。

    ⚠️ 有一类错误 result 是空的、真因只在 errors[] 里（如 resume 了已被清理的
    session）。不读 errors 的话 detail 会回落成 subtype，错误卡变成
    "error_during_execution：error_during_execution" 这种自我复读。
    """
    subtype = str(data.get("subtype") or "")
    is_error = data.get("is_error") is True
    if not is_error and subtype in ("", "success"):
        return None
    status = data.get("api_error_status")
    errors_text = _extract_errors_text(data)
    detail = (text or "").strip() or errors_text or subtype or "unknown error"
    blob = f"{text}\n{errors_text}\n{subtype}"
    if status == 429 or any(p in blob.lower() for p in _RATE_LIMIT_PATTERNS):
        return (f"Claude Max 用量已达上限：{detail}", False)
    transient = not is_fatal_error_text(blob, status)
    # 流被掐断时 subtype 仍可能是 'success'——别把这个词打到错误卡上误导用户
    label = subtype if subtype and subtype != "success" else "stream_error"
    http_part = f", HTTP {status}" if isinstance(status, int) else ""
    return (f"Claude API 错误（{label}{http_part}）：{detail}", transient)


def _runner_backend_from_env(extra_env: dict | None) -> str:
    return (
        ((extra_env or {}).get("CLAUDE_RUNNER") or os.getenv("CLAUDE_RUNNER", _RUNNER_BACKEND) or "pty").strip().lower()
    )


def _cc_lark_cli_args(extra_env: dict | None) -> list[str]:
    """Build cc-lark specific Claude CLI flags shared by print and PTY modes."""
    args: list[str] = []
    default_deny = "Task,Workflow,SendMessage,RemoteTrigger,ScheduleWakeup,Monitor,CronCreate,CronDelete,CronList"
    deny = os.getenv("CC_LARK_DISALLOWED_TOOLS", default_deny).strip()
    if deny:
        args += ["--disallowedTools", deny]

    cc_cfg = cc_lark_mcp_config(extra_env, log_tag="claude_runner")
    if cc_cfg:
        args += ["--mcp-config", json.dumps(cc_cfg)]
    return args


def cc_lark_mcp_config(extra_env: dict | None, log_tag: str = "cc-mcp") -> dict | None:
    """本轮的 cc-lark 运行时 MCP 配置（Claude `--mcp-config` 的 JSON 形状）。

    没有话题上下文（私聊直跑 / 非 bot 调用）或 CC_LARK_WAKE_MCP=0 时返回 None。
    CC_LARK_* 显式写进 server 的 env，不靠继承——并发话题各拿各的。
    qoder 的 `--mcp-config` 也吃这个形状，两边共用。
    """
    if not (extra_env or {}).get("CC_LARK_THREAD_ID"):
        return None
    if os.getenv("CC_LARK_WAKE_MCP", "1") == "0":
        return None
    try:
        cc_server = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cc_mcp_server.py")
        if not os.path.isfile(cc_server):
            return None
        cc_env = {
            k: str(v)
            for k, v in (extra_env or {}).items()
            if k.startswith("CC_LARK_") and k != "CC_LARK_CONTROL_TOKEN" and v is not None
        }
        # 能力闸门支持 per-profile 覆盖（<PROFILE>_<FLAG> 优先于全局 <FLAG>）。
        from bot_config import resolve_cc_lark_gates

        cc_env.update(resolve_cc_lark_gates((extra_env or {}).get("CC_LARK_PROFILE") or ""))
        return {"mcpServers": {"cc-lark": {"command": sys.executable, "args": [cc_server], "env": cc_env}}}
    except Exception as exc:
        print(f"[{log_tag}] cc-mcp 注入跳过: {type(exc).__name__}: {exc}", flush=True)
        return None


async def _fire_callback(cb, *args):
    if cb is None:
        return
    if asyncio.iscoroutinefunction(cb):
        await cb(*args)
    else:
        cb(*args)


# ── 运行中插话（print 后端 + --input-format stream-json）────────────────
# 默认关；CLAUDE_PRINT_STREAM_INPUT=1 打开。打开后 stdin 不再写完就关，dispatcher
# 拿到 RunInput 句柄，可以往正在跑的进程里补消息、软中断。实测（CLI 2.1.289，
# 2026-10-06，调研文档见 memory project_print_stream_input_injection）：
#   priority=next  在下一个工具调用的间隙并进当前轮（长命令 / 纯文本长回答期间要等那一步结束）
#   priority=now   当前轮立刻以 aborted_* 结束，同进程同上下文新开一轮
#   priority=later 当前轮正常结束后，同进程接着跑
#   control interrupt  当场结束正在跑的工具，进程不退出
# 关 stdin 时已经写进去、还在排队的消息照样会跑完再退出，所以「关」永远不丢消息；
# 唯一要处理的竞态是「关了之后还想写」——send 返回 None，调用方退回排队。


def stream_input_enabled(extra_env: dict | None = None) -> bool:
    raw = (extra_env or {}).get("CLAUDE_PRINT_STREAM_INPUT")
    if raw is None:
        raw = os.getenv("CLAUDE_PRINT_STREAM_INPUT", "")
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def ask_user_supported(permission_mode: str | None = None, extra_env: dict | None = None) -> bool:
    """AskUserQuestion 能不能接成 Lark 提问卡（见 ask_user.py）。

    要 print 后端 + stream-json 输入（得往 stdin 回 control_response），且只在全自动
    模式下开：加了 `--permission-prompt-tool stdio` 之后，非全自动模式里每个要授权的
    工具都会来问，那套交互 bot 没接（之前这些在 -p 下是直接拒）。
    CC_LARK_ASK_USER=0 整个关掉。
    """
    if (os.getenv("CC_LARK_ASK_USER", "1") or "1").strip().lower() in ("0", "false", "off", "no"):
        return False
    if _runner_backend_from_env(extra_env) != "print" or not stream_input_enabled(extra_env):
        return False
    return (permission_mode or PERMISSION_MODE) == "bypassPermissions"


_ASK_DENY_MSG = (
    "用户没有在 Lark 卡片上回答（超时、任务被停，或者卡片发不出去）。"
    "不要再调用 AskUserQuestion；把问题和选项写进你的最终回复里，结束本轮，等用户回复。"
)


async def _answer_control_request(run_input: "RunInput", data: dict, on_ask_user) -> None:
    """CLI 发来的 control_request（目前只有 can_use_tool）：回一个 control_response。

    AskUserQuestion → 交给 on_ask_user 等用户答，答了 allow + answers，没答 deny；
    别的工具一律 deny（全自动模式下本来就不会来问，这里只是兜底，别让 CLI 干等）。
    """
    rid = data.get("request_id")
    req = data.get("request") or {}
    if req.get("subtype") != "can_use_tool":
        run_input._write(
            {
                "type": "control_response",
                "response": {
                    "subtype": "error",
                    "request_id": rid,
                    "error": f"cc-lark 不支持控制请求 {req.get('subtype')!r}",
                },
            }
        )
        await run_input._drain()
        return
    tool = str(req.get("tool_name") or "")
    inp = req.get("input") if isinstance(req.get("input"), dict) else {}
    if tool == "AskUserQuestion" and on_ask_user is not None:
        try:
            answers = await on_ask_user(inp)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[ask] on_ask_user 失败: {type(e).__name__}: {e}", flush=True)
            answers = None
        if answers:
            resp = {"behavior": "allow", "updatedInput": {**inp, "answers": answers}}
        else:
            resp = {"behavior": "deny", "message": _ASK_DENY_MSG}
    else:
        resp = {"behavior": "deny", "message": f"cc-lark 是非交互环境，没法向用户申请 {tool or '这个工具'} 的权限。"}
    run_input._write(
        {"type": "control_response", "response": {"subtype": "success", "request_id": rid, "response": resp}}
    )
    await run_input._drain()


class RunInput:
    """一个正在跑的 `claude --print --input-format stream-json` 进程的输入端。

    stdout 解析循环把 command_lifecycle / result 事件喂进来（_on_lifecycle /
    _on_result），由它判断什么时候可以关 stdin 让进程退出：上一轮已结束、CLI 说
    没有排队的消息（queued_turn_count=0）、我们写进去的消息也都已处理完。
    注意 CLI 的 completed 生命周期事件在 result **之后**才到，所以 result 里的
    user_message_uuids 也要算作已处理。
    """

    def __init__(self, proc):
        self._proc = proc
        self._closed = False
        self._first_uid = ""
        self._outstanding: dict[str, str] = {}  # 已写入、还没处理完的消息 uuid → 正文
        self._started: set[str] = set()
        self._idle = False  # 收到 result 之后、下一轮 started 之前
        self._queued = 0  # 最近一个 result 报的排队数
        # 我们发过 now / interrupt：随后那个 aborted_* 的 result 是自己打断的，不算错误
        self.preempting = False
        # /stop 走的软停：进程会以退出码 1 退出，runner 不能把它当「resume 失败」再拉新进程
        self.stopped = False
        self._turn_ended = asyncio.Event()  # 每收到一个 result 置位
        # 发出去、还没收到 control_response 的控制请求（side_question / cancel_async_message）。
        # 有在等的就不关 stdin：关了 CLI 会按「正在退出」回绝，/btw 的回答就丢了。
        self._ctrl_waiters: dict[str, asyncio.Future] = {}
        # dispatcher 挂的回调：某条插话开始被处理 / 每轮结束（参数是这一轮的最终文本）
        self.on_started: Callable[[str], Any] | None = None
        self.on_turn_result: Callable[[str], Any] | None = None

    # ── 热重启交接（见 hot_restart.py）：旧进程打包，新进程原样恢复 ──
    def to_state(self) -> dict:
        return {
            "closed": self._closed,
            "first_uid": self._first_uid,
            "outstanding": dict(self._outstanding),
            "started": sorted(self._started),
            "idle": self._idle,
            "queued": self._queued,
            "preempting": self.preempting,
            "stopped": self.stopped,
        }

    @classmethod
    def from_state(cls, proc, state: dict | None) -> "RunInput":
        ri = cls(proc)
        st = state or {}
        ri._closed = bool(st.get("closed"))
        ri._first_uid = str(st.get("first_uid") or "")
        ri._outstanding = {str(k): str(v) for k, v in (st.get("outstanding") or {}).items()}
        ri._started = {str(x) for x in (st.get("started") or [])}
        ri._idle = bool(st.get("idle"))
        try:
            ri._queued = int(st.get("queued") or 0)
        except (TypeError, ValueError):
            ri._queued = 0
        ri.preempting = bool(st.get("preempting"))
        ri.stopped = bool(st.get("stopped"))
        if ri._closed:
            mark = getattr(getattr(proc, "stdin", None), "mark_closed", None)
            if callable(mark):
                mark()
        return ri

    @property
    def open(self) -> bool:
        if self._closed or getattr(self._proc, "returncode", None) is not None:
            return False
        is_closing = getattr(self._proc.stdin, "is_closing", None)
        return not (callable(is_closing) and is_closing())

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._proc.stdin.close()
        except Exception:
            pass
        for fut in self._ctrl_waiters.values():
            if not fut.done():
                fut.set_exception(RuntimeError("进程已收尾，控制请求没有拿到回应"))
        self._ctrl_waiters.clear()

    def _write(self, obj: dict) -> bool:
        if not self.open:
            return False
        try:
            self._proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode())
            return True
        except Exception:
            self._closed = True
            return False

    async def _drain(self) -> None:
        try:
            await asyncio.wait_for(self._proc.stdin.drain(), timeout=10)
        except Exception:
            pass

    @staticmethod
    def _user_msg(text: str, priority: str, uid: str) -> dict:
        msg = {
            "type": "user",
            "message": {"role": "user", "content": text},
            "parent_tool_use_id": None,
            "session_id": "",
            "uuid": uid,
        }
        if priority:
            # 不传时的默认值由服务端开关决定（实测像 next，没开时是 later），一律显式写
            msg["priority"] = priority
        return msg

    def _register(self, text: str, priority: str) -> str | None:
        uid = str(uuid.uuid4())
        if not self._write(self._user_msg(text, priority, uid)):
            return None
        self._outstanding[uid] = text
        if priority == "now":
            self.preempting = True
        return uid

    async def send_first(self, text: str) -> str | None:
        uid = self._register(text, "next")
        self._first_uid = uid or ""
        await self._drain()
        return uid

    async def send(self, text: str, priority: str = "next") -> str | None:
        """补一条用户消息。进程已收尾（stdin 关了）返回 None。"""
        uid = self._register(text, priority)
        if uid:
            await self._drain()
        return uid

    async def steer(self, text: str) -> str | None:
        """打断当前这一轮，立刻按新指令接着跑：软中断后紧跟一条 now。

        两行必须在同一个同步段里写完再 drain——中间一让出事件循环，解析循环可能
        先收到被打断那一轮的 result、看到没有待处理消息就把 stdin 关了，新指令就丢了。
        """
        if not self._write(
            {
                "type": "control_request",
                "request_id": f"cc-lark-{uuid.uuid4().hex[:12]}",
                "request": {"subtype": "interrupt"},
            }
        ):
            return None
        self.preempting = True
        uid = self._register(text, "now")
        await self._drain()
        return uid

    async def interrupt(self) -> bool:
        """软中断：结束正在跑的这一轮（含正在跑的工具），进程不退出。"""
        ok = self._write(
            {
                "type": "control_request",
                "request_id": f"cc-lark-{uuid.uuid4().hex[:12]}",
                "request": {"subtype": "interrupt"},
            }
        )
        if ok:
            self.preempting = True
            await self._drain()
        return ok

    async def stop(self, settle: float = 2.0) -> None:
        """/stop：软中断，等被打断那一轮的 result 回来再关 stdin，让进程自己干净退出。

        中断后立刻关 stdin 的话，CLI 偶尔会在杀掉正在跑的工具命令之前就退出，
        命令成了孤儿（实测 4 次里 1 次）。等到这一轮的 result（CLI 已处理完中断）
        再关；result 一直不来就最多等 settle 秒。
        """
        self.stopped = True
        self._turn_ended.clear()
        if await self.interrupt():
            try:
                await asyncio.wait_for(self._turn_ended.wait(), timeout=settle)
            except TimeoutError:
                pass
        self.close()

    async def control(self, request: dict, timeout: float = 60.0) -> dict:
        """发一个 control_request，等同 request_id 的 control_response。

        成功返回 response 里的 response 字段（dict）；CLI 回 error、超时、进程收尾都抛
        RuntimeError。CLI 支持的 subtype 见二进制里的 `request.subtype===`（2.1.327）。
        """
        rid = f"cc-lark-{uuid.uuid4().hex[:12]}"
        fut = asyncio.get_running_loop().create_future()
        self._ctrl_waiters[rid] = fut
        if not self._write({"type": "control_request", "request_id": rid, "request": request}):
            self._ctrl_waiters.pop(rid, None)
            raise RuntimeError("进程已收尾，写不进控制请求")
        await self._drain()
        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        except TimeoutError:
            raise RuntimeError(f"{timeout:.0f} 秒内没等到回应") from None
        finally:
            self._ctrl_waiters.pop(rid, None)
            self._maybe_close()

    async def side_question(self, question: str, timeout: float = 180.0) -> str:
        """/btw：基于当前对话旁路回答一个问题，不打断正在跑的这一轮，也不写进主对话。

        实测（2.1.327）主轮在跑前台长命令时问，约 1.5s 回答，主轮照常跑完。
        """
        resp = await self.control({"subtype": "side_question", "question": question}, timeout)
        answer = str((resp or {}).get("response") or "").strip()
        if (resp or {}).get("synthetic"):
            # synthetic = CLI 自己拼的错误文本（如鉴权失败），不是模型的回答
            raise RuntimeError(answer or "旁路提问失败")
        return answer

    def is_pending(self, uid: str) -> bool:
        """这条插话写进去了、模型还没开始处理。"""
        return uid in self._outstanding and uid not in self._started and uid != self._first_uid

    async def cancel_queued(self, uid: str) -> bool:
        """撤回一条还在排队的插话（cancel_async_message）。已开始处理的撤不回，返回 False。"""
        if not self.is_pending(uid):
            return False
        resp = await self.control({"subtype": "cancel_async_message", "message_uuid": uid}, 15.0)
        if (resp or {}).get("cancelled"):
            self._outstanding.pop(uid, None)
            self._maybe_close()
            return True
        return False

    def _on_control_response(self, data: dict) -> None:
        resp = data.get("response") or {}
        rid = str(resp.get("request_id") or "")
        fut = self._ctrl_waiters.get(rid)
        if fut is None or fut.done():
            return
        if resp.get("subtype") == "success":
            fut.set_result(resp.get("response") or {})
        else:
            fut.set_exception(RuntimeError(str(resp.get("error") or "控制请求失败")))

    def undelivered(self) -> list[str]:
        """写进去了但模型还没开始处理的插话（进程意外退出时由调用方补发）。"""
        return [t for u, t in self._outstanding.items() if u not in self._started and u != self._first_uid]

    def _maybe_close(self) -> None:
        if self._idle and self._queued <= 0 and not self._outstanding and not self._ctrl_waiters:
            self.close()

    async def _on_lifecycle(self, data: dict) -> None:
        uid = str(data.get("command_uuid") or "")
        state = data.get("state")
        if state == "started":
            self._idle = False
            if uid in self._outstanding and uid not in self._started:
                self._started.add(uid)
                if uid != self._first_uid:
                    await _fire_callback(self.on_started, uid)
        elif state in ("completed", "cancelled"):
            self._outstanding.pop(uid, None)
            self._maybe_close()

    async def _on_result(self, data: dict, final_text: str) -> None:
        for uid in data.get("user_message_uuids") or []:
            self._outstanding.pop(str(uid), None)
        try:
            self._queued = int(data.get("queued_turn_count") or 0)
        except (TypeError, ValueError):
            self._queued = 0
        self._idle = True
        self._turn_ended.set()
        await _fire_callback(self.on_turn_result, final_text)
        self._maybe_close()


async def _spawn_claude_proc(cmd: list, cwd: str | None, env: dict):
    """起 claude 子进程：默认经托管壳（热重启时不停，见 run_host.py），壳起不来就直接起。"""
    import run_host

    work_dir = cwd or os.path.expanduser("~")
    if run_host.enabled("claude"):
        try:
            return await run_host.spawn(cmd, cwd=work_dir, env=env, kind="claude")
        except Exception as e:
            print(f"[run_claude] 托管壳没起来，直接起进程: {type(e).__name__}: {e}", flush=True)
    return await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=work_dir,
        env=env,
        limit=10 * 1024 * 1024,
        # stop_run() 会按进程组终止 runner 及其 MCP/tool 子进程。
        # print 后端也必须像 PTY/Codex/OpenCode/MiMo 一样成为独立组长；
        # 否则 killpg 会把同组的 main.py / .app wrapper 一起杀掉。
        start_new_session=True,
    )


def _is_preempted_result(data: dict) -> bool:
    """被 now / interrupt 打断的那一轮：terminal_reason=aborted_streaming / aborted_tools。"""
    return str(data.get("terminal_reason") or "").startswith("aborted")


async def run_claude(
    message: str,
    session_id: str | None = None,
    model: str | None = None,
    cwd: str | None = None,
    permission_mode: str | None = None,
    on_text_chunk: Callable[[str], None] | None = None,
    on_tool_use: Callable[[str, dict], None] | None = None,
    on_process_start: Callable[[asyncio.subprocess.Process], None] | None = None,
    on_usage: Callable[[dict], None] | None = None,
    on_status: Callable[[str, str], None] | None = None,
    append_system_prompt: str | None = None,
    extra_env: dict | None = None,
    effort: str | None = None,
    on_input_ready: Callable[["RunInput"], None] | None = None,
    on_ask_user: Callable[[dict], Any] | None = None,
    adopt: dict | None = None,
) -> tuple[str, str | None, bool]:
    """
    调用 Claude Code CLI 并流式解析输出。

    adopt: 热重启后接管上一个进程留下的托管任务（hot_snapshot 打的包，见 hot_restart.py）。
    这时不切号、不 spawn，直接挂回原来那个 claude 进程接着读。

    extra_env: 注入 spawn 子进程的额外环境变量（覆盖 os.environ）。用于把某个
    profile/bot 路由到不同模型供应商（如 DeepSeek 的 Anthropic 兼容端点）。
    若其中含 ANTHROPIC_MODEL，会用它覆盖命令行 --model（否则把 deepseek bot
    用 claude-opus-4-x 这种 Anthropic 模型名发去 deepseek 会 404）。

    on_input_ready: print 后端开了 CLAUDE_PRINT_STREAM_INPUT 时，进程起来后回调一个
    RunInput（可往运行中的进程补消息 / 软中断）；PTY 后端和没开时不会回调。

    后端由 CLAUDE_RUNNER 环境变量决定：
        pty   (默认) → PTY + JSONL tail，保留交互式 Claude Code 完整体验
        print        → 经典 `claude --print` 子进程，按 token delta 解析

    Returns:
        (full_response_text, new_session_id, used_fresh_session_fallback)
    """
    if adopt:
        # 进程早就起好了（凭证也早选好了）：不切号、不挑 token，直接挂回去。
        return await _run_claude_print(
            message=message,
            session_id=session_id,
            model=model,
            effort=effort,
            cwd=cwd,
            permission_mode=permission_mode,
            on_text_chunk=on_text_chunk,
            on_tool_use=on_tool_use,
            on_process_start=on_process_start,
            on_usage=on_usage,
            on_status=on_status,
            append_system_prompt=append_system_prompt,
            extra_env=extra_env,
            on_input_ready=on_input_ready,
            on_ask_user=on_ask_user,
            adopt=adopt,
        )
    # 群的工作目录搬过家（CC_LARK_CWD_MOVES）：这条会话的记录可能还在旧项目目录里，
    # 在新目录下 --resume 会报「No conversation found」。开跑前同步过来；这一拍同一话题
    # 的上一轮一定已经跑完，拿到的是写完的记录。没登记搬家时只是读一次环境变量。
    if session_id and cwd:
        try:
            import cwd_moves

            if cwd_moves.old_cwds_for(cwd):
                claude_home = (extra_env or {}).get("CLAUDE_CONFIG_DIR") or os.getenv("CLAUDE_CONFIG_DIR")
                moved_from = await asyncio.get_event_loop().run_in_executor(
                    None, cwd_moves.sync_claude_session, session_id, cwd, claude_home
                )
                if moved_from:
                    print(
                        f"[run_claude] 会话记录随工作目录搬家 sid={session_id[:13]} {moved_from} -> {cwd}", flush=True
                    )
        except Exception as exc:
            print(f"[run_claude] 会话记录搬家失败 sid={session_id[:13]}: {type(exc).__name__}: {exc}", flush=True)
    # spawn 前按需切账户：当前账户烧穿时在这一拍就切到好账户，不必等 quota_watcher
    # 10min 轮询。内部带探测节流（默认 45s 一次）+ 冷却防抖，健康路径几乎零开销；
    # probe 走网络，丢到 executor 跑别堵事件循环。失败/未启用时静默 no-op。
    try:
        from account_switcher import maybe_switch_before_spawn

        await asyncio.get_event_loop().run_in_executor(None, maybe_switch_before_spawn)
    except Exception:
        pass
    # 记下这次 spawn 实际用的号，出错时挂在异常上（exc.cc_account）：撞用量墙时 dispatcher
    # 要知道撞墙的是哪个号，而不是撞墙那一刻池里选中的号（任务跑的这段时间里池子可能被
    # 别的任务 / 手动切过了，见 account_switcher.emergency_switch_on_limit）。
    # token 池分了档（Fable 一个号、Opus 等一个号）：按这一轮的模型挑 token，塞进子进程
    # env（route_spawn_credential）；档位也挂到异常上（exc.cc_tier），撞墙只切那一档。
    spawn_account = ""
    spawn_tier = ""
    try:
        from account_switcher import route_spawn_credential

        spawn_account, extra_env, spawn_tier = await asyncio.get_event_loop().run_in_executor(
            None, route_spawn_credential, model, extra_env
        )
    except Exception:
        pass

    try:
        runner_backend = _runner_backend_from_env(extra_env)
        if runner_backend == "print":
            return await _run_claude_print(
                message=message,
                session_id=session_id,
                model=model,
                effort=effort,
                cwd=cwd,
                permission_mode=permission_mode,
                on_text_chunk=on_text_chunk,
                on_tool_use=on_tool_use,
                on_process_start=on_process_start,
                on_usage=on_usage,
                on_status=on_status,
                append_system_prompt=append_system_prompt,
                extra_env=extra_env,
                on_input_ready=on_input_ready,
                on_ask_user=on_ask_user,
            )
        # 默认 PTY 后端：延迟 import 避免 print-only 部署没装 termios 的奇怪环境出错
        from claude_pty import run_claude as _run_claude_pty

        return await _run_claude_pty(
            message=message,
            session_id=session_id,
            model=model,
            effort=effort,
            cwd=cwd,
            permission_mode=permission_mode,
            on_text_chunk=on_text_chunk,
            on_tool_use=on_tool_use,
            on_process_start=on_process_start,
            on_usage=on_usage,
            on_status=on_status,
            append_system_prompt=append_system_prompt,
            extra_env=extra_env,
        )
    except BaseException as exc:
        if spawn_account and not getattr(exc, "cc_account", None):
            try:
                exc.cc_account = spawn_account
            except Exception:
                pass
        if spawn_tier and not getattr(exc, "cc_tier", None):
            try:
                exc.cc_tier = spawn_tier
            except Exception:
                pass
        raise
    finally:
        # spawn 结束后（含异常）：Claude CLI 这一轮可能自行轮换过 keychain token，
        # 把它回收进对应 saved 快照，否则快照与 keychain 脱节 →「未识别」+ 下次拿旧
        # refresh_token 刷新 invalid_grant 400。best-effort，丢 executor 别堵事件循环。
        try:
            from account_switcher import resync_current_from_keychain

            await asyncio.get_event_loop().run_in_executor(None, resync_current_from_keychain)
        except Exception:
            pass


async def _run_claude_print(  # noqa: C901
    message: str,
    session_id: str | None = None,
    model: str | None = None,
    cwd: str | None = None,
    permission_mode: str | None = None,
    on_text_chunk: Callable[[str], None] | None = None,
    on_tool_use: Callable[[str, dict], None] | None = None,
    on_process_start: Callable[[asyncio.subprocess.Process], None] | None = None,
    on_usage: Callable[[dict], None] | None = None,
    append_system_prompt: str | None = None,
    extra_env: dict | None = None,
    effort: str | None = None,
    on_input_ready: Callable[[RunInput], None] | None = None,
    on_ask_user: Callable[[dict], Any] | None = None,
    adopt: dict | None = None,
    on_status: Callable[[str, str], None] | None = None,
) -> tuple[str, str | None, bool]:
    """`claude --print --output-format stream-json` 模式（兼容/兜底后端）。"""

    stream_input = stream_input_enabled(extra_env)
    if adopt and "stream_input" in adopt:
        # 接管时按原进程实际的输入模式来（中途改了开关也别影响已经在跑的进程）
        stream_input = bool(adopt.get("stream_input"))
    # 模型调 AskUserQuestion 时不再干等：CLI 发 control_request 过来，bot 发提问卡收答案
    ask_enabled = on_ask_user is not None and ask_user_supported(permission_mode, extra_env)
    stopped_by_user = False  # 本次进程是被 RunInput.stop() 软停的

    # extra_env 里的 ANTHROPIC_MODEL 覆盖命令行 --model（供应商路由用）
    effective_model = (extra_env or {}).get("ANTHROPIC_MODEL") or model

    async def _run_once(  # noqa: C901
        active_session_id: str | None, adopt_st: dict | None = None
    ) -> tuple[str, str | None, int, str]:
        cmd = [
            CLAUDE_CLI,
            "--print",
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-partial-messages",
            "--permission-mode",
            permission_mode or PERMISSION_MODE,
        ]
        if stream_input:
            cmd += ["--input-format", "stream-json"]
        if ask_enabled:
            cmd += ["--permission-prompt-tool", "stdio"]
        # /rewind、/fork 记下的「下次启动要带的参数」（见 session_branch），等第一个 system
        # 事件证明 CLI 接受了才删
        branch_opt = session_branch.get_option(active_session_id) if active_session_id and not adopt_st else None
        cmd += session_branch.cli_args(active_session_id or "", branch_opt)
        if effective_model:
            cmd += ["--model", effective_model]
        _cc_effort = effort or (extra_env or {}).get("CLAUDE_EFFORT") or os.getenv("CLAUDE_EFFORT")
        _cc_effort = str(_cc_effort).strip().lower() if _cc_effort else ""
        if _cc_effort and _cc_effort not in CLAUDE_EFFORT_LEVELS:
            raise ValueError(f"invalid Claude effort {_cc_effort!r}; expected one of {list(CLAUDE_EFFORT_LEVELS)}")
        if _cc_effort:
            cmd += ["--effort", _cc_effort]
        if append_system_prompt:
            cmd += ["--append-system-prompt", append_system_prompt]
        cmd += _cc_lark_cli_args(extra_env)

        env = os.environ.copy()
        env.pop("CLAUDECODE", None)
        # 让 session-mirror 的 UserPromptSubmit hook 自我排除 bot spawn 的 claude，
        # 否则 bot 自己的会话也会被镜像进 Lark。见 claude_session_mirror.py。
        env["CC_LARK_MIRROR_OFF"] = "1"
        if extra_env:
            env.update(extra_env)
        if _cc_effort:
            # Claude Code 的官方环境变量优先级高于 CLI flag；同步设置 child env，
            # 确保话题级 /effort 不会被父进程已有配置反向覆盖。
            env["CLAUDE_EFFORT"] = _cc_effort
            env["CLAUDE_CODE_EFFORT_LEVEL"] = _cc_effort

        import run_host

        if adopt_st:
            # 热重启接管：挂回原来那个托管进程。输出从头读，旧进程已经处理过的那一段
            # （偏移 <= mute_until）只用来恢复本函数里的状态，不再回调上层——卡片内容
            # 由 dispatcher 按交接包原样恢复，这里再回调一遍就重复了。
            proc = await run_host.attach(adopt_st["host_dir"], "claude")
            mute_until = int(adopt_st.get("offset") or 0)
        else:
            proc = await _spawn_claude_proc(cmd, cwd, env)
            mute_until = 0
        hosted = isinstance(proc, run_host.HostedProcess)

        await _fire_callback(on_process_start, proc)

        run_input: RunInput | None = None
        if adopt_st:
            if stream_input:
                run_input = RunInput.from_state(proc, adopt_st.get("run_input"))
                await _fire_callback(on_input_ready, run_input)
        elif stream_input:
            run_input = RunInput(proc)
            await run_input.send_first(message)
            await _fire_callback(on_input_ready, run_input)
        else:
            proc.stdin.write((message + "\n").encode())
            await proc.stdin.drain()
            proc.stdin.close()

        full_text = ""
        new_session_id = None
        branch_started = False
        pending_tool_name = ""
        pending_tool_input_json = ""
        muted = False

        idle_seconds = 0
        loop = asyncio.get_event_loop()
        start_time = loop.time()
        wall_clock_limit = resolve_claude_wall_clock_limit(extra_env)
        # 插话会让一个进程跑好几轮：每条插话开跑时把上限顺延一个 limit，但整个进程
        # 最多 2 个 limit，防止一直插话让进程永远不结束。
        wall_deadline = start_time + wall_clock_limit
        if adopt_st:
            # 计时接着旧进程算，别因为热重启把 wall-clock 上限重置了
            start_time = loop.time() - float(adopt_st.get("elapsed") or 0)
            wall_deadline = loop.time() + float(adopt_st.get("deadline_in") or wall_clock_limit)
        # 在等用户回答提问卡的 control_request（AskUserQuestion）。等的时候 CLI 一声不吭，
        # 不能被空闲超时当成卡死杀掉，wall-clock 也顺延。
        ask_tasks: set[asyncio.Task] = set()
        # 还没回答的 control_request（request_id → 原事件）：热重启时交给新进程重新发提问卡
        pending_ctrl: dict[str, dict] = {}
        adopt_live_pending = bool(adopt_st)
        loop_done = False

        def _spawn_ask(data: dict) -> None:
            rid = str(data.get("request_id") or "")
            pending_ctrl[rid] = data
            t = asyncio.create_task(_answer_control_request(run_input, data, on_ask_user if ask_enabled else None))
            ask_tasks.add(t)

            def _done(task, rid=rid):
                ask_tasks.discard(task)
                if not task.cancelled():
                    pending_ctrl.pop(rid, None)

            t.add_done_callback(_done)

        async def _emit(cb, *args):
            if not muted:
                await _fire_callback(cb, *args)

        # CLI 正在压缩上下文。压一次 1~3 分钟（2026-12-20~22 共 88 次，中位 89s、最长 212s），
        # 期间流里一个字都不出，不报出去卡片上只有「⚠️ 无输出 2m」，看着像卡死。
        compacting = False

        async def _compact_end():
            nonlocal compacting
            if compacting:
                compacting = False
                await _emit(on_status, "clear", "")

        # 读流循环正停在 readline 上等下一行（上一行的回调都已经做完）。只有这时打交接包
        # 才不会丢东西：偏移已经越过某一行、它的回调却还卡在某个 await 里，接管时那一行
        # 会被当成「已处理」静音掉。
        at_rest = [False]

        def _hot_snapshot() -> dict | None:
            """热重启交接包：同步调用，不能 await（调完马上 execve）。不在安全点返回 None。"""
            if not at_rest[0] or adopt_live_pending:
                return None  # 接管后还在重放旧输出（几毫秒）也算不安全
            return {
                "kind": "claude",
                "host_dir": proc.dir,
                "offset": proc.stdout.offset,
                "session_id": new_session_id or active_session_id or "",
                "stream_input": bool(stream_input),
                "run_input": run_input.to_state() if run_input is not None else None,
                "pending_ctrl": list(pending_ctrl.values()),
                "elapsed": loop.time() - start_time,
                "deadline_in": wall_deadline - loop.time(),
            }

        if hosted:
            proc.hot_snapshot = _hot_snapshot

        try:
            while True:
                if adopt_live_pending and proc.stdout.offset >= mute_until:
                    # 旧进程处理过的输出已经重放完，从这里起是新输出：把旧进程没答完的
                    # 提问重新发卡；上一轮可能刚好在交接时收尾，补一次关 stdin 的判断。
                    adopt_live_pending = False
                    for data in (adopt_st or {}).get("pending_ctrl") or []:
                        if run_input is not None and isinstance(data, dict):
                            _spawn_ask(data)
                    if run_input is not None:
                        run_input._maybe_close()
                    if compacting:
                        # 热重启正好落在压缩中途：重放时只恢复了状态、没回调，这里补报一次，
                        # 不然剩下那一两分钟卡片又只有「⚠️ 无输出」（计时从接管这一刻算）。
                        await _fire_callback(on_status, "compact", COMPACTING_LABEL)
                # wall-clock 最终保险，防 runaway loop（默认 60 分钟；limit<=0 = 关掉）
                if wall_clock_limit > 0 and loop.time() >= wall_deadline:
                    proc.kill()
                    await proc.wait()
                    raise RuntimeError(
                        f"Claude 单轮执行超过 wall-clock 最终上限（{int(wall_clock_limit)}秒），已终止进程。"
                    )

                try:
                    at_rest[0] = True
                    try:
                        raw_line = await asyncio.wait_for(proc.stdout.readline(), timeout=_CHECK_INTERVAL)
                    finally:
                        at_rest[0] = False
                    idle_seconds = 0  # 收到输出，重置计时
                except TimeoutError:
                    if ask_tasks:
                        idle_seconds = 0
                        wall_deadline += _CHECK_INTERVAL
                        continue
                    idle_seconds += _CHECK_INTERVAL
                    if run_input is not None and run_input.open and run_input._idle and not run_input._ctrl_waiters:
                        # 上一轮已结束、却没等到「全部处理完」的信号（CLI 版本变了、事件
                        # 缺字段）：静默 30s 就关 stdin。关不会丢已写进去的消息。
                        run_input.close()
                        continue
                    has_kids = _has_children(proc.pid)
                    threshold = STUCK_CHILD_TIMEOUT if has_kids else IDLE_TIMEOUT
                    if idle_seconds >= threshold:
                        proc.kill()
                        await proc.wait()
                        if has_kids:
                            raise RuntimeError(
                                f"Claude 执行超时（{threshold}秒有子进程但 Claude 端无任何新输出），已终止进程。"
                                f"常见原因：tail -f / watch / npm run dev 等永不退出的阻塞命令。"
                            ) from None
                        raise RuntimeError(
                            f"Claude 执行超时（{threshold}秒无输出且无活跃子进程），已终止进程"
                        ) from None
                    continue

                if not raw_line:  # EOF
                    break

                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue

                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    continue

                event_type = data.get("type")
                # 热重启接管：旧进程已经处理过的输出只恢复状态，不回调、不碰 RunInput
                muted = bool(mute_until) and getattr(proc.stdout, "offset", 0) <= mute_until

                if muted and event_type in ("command_lifecycle", "control_response", "control_request"):
                    continue

                if event_type == "command_lifecycle":
                    if run_input is not None:
                        if (
                            data.get("state") == "started"
                            and wall_clock_limit > 0
                            and str(data.get("command_uuid") or "") != run_input._first_uid
                        ):
                            wall_deadline = min(
                                start_time + 2 * wall_clock_limit, max(wall_deadline, loop.time() + wall_clock_limit)
                            )
                        await run_input._on_lifecycle(data)

                elif event_type == "control_response":
                    if run_input is not None:
                        run_input._on_control_response(data)

                elif event_type == "control_request":
                    # CLI 反过来问我们（--permission-prompt-tool stdio）：AskUserQuestion 等
                    # 用户在卡片上回答。另起任务等，读流循环不能停（停了 CLI 的其它输出会堵）。
                    if run_input is not None:
                        _spawn_ask(data)

                elif event_type == "system":
                    sid = data.get("session_id")
                    if sid:
                        new_session_id = sid
                    if branch_opt is not None and not branch_started:
                        branch_started = True
                        session_branch.consume(active_session_id)
                    # 压缩开始：{"type":"system","subtype":"status","status":"compacting"}，
                    # 之后每 30 秒再来一条（带 compact_output_chars，已写出的摘要字数）；
                    # 压完：一条带 compact_result 的 status（status 为 null），紧跟一条
                    # compact_boundary。12-23 拿线上 88 次压缩对过会话记录，起止都对得上。
                    # status="requesting" 不算结束：压缩本身也要发请求，拿它当结束的话提示
                    # 可能刚亮就灭；真漏了结束事件，后面出字 / 调工具 / result 也会收掉。
                    sub = data.get("subtype")
                    if sub == "status" and data.get("status") == "compacting":
                        if not compacting:
                            compacting = True
                            await _emit(on_status, "compact", COMPACTING_LABEL)
                    elif sub == "compact_boundary" or (
                        sub == "status"
                        and (data.get("status") is None or "compact_result" in data or "compact_error" in data)
                    ):
                        await _compact_end()

                elif event_type == "stream_event":
                    evt = data.get("event", {})
                    evt_type = evt.get("type")

                    if evt_type == "content_block_delta":
                        delta = evt.get("delta", {})
                        delta_type = delta.get("type")

                        if delta_type == "text_delta":
                            chunk = delta.get("text", "")
                            if chunk:
                                full_text += chunk
                                await _compact_end()  # 已经在出字了，压缩肯定结束了
                                await _emit(on_text_chunk, chunk)

                        elif delta_type == "input_json_delta":
                            pending_tool_input_json += delta.get("partial_json", "")

                    elif evt_type == "content_block_start":
                        block = evt.get("content_block", {})
                        if block.get("type") == "tool_use":
                            pending_tool_name = block.get("name", "")
                            pending_tool_input_json = ""
                            await _compact_end()
                            await _emit(on_tool_use, pending_tool_name, {})

                    elif evt_type == "content_block_stop":
                        if pending_tool_name and pending_tool_input_json:
                            try:
                                inp = json.loads(pending_tool_input_json)
                            except json.JSONDecodeError:
                                inp = {}
                            await _emit(on_tool_use, pending_tool_name, inp)
                        pending_tool_name = ""
                        pending_tool_input_json = ""

                elif event_type == "result":
                    await _compact_end()
                    sid = data.get("session_id")
                    if sid:
                        new_session_id = sid
                    final_text = _extract_text_content(data.get("result", ""))
                    if muted:
                        # 旧进程处理过的一轮：只恢复正文，RunInput 状态已经按交接包恢复好了
                        if final_text and not data.get("is_error") and not _is_preempted_result(data):
                            full_text = final_text
                        continue
                    if run_input is not None and run_input.preempting and _is_preempted_result(data):
                        # 我们自己用 now / interrupt 打断的那一轮：不是错误，也不是最终
                        # 结果（interrupt 的 result 还是 error_during_execution）。
                        run_input.preempting = False
                        await run_input._on_result(data, "")
                        continue
                    # 上游流中断 / 服务端错误时，CLI 也走 result 事件，只是 is_error=true /
                    # subtype=error_*，result 里塞的是 "API Error: Response stalled mid-stream…"。
                    # 旧逻辑会把这段错误文本当正常回复原样发出（还覆盖掉已流式出来的真内容）。
                    # 与 PTY 后端对齐：识别为错误就 raise，把可 resume 的 session id 带出去，
                    # 让 dispatcher 显示错误卡 + 自动续跑（瞬时错误）而不是伪装成回答。
                    err = _classify_result_error(data, final_text or full_text)
                    if err is not None:
                        # 只查 CLI 的报错字段，避免把模型讨论过的报错当成启动失败。
                        errors_text = _extract_errors_text(data)
                        if _is_config_json_error(f"{final_text}\n{errors_text}"):
                            raise ClaudeConfigError()
                        msg, transient = err
                        exc = RuntimeError(msg)
                        exc.cc_session_id = new_session_id
                        exc.cc_retryable_resume = transient
                        # resume 的 session 已被清理：外层据此换新 session 重跑一次，
                        # 别把这个 sid 当"崩溃前可 resume 的会话"再传下去。
                        if is_session_missing_error_text(f"{final_text or full_text}\n{errors_text}"):
                            exc.cc_session_missing = True
                            exc.cc_session_id = None
                        raise exc
                    if final_text:
                        full_text = final_text
                    # usage 顶层是跨内部迭代的累加值，不反映上下文实际占用。
                    # iterations[-1] 才是最后一次内部调用的真实 prompt 大小，≈ 当前 context fill。
                    raw_usage = dict(data.get("usage") or {})
                    iterations = raw_usage.get("iterations") or []
                    if isinstance(iterations, list) and iterations:
                        last = iterations[-1]
                        if isinstance(last, dict):
                            usage = dict(last)
                        else:
                            usage = raw_usage
                    else:
                        usage = raw_usage
                    usage.pop("iterations", None)
                    # modelUsage 里带 contextWindow，优先用准确值；设了自动压缩窗口的，
                    # 分母用压缩线（到那儿就会被总结掉，显示 / 1M 会以为还早）
                    model_usage = data.get("modelUsage") or {}
                    if isinstance(model_usage, dict) and model_usage:
                        first_model, first = next(iter(model_usage.items()))
                        if isinstance(first, dict) and first.get("contextWindow"):
                            usage["_context_window"] = compact_window.effective_window(
                                first["contextWindow"], first_model, extra_env
                            )
                    if usage:
                        await _fire_callback(on_usage, usage)
                    if run_input is not None:
                        # 正常结束的一轮：之前发的打断没赶上（这一轮自己先完了），标记作废，
                        # 免得后面真出错的 aborted 轮被当成自己打断的吞掉
                        run_input.preempting = False
                        # 这一轮结束：没有排队 / 待处理的插话就关 stdin，进程随后退出（EOF）
                        await run_input._on_result(data, final_text)
            loop_done = True

        finally:
            # 进程收尾了还没答上的提问：取消掉，提问卡标成失效（on_ask_user 里处理）
            for t in list(ask_tasks):
                t.cancel()
            # 任何退出路径（含上面 raise 错误）都要关 stdin：stream-json 输入下进程
            # 会一直等下一条消息，不关就成了孤儿进程。
            if run_input is not None:
                run_input.close()
            if branch_opt is not None and not branch_started:
                session_branch.note_failed_start(active_session_id)
            if hosted:
                # 离开读流循环就不能再被热重启接管了（收尾 / 报错由本进程处理完）
                proc.hot_snapshot = None
                if not loop_done:
                    run_host.cleanup_later(proc)

        stderr_output = await proc.stderr.read()
        await proc.wait()
        stderr_text = stderr_output.decode("utf-8", errors="replace").strip()
        if hosted:
            proc.cleanup()
        if run_input is not None and run_input.stopped:
            nonlocal stopped_by_user
            stopped_by_user = True
        elif proc.returncode and _is_config_json_error(stderr_text):
            raise ClaudeConfigError()
        return full_text.strip(), new_session_id, proc.returncode, stderr_text

    used_fresh_session_fallback = False

    try:
        final_text, new_session_id, returncode, stderr_text = await _run_once(
            (adopt or {}).get("session_id") or session_id if adopt else session_id, adopt_st=adopt
        )
        if stopped_by_user:
            # 软停后 CLI 以退出码 1 退出、可能没有输出——正好撞上下面「resume 哑失败
            # 换新 session 重跑」的签名。用户要的是停，绝不能再拉一个新进程。
            return final_text, new_session_id, False
    except RuntimeError as exc:
        # resume 的 session 已被 CLI 的 30 天清理删掉（errors[] 里 "No conversation
        # found with session ID"）。这条路径在 result 事件里就 raise 了，走不到下面
        # 那段 rc>0 的兜底 —— 不在这里接住的话，dispatcher 会拿同一个死 sid 重试到
        # 放弃，该话题从此每条消息都必挂。永久错误，只能换新 session 重跑一次。
        if not (session_id and getattr(exc, "cc_session_missing", False)):
            raise
        print(
            f"[run_claude] resume target gone ({exc}); retrying with fresh session; sid={session_id} cwd={cwd}",
            flush=True,
        )
        final_text, new_session_id, returncode, stderr_text = await _run_once(None)
        used_fresh_session_fallback = True

    # 同一个"session 已被清理"，老 CLI 可能只落 stderr + 非零退出码、不吐 result
    # 事件（那样上面的 except 接不到）。这里按 stderr 再兜一次，两种表现都能自愈。
    if stopped_by_user:
        return final_text, new_session_id, used_fresh_session_fallback

    if (
        session_id
        and not used_fresh_session_fallback
        and returncode not in (0, None)
        and is_session_missing_error_text(stderr_text)
    ):
        print(
            f"[run_claude] resume target gone (stderr); retrying with fresh session; sid={session_id} cwd={cwd}",
            flush=True,
        )
        final_text, new_session_id, returncode, stderr_text = await _run_once(None)
        used_fresh_session_fallback = True

    # resume 旧 session "哑失败"的兜底：code>0 + stderr 空 + 无输出。
    # 成因不止 cwd 变（那只是其一）：上一轮被杀致 JSONL 写一半、session 被 CLI 清掉、
    # resume 瞬时报错等都会撞这个签名。统一退回新 session，避免用户必须手动 /new。
    # 注意：用户文案别再写死"工作目录已变化"，那是误判（见 dispatcher fallback 提示）。
    # returncode 为负数 = 被信号杀（如 /stop 的 SIGTERM/SIGKILL），不能 fallback——
    # 否则用户 /stop 后会立刻在 lock 内拉起新进程，造成"队列说在跑、/stop 杀不死"的死循环。
    if (
        session_id
        and not used_fresh_session_fallback  # 上面已经换过新 session，别再换一次
        and returncode is not None
        and returncode > 0
        and not stderr_text
        and not final_text
    ):
        print(
            f"[run_claude] resume failed (code={returncode}, empty stderr/output), "
            f"retrying with fresh session; sid={session_id} cwd={cwd}",
            flush=True,
        )
        final_text, new_session_id, returncode, stderr_text = await _run_once(None)
        used_fresh_session_fallback = True

    if returncode != 0:
        detail = stderr_text or "no stderr"
        if final_text:
            detail += f" (partial output length={len(final_text)})"
        # 如果有部分输出，返回给用户看而不是抛异常
        if final_text:
            return final_text, new_session_id, used_fresh_session_fallback
        exc = RuntimeError(f"claude exited with code {returncode}: {detail}")
        # 进程级崩溃（网络抖断、CLI 自己炸）同样让 dispatcher 能 resume 续跑：
        # returncode < 0 = 被信号杀（/stop、restart），那是人为中断，不标可续跑；
        # stderr 命中 fatal 模式（用量墙 / 认证 / 参数错）也不续跑。
        if returncode > 0 and new_session_id and not is_fatal_error_text(stderr_text):
            exc.cc_session_id = new_session_id
            exc.cc_retryable_resume = True
        raise exc

    return final_text, new_session_id, used_fresh_session_fallback
