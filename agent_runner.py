"""Claude / Codex / OpenCode / MiMo / Grok / Maka / agy / Qoder / Kiro / pi / Dots 后端分发入口。"""

from __future__ import annotations

import os
from typing import Awaitable, Callable, Optional

import compact_window
from bot_config import Profile, _profile_env_prefix, load_claude_extra_env, resolve_cc_lark_gates
from claude_context import build_claude_context_brief
from claude_runner import run_claude
from codex_runner import codex_loaded_claude_mds, codex_transport, run_codex
from opencode_runner import run_opencode
from mimo_runner import run_mimo
from grok_runner import run_grok
from maka_runner import run_maka
from agy_runner import run_agy
from qoder_runner import run_qoder
from kiro_runner import run_kiro
from pi_runner import run_pi
from dots_runner import run_dots
from workspace_isolation import (
    ensure_agy_hooks,
    ensure_claude_home,
    isolated_root,
    isolation_brief,
    isolation_env,
)


# ── 把 Claude Code 的规则 / 记忆接给 codex、agy ─────────────────────────
# 用户最早一直用 Claude Code，记忆攒在它那边最全；换成 codex / agy 的 bot 默认看不到。
#   <PREFIX>_CLAUDE_CONTEXT       full（默认）= 全局规则 + 项目规则 + 记忆索引；
#                                 memory = 不贴全局规则正文（后端自己的全局规则文件已经是
#                                 改写过的同一套规矩，比如飞书 gemini / codex 那份），只贴
#                                 它导入的全局记忆 + 项目规则 + 记忆索引；off = 不接。
#                                 没设看全局 CC_LARK_CLAUDE_CONTEXT。
#   <PREFIX>_CLAUDE_CONTEXT_DIR   读哪套 Claude 配置。没设就看这个 profile 的 claude env
#                                 文件里的 CLAUDE_CONFIG_DIR，再没有就是 ~/.claude。
# 改 .env 要 /restart；记忆文件本身每轮现读，Claude 新记的下一轮就带上。
_CLAUDE_CONTEXT_OFF = {"0", "off", "false", "no", "none"}


def claude_context_dir(profile: Profile) -> str:
    """这个 profile 该读的 Claude 配置目录；空串 = 默认 ~/.claude。"""
    home = (os.getenv(_profile_env_prefix(profile.name) + "CLAUDE_CONTEXT_DIR") or "").strip()
    if not home:
        try:
            home = (load_claude_extra_env(profile).get("CLAUDE_CONFIG_DIR") or "").strip()
        except Exception:  # noqa: BLE001
            home = ""
    return os.path.expanduser(home) if home else ""


def _claude_context_rules(profile: Profile) -> str:
    """build_claude_context_brief 的 global_rules 模式；空串 = 不接。"""
    mode = (
        os.getenv(_profile_env_prefix(profile.name) + "CLAUDE_CONTEXT")
        or os.getenv("CC_LARK_CLAUDE_CONTEXT")
        or "full"
    ).strip().lower()
    if mode in _CLAUDE_CONTEXT_OFF:
        return ""
    return "imports" if mode == "memory" else "paste"


def _with_claude_context(
    profile: Profile,
    backend: str,
    append_system_prompt: Optional[str],
    cwd: Optional[str],
    *,
    full: bool,
) -> Optional[str]:
    """把 Claude Code 的规则 / 记忆简报拼到系统提示后面。出错只记日志，不拖垮这一轮。

    独立空间（隔离工作区，见 workspace_isolation.py）不接：那些规则 / 记忆属于别的工作区。"""
    if isolated_root(cwd):
        return append_system_prompt
    rules = _claude_context_rules(profile)
    if not rules:
        return append_system_prompt
    home = claude_context_dir(profile)
    skills_dir = os.path.join(home or os.path.expanduser("~/.claude"), "skills")
    try:
        brief = build_claude_context_brief(
            cwd,
            skills_note=(
                f"Claude Code 的 skill 在 {skills_dir}（每个子目录一个 SKILL.md）。你的 skill 列表里"
                "没有、但任务对得上的，直接读对应的 SKILL.md 照着做。"
            ),
            claude_home=home or None,
            global_rules=rules,
            skip_rule_files=codex_loaded_claude_mds(cwd) if backend == "codex" else (),
            full=full,
        )
    except Exception as exc:  # noqa: BLE001 — 接不上 Claude 的上下文不该拖垮这一轮
        print(f"[run_agent] {backend} 的 Claude 上下文跳过: {type(exc).__name__}: {exc}", flush=True)
        return append_system_prompt
    if not brief:
        return append_system_prompt
    return f"{append_system_prompt}\n\n{brief}" if append_system_prompt else brief


_AGY_EFFORT_VALUES = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


def _profile_agy_effort(profile_name: str) -> Optional[str]:
    """`<PROFILE>_AGY_EFFORT`（每次现读，.env 热重读会同步进 os.environ）；没配或不认识返回 None。"""
    raw = (os.getenv(f"{(profile_name or '').upper()}_AGY_EFFORT") or "").strip().lower()
    return raw if raw in _AGY_EFFORT_VALUES else None


async def run_agent(
    *,
    profile: Profile,
    runner: str,
    message: str,
    session_id: Optional[str] = None,
    model: Optional[str] = None,
    effort: Optional[str] = None,
    cwd: Optional[str] = None,
    permission_mode: Optional[str] = None,
    on_text_chunk: Optional[Callable[[str], None]] = None,
    on_tool_use: Optional[Callable[[str, dict], None]] = None,
    on_process_start: Optional[Callable[[object], None]] = None,
    on_usage: Optional[Callable[[dict], None]] = None,
    on_status: Optional[Callable[[str, str], None]] = None,
    should_stop: Optional[Callable[[], bool]] = None,
    append_system_prompt: Optional[str] = None,
    wake_context: Optional[dict] = None,
    on_input_ready: Optional[Callable[[object], None]] = None,
    on_ask_user: Optional[Callable[[dict], Awaitable[Optional[dict]]]] = None,
    adopt: Optional[dict] = None,
) -> tuple[str, Optional[str], bool]:
    """wake_context: 本轮 Lark 会话上下文（CC_LARK_* 形态）。

    adopt: 热重启接管（hot_restart.py）：claude / codex / agy / pi 四家各自的交接包，
    runner 不再起新进程，挂回原来那个托管进程接着跑。其他后端不会收到它。

    on_ask_user: claude print 后端里模型调 AskUserQuestion 时回调（见 ask_user.py），
    拿 AskUserQuestion 的 input、返回 {问题: 答案}，返回 None = 没答上来。其他后端忽略。

    Claude/Codex 后端会把它透传给 cc_mcp_server，让 wake/dispatch/cron 能定向到本话题。
    on_input_ready: claude print 后端（开了 CLAUDE_PRINT_STREAM_INPUT）、codex app-server
    传输和 pi 的 rpc 传输会回调，拿到的 RunInput 可往运行中的进程补消息 / 打断；其他后端忽略。
    """
    backend = (runner or profile.runner or "claude").strip().lower()
    # 独立空间（工作目录根下有 .cc-lark-isolated）：只许在本目录里干活，见 workspace_isolation.py。
    # 规范全文贴进系统提示，CC_LARK_ISOLATED_ROOT 进子进程 env（拦截钩子 / pi 扩展靠它认工作区根）。
    iso_root = isolated_root(cwd)
    if iso_root:
        wake_context = {**(wake_context or {}), **isolation_env(iso_root)}
        brief = isolation_brief(iso_root, backend)
        append_system_prompt = f"{append_system_prompt}\n\n{brief}" if append_system_prompt else brief
    if backend == "dots":
        # Dots 是网页里的 OpenAI Dot，不是本地 CLI：模型/工具/系统提示词都是它自己的，
        # 只递用户说的话；wake_context 用来把晚到的回复绑回本话题（见 dots_runner 跟随器）。
        return await run_dots(
            message=message,
            session_id=session_id,
            on_text_chunk=on_text_chunk,
            on_tool_use=on_tool_use,
            on_process_start=on_process_start,
            should_stop=should_stop,
            profile_name=profile.name,
            wake_context=wake_context,
        )

    if backend == "opencode":
        return await run_opencode(
            message=message,
            session_id=session_id,
            model=model,
            cwd=cwd,
            permission_mode=permission_mode,
            on_text_chunk=on_text_chunk,
            on_tool_use=on_tool_use,
            on_process_start=on_process_start,
            on_usage=on_usage,
            on_status=on_status,
            append_system_prompt=append_system_prompt,
            opencode_bin=profile.opencode_bin,
            provider=profile.opencode_provider,
            api_key=profile.opencode_api_key,
            api_key_env=profile.opencode_api_key_env,
            dangerously_skip_permissions=bool(profile.opencode_dangerous_skip),
            idle_timeout_sec=profile.opencode_idle_timeout_sec,
        )

    if backend == "mimo":
        return await run_mimo(
            message=message,
            session_id=session_id,
            model=model,
            cwd=cwd,
            permission_mode=permission_mode,
            on_text_chunk=on_text_chunk,
            on_tool_use=on_tool_use,
            on_process_start=on_process_start,
            on_usage=on_usage,
            on_status=on_status,
            append_system_prompt=append_system_prompt,
            mimo_bin=profile.mimo_bin,
            provider=profile.mimo_provider,
            base_url=profile.mimo_base_url,
            api_key=profile.mimo_api_key,
            variant=profile.mimo_variant,
            dangerously_skip_permissions=bool(profile.mimo_dangerous_skip),
            idle_timeout_sec=profile.mimo_idle_timeout_sec,
        )

    if backend == "grok":
        # grok 的 MCP 子进程继承父进程 env，所以 wake_context（CC_LARK_*）直接
        # 塞进 extra_env 即可让 cc_mcp_server 定向到本话题，不用改写配置文件。
        grok_env = dict(wake_context or {})
        grok_env["CC_LARK_PROFILE"] = profile.name
        # 能力闸门（per-profile 覆盖优先）也得进 env——grok 没有 --mcp-config，
        # cc_mcp_server 全靠继承本进程环境拿到它们。
        grok_env.update(resolve_cc_lark_gates(profile.name))
        return await run_grok(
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
            grok_bin=profile.grok_bin,
            grok_home=profile.grok_home,
            api_key=profile.grok_api_key,
            api_key_env=profile.grok_api_key_env,
            max_turns=profile.grok_max_turns,
            dangerously_skip_permissions=bool(profile.grok_dangerous_skip),
            idle_timeout_sec=profile.grok_idle_timeout_sec,
            extra_env=grok_env,
        )

    if backend == "maka":
        # maka 给 MCP 子进程的环境是白名单（PATH/HOME/LC_*/XDG_* + mcp.json 里显式
        # 写的 env），CC_LARK_* 传不进去，所以 cc-lark 运行时 MCP 还没接到这个后端上。
        # extra_env 这里只用于 wall-clock 上限解析（resolve_claude_wall_clock_limit）。
        maka_env = dict(wake_context or {})
        maka_env["CC_LARK_PROFILE"] = profile.name
        return await run_maka(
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
            maka_bin=profile.maka_bin,
            workspace_root=profile.maka_workspace_root,
            connection=profile.maka_connection,
            api_key=profile.maka_api_key,
            api_key_env=profile.maka_api_key_env,
            base_url=profile.maka_base_url,
            base_url_env=profile.maka_base_url_env,
            max_steps=profile.maka_max_steps,
            dangerously_skip_permissions=bool(profile.maka_dangerous_skip),
            idle_timeout_sec=profile.maka_idle_timeout_sec,
            extra_env=maka_env,
        )

    if backend == "agy":
        # agy 的 MCP 子进程继承父进程 env（已实测），所以 wake_context（CC_LARK_*）
        # 直接塞进 extra_env 就能让 cc_mcp_server 定向到本话题，不用改写配置文件。
        agy_env = dict(wake_context or {})
        agy_env["CC_LARK_PROFILE"] = profile.name
        agy_env.update(resolve_cc_lark_gates(profile.name))
        if iso_root:
            try:
                from agy_runner import AGY_BOT_HOME
                ensure_agy_hooks(getattr(profile, "agy_home", "") or AGY_BOT_HOME or os.path.expanduser("~"))
            except Exception as exc:  # noqa: BLE001 — 钩子没装上也要让规范生效，记日志
                print(f"[run_agent] agy 隔离钩子没装上: {type(exc).__name__}: {exc}", flush=True)
        # agy 每轮把系统提示拼进用户消息：记忆索引只在新会话第一轮贴全文，后面只给路径。
        append_system_prompt = _with_claude_context(
            profile, "agy", append_system_prompt, cwd, full=not session_id,
        )
        if not effort:
            # 会话没 /effort 时先用这个 bot 自己的 <PROFILE>_AGY_EFFORT，没配再由 runner
            # 落到全局 AGY_EFFORT。同一台机器上几个 agy bot 默认档位可以不一样。
            effort = _profile_agy_effort(profile.name)
        return await run_agy(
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
            # 自动续跑循环要在两个 pass 之间读 /stop，不然叫停后还会再 spawn 一轮
            should_stop=should_stop,
            append_system_prompt=append_system_prompt,
            agy_bin=profile.agy_bin,
            model_provider=profile.agy_model_provider,
            api_key=profile.agy_api_key,
            api_key_env=profile.agy_api_key_env,
            proxy=profile.agy_proxy,
            print_timeout=profile.agy_print_timeout,
            dangerously_skip_permissions=bool(profile.agy_dangerous_skip),
            idle_timeout_sec=profile.agy_idle_timeout_sec,
            home=getattr(profile, "agy_home", "") or None,
            extra_env=agy_env,
            **({"adopt": adopt} if adopt else {}),
        )

    if backend == "qoder":
        # qoder 的 --mcp-config 吃 Claude 同款 JSON，CC_LARK_* 由 qoder_runner 显式写进
        # cc-lark server 的 env（不靠继承），wake/dispatch/cron 就能定向到本话题。
        qoder_env = dict(wake_context or {})
        qoder_env["CC_LARK_PROFILE"] = profile.name
        return await run_qoder(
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
            qoder_bin=profile.qoder_bin,
            config_dir=profile.qoder_config_dir,
            api_key=profile.qoder_api_key,
            dangerously_skip_permissions=bool(profile.qoder_dangerous_skip),
            idle_timeout_sec=profile.qoder_idle_timeout_sec,
            extra_env=qoder_env,
        )

    if backend == "kiro":
        # kiro 没有 --mcp-config：kiro_runner 把 cc-lark MCP（CC_LARK_* 显式写进 env）和
        # 系统提示一起写进本轮的临时 agent 配置。
        kiro_env = dict(wake_context or {})
        kiro_env["CC_LARK_PROFILE"] = profile.name
        return await run_kiro(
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
            kiro_bin=profile.kiro_bin,
            dangerously_skip_permissions=bool(profile.kiro_dangerous_skip),
            idle_timeout_sec=profile.kiro_idle_timeout_sec,
            extra_env=kiro_env,
        )

    if backend == "pi":
        # pi 没有 --mcp-config：pi_runner 把 cc-lark MCP 配置（CC_LARK_* 显式写进 server env）
        # 塞进环境变量，由 pi_extensions/cc_lark.ts 在会话里注册。
        pi_env = dict(wake_context or {})
        pi_env["CC_LARK_PROFILE"] = profile.name
        return await run_pi(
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
            pi_bin=getattr(profile, "pi_bin", "") or None,
            agent_dir=getattr(profile, "pi_agent_dir", "") or None,
            claude_home=claude_context_dir(profile) or None,
            dangerously_skip_permissions=bool(getattr(profile, "pi_dangerous_skip", 1)),
            idle_timeout_sec=int(getattr(profile, "pi_idle_timeout_sec", 600) or 600),
            extra_env=pi_env,
            on_input_ready=on_input_ready,
            adopt=adopt,
        )

    if backend == "codex":
        # 私聊没有 dispatcher 的 thread wake_context，也必须带 profile，才能解析
        # <PROFILE>_CODEX_REASONING_EFFORT / AUTO_CONTINUE 等 profile 级配置。
        codex_env = dict(wake_context or {})
        codex_env["CC_LARK_PROFILE"] = profile.name
        # app-server 把系统提示放 developerInstructions，会话里只记一份，每轮都给全文；
        # exec 传输是拼进用户消息，同 agy，续聊只给路径。
        append_system_prompt = _with_claude_context(
            profile, "codex", append_system_prompt, cwd,
            full=not session_id or codex_transport(codex_env) == "app-server",
        )
        # 记下这轮开跑时 ~/.codex/auth.json 是哪个已存号：撞额度墙时挂在 exc.cc_account 上，
        # dispatcher 据此知道撞墙的是谁（中途可能已被别的任务 / 手动切走）。
        try:
            from codex_account_switcher import current_account_name as _codex_acct
            spawn_account = _codex_acct() or ""
        except Exception:  # noqa: BLE001
            spawn_account = ""
        try:
            return await run_codex(
                message=message,
                session_id=session_id,
                model=model,
                reasoning_effort=effort,
                cwd=cwd,
                permission_mode=permission_mode,
                on_text_chunk=on_text_chunk,
                on_tool_use=on_tool_use,
                on_process_start=on_process_start,
                on_usage=on_usage,
                on_status=on_status,
                should_stop=should_stop,
                append_system_prompt=append_system_prompt,
                codex_bin=profile.codex_bin,
                sandbox_mode=profile.codex_sandbox_mode,
                approval_policy=profile.codex_approval_policy,
                dangerous_bypass_level=profile.codex_dangerous_bypass,
                idle_timeout_sec=profile.codex_idle_timeout_sec,
                extra_env=codex_env,
                on_input_ready=on_input_ready,
                adopt=adopt,
            )
        except Exception as exc:
            if spawn_account and not getattr(exc, "cc_account", None):
                try:
                    exc.cc_account = spawn_account
                except Exception:  # noqa: BLE001
                    pass
            raise

    claude_env = load_claude_extra_env(profile) or {}
    if wake_context:
        claude_env = {**claude_env, **wake_context}
    if iso_root:
        # 隔离专用配置目录：不加载这个 profile 原来那套全局 CLAUDE.md / 记忆 / MCP / 会话记录，
        # settings.json 里挂着 isolation_guard.py。账号照旧走 runner 注入的 token。
        claude_env = {**claude_env, "CLAUDE_CONFIG_DIR": ensure_claude_home()}
    # 这个 bot 单独设的压缩线（<PROFILE>_COMPACT_AT），隔离工作区里也照用
    claude_env = {**claude_env, **compact_window.bot_env(profile.name)}
    if profile.claude_runner:
        # profile 级子后端选择优先于 claude env 文件，便于单独切换某个 bot。
        claude_env = {**claude_env, "CLAUDE_RUNNER": profile.claude_runner}
    input_kwargs = {"on_input_ready": on_input_ready} if on_input_ready is not None else {}
    if on_ask_user is not None:
        input_kwargs["on_ask_user"] = on_ask_user
    if adopt:
        input_kwargs["adopt"] = adopt
    return await run_claude(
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
        extra_env=claude_env or None,
        **input_kwargs,
    )
