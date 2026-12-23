"""Lark 系统提示词模板加载与渲染。

为什么不直接用 string.Template：模板里大量 bash 变量（$ANCHOR / $RESP / $1 等），
string.Template 会把 `$ANCHOR` 也识别成 identifier。
本模块只识别 `${name}` 形式（双大括号），bash 的孤立 `$var` 原样保留。

模板放在 prompts/ 目录：
    prompts/default.md         — 兜底模板（兼容当前单一 profile 行为）
    prompts/telegram.md        — Telegram 渠道模板（platform=telegram 时用）
    prompts/_dispatch.md       — 派单段落（条件性注入到 default 的 ${dispatch_section}）
    prompts/_runtime_env.md    — 运行环境约束（default / telegram 共用）
    prompts/{role}.md          — Trinity 角色模板（yushitai / zhongshu / ...）

调用入口：render_lark_prompt(profile, request_ctx) → str
"""

from __future__ import annotations

import os
import re
from typing import Optional

from bot_config import Profile

PROMPTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "prompts")

# 只识别 ${var} 形式，bash 的 $var / $(cmd) 不动
_VAR_RE = re.compile(r"\$\{([a-zA-Z_][a-zA-Z0-9_]*)\}")

# 简单内存缓存，避免每条消息都读盘（模板不会频繁改）
_template_cache: dict[str, str] = {}


def _load_template(name: str) -> str:
    """读取 prompts/{name}.md。命中缓存就直接返回。"""
    if name in _template_cache:
        return _template_cache[name]
    path = os.path.join(PROMPTS_DIR, f"{name}.md")
    with open(path, encoding="utf-8") as f:
        text = f.read()
    _template_cache[name] = text
    return text


def clear_cache() -> None:
    """测试或热重载用。生产基本不调。"""
    _template_cache.clear()


def render(template_name: str, ctx: dict) -> str:
    """读取模板，把 ${var} 替换为 ctx[var]。缺变量直接抛 KeyError，不静默。"""
    template = _load_template(template_name)

    def _sub(m: re.Match) -> str:
        var = m.group(1)
        if var not in ctx:
            raise KeyError(
                f"prompt template '{template_name}' 引用了未提供的变量 ${{{var}}}"
            )
        return str(ctx[var])

    return _VAR_RE.sub(_sub, template)


def _build_lark_commands(cli_profile: str, thread_id: str) -> dict:
    """生成 lark-cli 命令片段（reply_cmd_text / image / file，create_doc）。

    抽出来是为了：① 减少模板里硬编码 ② 角色模板需要时可直接复用。

    ⚠️ 回复锚点用环境变量 `$CC_LARK_MESSAGE_ID`，**不要**把本轮消息 id 写死进来。
    这段文本最终进 `--append-system-prompt`，而 Claude API 的 prompt cache 是前缀
    匹配：system 段哪怕只变一个消息 id，续轮首调就得把整段历史（实测 300k~750k
    tokens）重新写一遍缓存。改成 env 后同一话题的 system prompt 逐轮字节一致，
    历史直接命中 cache_read（对照实验：只改一个 id 就从全命中退回全重写）。
    bot 在 spawn 时把 CC_LARK_MESSAGE_ID / CC_LARK_USER_ID 注入子进程 env，Bash
    工具里可直接展开；本轮的具体 id 另外写在用户消息开头的【本轮】行里。
    """
    reply_flag = "--reply-in-thread " if thread_id else ""
    profile_flag = f"--profile {cli_profile} "
    anchor = '"$CC_LARK_MESSAGE_ID"'
    return {
        "reply_cmd_text": (
            f"lark-cli {profile_flag}im +messages-reply --as bot --message-id {anchor} "
            f'{reply_flag}--text "<文本>"'
        ),
        "reply_cmd_image": (
            f"cd <文件所在目录> && lark-cli {profile_flag}im +messages-reply --as bot "
            f"--message-id {anchor} {reply_flag}--image <相对路径>"
        ),
        "reply_cmd_file": (
            f"cd <文件所在目录> && lark-cli {profile_flag}im +messages-reply --as bot "
            f"--message-id {anchor} {reply_flag}--file <相对路径>"
        ),
        # 新版 lark-cli 已下线 v1 的 `--markdown`；正文先落本地 .md 文件再用 @路径 传入，
        # 避免多行内容在 shell 里被转义弄坏（绝对路径 / 相对路径都认）。
        "create_doc": (
            f"lark-cli {profile_flag}docs +create --as user "
            f'--title "<简短标题>" --doc-format markdown --content @<本地 .md 文件路径>'
        ),
    }


def _build_location_block(
    raw_chat_id: str,
    thread_id: str,
    is_group: bool,
    brand: str,
    domain: str,
    cli_profile: str,
) -> str:
    """构造"当前会话信息"那一块条件性文本。

    只放**同一话题内逐轮不变**的信息。本轮消息 id / 提问者这类每轮都变的字段
    不进这里（进了就会让 system prompt 每轮不同、prompt cache 全失效，见
    _build_lark_commands 的说明），改为写在用户消息开头的【本轮】行 + 环境变量。
    """
    lines = [f"- chat_id: {raw_chat_id}"]
    if thread_id:
        lines.append(f"- thread_id: {thread_id}（话题群 / topic thread）")
    lines.append(
        "- 本轮用户消息 id 与提问者 open_id：见用户消息开头的【本轮 · …】行；"
        "在 Bash 里也可直接用环境变量 `$CC_LARK_MESSAGE_ID`（回复锚点）/ "
        "`$CC_LARK_USER_ID`（提问者）"
    )
    lines.append(f"- 场景: {'群聊' if is_group else '私聊'}")
    lines.append(f"- 平台: {brand}（domain: {domain}）")
    lines.append(f"- 对应 lark-cli profile: **{cli_profile}**")
    return "\n".join(lines)


def _build_tg_location_block(
    raw_chat_id: str,
    thread_id: str,
    is_group: bool,
    bot_username: str,
    profile_name: str,
) -> str:
    """Telegram 版"当前会话信息"。同样只放同一会话内逐轮不变的字段（prompt cache）。"""
    lines = [f"- chat_id: {raw_chat_id}"]
    if thread_id:
        lines.append(
            f"- 会话键: {thread_id}"
            "（Telegram 没有话题群，这是 bot 为本群合成的会话 id）"
        )
    lines.append(
        "- 本轮用户消息 id 与提问者 id：见用户消息开头的【本轮 · …】行；"
        "在 Bash 里也可直接用环境变量 `$CC_LARK_MESSAGE_ID`（回复锚点，形如 "
        "`<chat_id>:<message_id>`）/ `$CC_LARK_USER_ID`（提问者）"
    )
    lines.append(f"- 场景: {'群聊' if is_group else '私聊'}")
    lines.append(f"- 平台: Telegram（bot @{bot_username or '?'}）")
    lines.append(f"- 对应 cc-lark profile: **{profile_name}**")
    return "\n".join(lines)


def _fmt_minutes(seconds: float) -> str:
    """秒 → 「N 分钟」/「N 小时」的短文本。"""
    seconds = float(seconds)
    if seconds >= 3600 and seconds % 3600 == 0:
        return f"{int(seconds // 3600)} 小时"
    return f"{int(round(seconds / 60))} 分钟"


# agy(Antigravity CLI) 的 MCP 调用形态：工具不叫 mcp__cc-lark__xxx，而是统一
# 经 call_mcp_tool 转发。下面这段贴在 claude 版说明前面做名字转译。
_AGY_MCP_ADAPTER = (
    "【本后端（Antigravity CLI / agy）怎么调下面这些工具】\n"
    "下文按 Claude 的命名写作 `mcp__cc-lark__<tool>`；在 agy 里它们**不是**独立工具，"
    "而是统一用内置的 `call_mcp_tool` 转发：server 名 `cc-lark`，tool 名就是去掉 "
    "`mcp__cc-lark__` 前缀那部分（`wake_me_in` / `cancel_wake` / `dispatch_task` / `handover` / "
    "`read_thread` / `set_model_effort` / "
    "`schedule_cron` / `list_crons` / `cancel_cron` / `pause_cron` / `resume_cron` / "
    "`update_cron`），参数原样传。**它们是真能用的**，别因为工具列表里看不到那个长名字"
    "就当成不存在。\n\n"
)

# kiro(Kiro CLI) 把 MCP 工具按 `@<server>/<tool>` 挂进工具列表，没有 ToolSearch 那套
# deferred 加载。下面这段贴在 claude 版说明前面做名字转译。
_KIRO_MCP_ADAPTER = (
    "【本后端（Kiro CLI）怎么调下面这些工具】\n"
    "下文按 Claude 的命名写作 `mcp__cc-lark__<tool>`；在 Kiro 里它们就是 MCP server "
    "`cc-lark` 下的同名工具（工具列表里显示成 `@cc-lark/wake_me_in` 这类），已经直接加载好，"
    "**不需要也没有** ToolSearch / tool_search 这一步，直接按名字调用、参数原样传。"
    "Kiro 自己的子 agent（delegate）同样跑在本轮进程组里，本轮结束就没了；要活过本轮的"
    "并行子任务照样用 `dispatch_task`。\n\n"
)

# pi(earendil-works/pi) 把 MCP server 名里的 `-` 换成 `_`：cc-lark 的工具在它那里叫
# `mcp__cc_lark__<tool>`，已经直接声明好（exposure=direct），不用 tool_search。
_PI_MCP_ADAPTER = (
    "【本后端（pi）怎么调下面这些工具】\n"
    "下文按 Claude 的命名写作 `mcp__cc-lark__<tool>`；pi 会把 server 名里的 `-` 换成 `_`，"
    "所以你工具列表里它们叫 `mcp__cc_lark__wake_me_in`、`mcp__cc_lark__dispatch_task` 这类，"
    "已经直接加载好，**不需要** ToolSearch / tool_search，按这个名字直接调用、参数原样传。"
    "**它们是真能用的**，别因为名字对不上就当成不存在。\n\n"
)

_AGY_SYSTEM_NOTIFICATION_GUARD = (
    "【后台任务与系统通知处理规范】\n"
    "- 当收到后台异步任务（run_command 等 background task）或系统消息完成的回执通知时（如包含 `Command execution finished`、"
    "`Task id ... finished with result`、`Exit code:`、`Output:`、`收到来自系统的新消息` 等）：\n"
    "- **绝对严禁在向用户的回复中直接复读、引用或 dump 原始系统通知头与大段终端日志**"
    "（绝不要输出形如「收到来自系统的新消息：Command execution finished:...」的内容）；\n"
    "- 你必须在内部自行消化理解这些输出，向用户回复时**只能输出精炼的人话结论与后续操作**，"
    "严禁把原始终端调试日志直接暴露给用户。\n\n"
)



def _build_timeout_ctx(profile: Profile, runner: str) -> dict:
    """按实际配置渲染超时阈值文案，别在模板里写死数字。

    历史上模板写死「15 分钟无输出 / 60 分钟 wall-clock 强杀」，但本机早已
    CLAUDE_WALL_CLOCK_LIMIT_SEC=0（不限），agent 被一个不存在的上限吓着，会把本可
    一口气做完的活切碎或多排 wake。这里把 claude_pty 的 IDLE/STUCK 常量与
    resolve_claude_wall_clock_limit 的结果渲染进去，模板只引用变量。
    """
    backend = (runner or "claude").strip().lower()
    try:
        from claude_pty import IDLE_TIMEOUT as _idle, STUCK_CHILD_TIMEOUT as _stuck
    except Exception:  # noqa: BLE001 — 常量拿不到就退回历史默认
        _idle, _stuck = 300, 3600

    if backend in {"claude", "codex", "qoder", "kiro"} or backend not in {"opencode", "mimo", "grok", "maka", "agy"}:
        if backend == "codex":
            idle = int(getattr(profile, "codex_idle_timeout_sec", 3600) or 3600)
            rules = [f"连续 {_fmt_minutes(idle)}没有任何新输出 → 强杀"]
            stuck_minutes = int(round(idle / 60))
            wall_rule = "单轮总时长不设上限（只要持续有输出就不会因总时长被杀）"
        else:
            from bot_config import resolve_claude_wall_clock_limit
            wall = resolve_claude_wall_clock_limit(profile_name=profile.name)
            stuck_minutes = int(round(_stuck / 60))
            if backend == "qoder":
                # qoder_runner 的判活和 claude print 同构（无输出且无子进程 / 有子进程但卡住 /
                # wall-clock），只是「无输出」的阈值取 profile 的 qoder_idle_timeout_sec
                _idle = int(getattr(profile, "qoder_idle_timeout_sec", 600) or 600)
            elif backend == "kiro":
                _idle = int(getattr(profile, "kiro_idle_timeout_sec", 600) or 600)
            elif backend == "pi":
                _idle = int(getattr(profile, "pi_idle_timeout_sec", 600) or 600)
            rules = [
                f"{_fmt_minutes(_idle)}内完全无输出且无子进程 → 强杀",
                f"有子进程但你 {_fmt_minutes(_stuck)}没新输出 → 强杀",
            ]
            if wall > 0:
                wall_rule = f"任何情况下单轮 {_fmt_minutes(wall)} wall-clock → 强杀"
            else:
                wall_rule = "本机未设单轮 wall-clock 上限（只要持续有输出就不会因总时长被杀）"
        rules.append(wall_rule)
    else:
        idle_attr = {
            "opencode": "opencode_idle_timeout_sec",
            "mimo": "mimo_idle_timeout_sec",
            "grok": "grok_idle_timeout_sec",
            "maka": "maka_idle_timeout_sec",
            "agy": "agy_idle_timeout_sec",
        }[backend]
        idle = int(getattr(profile, idle_attr, 300) or 300)
        stuck_minutes = int(round(idle / 60))
        rules = [f"连续 {_fmt_minutes(idle)}没有任何新输出 → 强杀"]
        wall_rule = "单轮总时长不设上限（只要持续有输出就不会因总时长被杀）"
        rules.append(wall_rule)

    return {
        "timeout_rules": "；".join(rules),
        "stuck_minutes": str(stuck_minutes),
        "wall_clock_rule": wall_rule,
    }


def _build_global_run_gate() -> str:
    """全局并发闸门的实际额度（CC_LARK_MAX_CONCURRENT_RUNS）。

    以前模板里写死「默认同时只跑 4 个 run」，那只是代码缺省值；本机 .env 配成别的数后，
    agent 会照着假数字跟用户说"最多 4 个同时跑"。改成按运行中的配置渲染。
    """
    from run_control import MAX_CONCURRENT_RUNS

    if MAX_CONCURRENT_RUNS <= 0:
        return "本机当前未设上限（`CC_LARK_MAX_CONCURRENT_RUNS`≤0）"
    return (f"本机当前同时最多跑 {MAX_CONCURRENT_RUNS} 个 run，含你自己这一轮，"
            "由 `CC_LARK_MAX_CONCURRENT_RUNS` 配置")


def _build_dispatch_cap() -> str:
    """每群子会话上限（DISPATCH_CONCURRENCY_CAP，缺省 7），和 dispatcher 同一口径。

    模板里原来写死「上限 7」，本机 .env 调大后 agent 还会照着 7 个一波去分批派。
    """
    try:
        cap = int(str(os.getenv("DISPATCH_CONCURRENCY_CAP", "")).strip() or 7)
    except ValueError:
        cap = 7
    return str(cap)


def _build_workspace_routing(profile: Profile) -> str:
    """dispatch_task 的「派到哪个群」子说明（从工作域路由表生成）。没配表就空串。

    与 cc_mcp_server 渲染进工具说明的那份同源（都读 workspaces.py），这里再说一遍
    是因为**工具说明只有调用工具时才被认真看**，而"用户说的项目名 ≠ 当前群"这件事
    得在 system prompt 里就先钉住。表几乎不变，所以不会打断 prompt cache 前缀。

    Telegram 渠道一律不注入：工作域指向的是 Lark 群（oc_…），拿 Telegram bot 往那儿
    建话题根本发不出去。告诉它一个用不了的参数只会换来一次失败的派发。
    """
    if getattr(profile, "is_telegram", False):
        return ""
    try:
        import workspaces
        catalog = workspaces.catalog_doc(indent="    ")
    except Exception:  # noqa: BLE001 — 路由表缺失/损坏只是少一段说明
        return ""
    if not catalog:
        return ""
    return (
        "\n  - **派到哪个群（`workspace` 参数）**：本机配了工作域路由表——"
        "**一个工作域 = 一个项目 = 一个 Lark 群 = 一个工作目录**。"
        "用户提到哪个项目（「去 KYT 查」「SPX 那边改」），就把 `workspace` 传成它，"
        "**别把活留在当前群**——当前群往往是另一摊活、另一个目录，那就是派错了。"
        "他没点名项目时才省略（= 当前群，老行为）。传了 workspace 就别再在 prompt 里"
        "写死路径，子会话会直接在那个目录里开工。`schedule_cron` 同样支持（但那条 cron "
        "从此归目标群管，只能在那边 list/pause/cancel）。可选工作域：\n"
        + catalog
    )


def _build_dispatch_section(
    profile: Profile,
    raw_chat_id: str,
    asker_open_id: str,
    cli_profile: str,
    thread_id: str,
    is_group: bool,
) -> str:
    """派单段落，按条件注入。和原 _build_lark_system_prompt 的判定一致。"""
    if not (
        is_group
        and not thread_id
        and profile.dispatch_chat_id
        and raw_chat_id != profile.dispatch_chat_id
    ):
        return ""

    asker_at_tag = (
        f'{{"tag":"at","user_id":"{asker_open_id}"}}'
        if asker_open_id
        else '{"tag":"text","text":""}'
    )
    return render(
        "_dispatch",
        {
            "raw_chat_id": raw_chat_id,
            "dispatch_chat_id": profile.dispatch_chat_id,
            "asker_open_id_display": asker_open_id or "<未知>",
            "cli_profile": cli_profile,
            "asker_at_tag": asker_at_tag,
        },
    )


def render_lark_prompt(
    profile: Profile,
    raw_chat_id: str,
    thread_id: str,
    user_message_id: str,
    is_group: bool,
    asker_open_id: str = "",
    ticket_state: Optional[str] = None,
    ticket_id: str = "",
    ticket_history: str = "",
    runner: str = "",
    bot_username: str = "",
) -> str:
    """构造注入到 Claude 的 Lark 系统提示。

    选择模板：
        profile.role 存在  → prompts/{role}.md（trinity 角色模板）
        profile.role 不存在 → prompts/default.md（兼容当前行为）

    runner：本轮会话后端。运行时 MCP 工具（wake_me_in / dispatch_task / ...）只注入
    claude/codex 后端（agent_runner 只给这两个后端透传 wake_context），所以 prompt 里的
    工具介绍段必须跟着分支——否则 opencode/mimo 的 agent 会被教唆去调不存在的工具、
    或开"过会儿回来"的空头支票。
    """
    cli_profile = profile.lark_cli_profile or profile.name
    brand = profile.brand_label

    backend = (runner or "claude").strip().lower()
    timeout_ctx = _build_timeout_ctx(profile, backend)
    # 共用段落里唯一一处"渠道相关"的命令示例（AskUserQuestion 的替代方案）：
    # Lark 用 lark-cli，Telegram 用 tg-cli。其余文案两个渠道通用。
    shared_ctx = {
        **timeout_ctx,
        "workspace_routing": _build_workspace_routing(profile),
        "global_run_gate": _build_global_run_gate(),
        "dispatch_cap": _build_dispatch_cap(),
        "ask_cmd": (
            f"{os.path.join(os.path.dirname(PROMPTS_DIR), 'tg-cli')} send "
            '--text "<问题>"'
            if profile.is_telegram
            else 'lark-cli ... im +messages-reply ... --text "<问题>"'
        ),
    }
    shared_ctx["ask_user_rule"] = _ask_user_rule(profile, backend, shared_ctx["ask_cmd"])
    # qoder 的 MCP 工具名与 Claude 完全一致（mcp__cc-lark__*），直接用 Claude 那份
    if backend in {"claude", "codex", "agy", "qoder", "kiro", "pi"}:
        runtime_mcp_section = render("_runtime_mcp_claude", shared_ctx)
        if backend == "kiro":
            runtime_mcp_section = _KIRO_MCP_ADAPTER + runtime_mcp_section
        if backend == "pi":
            runtime_mcp_section = _PI_MCP_ADAPTER + runtime_mcp_section
        if backend == "agy":
            # agy 不把 MCP 工具铺平成 mcp__<server>__<tool>，而是统一走 call_mcp_tool，
            # 并前置后台任务回执防复读规范
            runtime_mcp_section = _AGY_MCP_ADAPTER + _AGY_SYSTEM_NOTIFICATION_GUARD + runtime_mcp_section
    else:
        runtime_mcp_section = render("_runtime_mcp_other", shared_ctx)

    # ⚠️ user_message_id 故意不进 system prompt（只在 Trinity 角色模板里保留
    # ${message_id}）：它每轮都变，会把 Claude API 的 prompt cache 前缀打断。
    # 默认路径下本轮 id 走用户消息开头的【本轮】行 + CC_LARK_MESSAGE_ID env。
    base_ctx = {
        "runtime_mcp_section": runtime_mcp_section,
        # 「运行环境约束（通用）」是 Lark / Telegram 两套模板共用的一大段，抽成
        # partial 单独维护，避免两边各改一份漂移。
        "runtime_env_section": render("_runtime_env", shared_ctx),
        "brand": brand,
        "cli_profile": cli_profile,
        "location_block": _build_location_block(
            raw_chat_id, thread_id, is_group, brand, profile.domain, cli_profile,
        ),
        "dispatch_section": _build_dispatch_section(
            profile, raw_chat_id, asker_open_id, cli_profile, thread_id, is_group,
        ),
        **_build_lark_commands(cli_profile, thread_id),
        **timeout_ctx,
    }

    role = getattr(profile, "role", None)
    if not role and profile.is_telegram:
        # Telegram 渠道有自己的一套"手脚"（tg-cli）和渲染限制，模板另开一份；
        # 运行时 MCP / 运行环境约束两段仍与 Lark 共用。
        return render("telegram", {
            **base_ctx,
            "tg_cli": os.path.join(os.path.dirname(PROMPTS_DIR), "tg-cli"),
            "bot_username": bot_username or "bot",
            "profile_name": profile.name,
            "location_block": _build_tg_location_block(
                raw_chat_id, thread_id, is_group, bot_username, profile.name,
            ),
        })
    if not role:
        return render("default", base_ctx)

    # Trinity 角色模板：注入角色-特定上下文
    role_ctx = {
        **base_ctx,
        "role": role,
        "ticket_id": ticket_id or "<新 ticket>",
        "state": ticket_state or "<待创建>",
        "ticket_history": ticket_history or "<无>",
        "court_chat_id": profile.dispatch_chat_id or raw_chat_id,
        "boss_chat_id": raw_chat_id,
        "boss_open_id": asker_open_id or "<未知>",
        "yushitai_open_id": getattr(profile, "yushitai_open_id", "") or "<未配置>",
        "zhongshu_open_id": getattr(profile, "zhongshu_open_id", "") or "<未配置>",
        "menxia_open_id": getattr(profile, "menxia_open_id", "") or "<未配置>",
        "shangshu_open_id": getattr(profile, "shangshu_open_id", "") or "<未配置>",
        "ganhuode_open_id": getattr(profile, "ganhuode_open_id", "") or "<未配置>",
        "message_id": user_message_id,
        "redraft_count": "0",  # TODO: 从 ticket history 算
        "rejection_count": "0",  # TODO: 从 ticket history 算
    }
    return render(role, role_ctx)


# ── 外部群（机主个人号代答）────────────────────────────────────────
# 与 default 模板的关键区别：说话人是**机主本人**而不是 bot，所有 lark-cli 都必须
# `--as user`（bot 账号根本不在那个外部群里），且不注入 dispatch / 运行时 MCP
# ——wake/dispatch 要往 bot 能看见的话题里发卡片，外部群没有这个前提。


def _build_external_location_block(
    chat_id: str,
    thread_id: str,
    group_name: str,
    owner_name: str,
    brand: str,
    cli_profile: str,
) -> str:
    lines = [f"- 群: {group_name or '(未命名外部群)'}（chat_id: {chat_id}）"]
    if thread_id:
        lines.append(f"- thread_id: {thread_id}（话题群 / topic thread）")
    lines.append(f"- 你的发言身份: **{owner_name} 本人**（user token，非 bot）")
    lines.append(
        "- 本轮消息 id 与提问者 open_id：见用户消息开头的【本轮 · …】行；"
        "Bash 里也可用 `$CC_LARK_MESSAGE_ID` / `$CC_LARK_USER_ID`"
    )
    lines.append(f"- 场景: 外部群聊")
    lines.append(f"- 平台: {brand}")
    lines.append(f"- 对应 lark-cli profile: **{cli_profile}**（必须 `--as user`）")
    return "\n".join(lines)


def _build_external_commands(cli_profile: str, thread_id: str) -> dict:
    reply_flag = "--reply-in-thread " if thread_id else ""
    profile_flag = f"--profile {cli_profile} "
    anchor = '"$CC_LARK_MESSAGE_ID"'
    return {
        "reply_cmd_image": (
            f"cd <文件所在目录> && lark-cli {profile_flag}im +messages-reply --as user "
            f"--message-id {anchor} {reply_flag}--image <相对路径>"
        ),
        "reply_cmd_file": (
            f"cd <文件所在目录> && lark-cli {profile_flag}im +messages-reply --as user "
            f"--message-id {anchor} {reply_flag}--file <相对路径>"
        ),
        "create_doc": (
            f"lark-cli {profile_flag}docs +create --as user "
            f'--title "<简短标题>" --doc-format markdown --content @<本地 .md 文件路径>'
        ),
    }


# 「这条不用回」的逃生阀。只在 require_mention=False（群里任何人说话都会触发）
# 时才给——那种场景确实需要 agent 自己判断该不该插嘴。
# ⚠️ 默认（require_mention=True）**不给**：被 @ 了还教它可以不回，实测 agy 会
# 对"@ 我 + 没什么正文"的消息一律吐 `-`，表现就是"艾特了没反应"。
_SKIP_SECTION = """【什么时候干脆别回】
本群里不是只有 @ 你才会唤醒你，所以有些消息本来就不该你接（别人之间在对话、纯寒暄、只有本人能拍板的事）。这种情况**只输出一个字符 `-`**，监听器会跳过本轮、群里一个字都不发。宁可不回，也不要替本人瞎答。

"""


def render_external_prompt(
    profile: Profile,
    *,
    chat_id: str,
    thread_id: str,
    group_name: str,
    owner_name: str,
    cli_profile: str,
    runner: str = "",
    allow_skip: bool = False,
) -> str:
    """外部群代答用的 system prompt（prompts/external_user.md）。

    allow_skip: 是否告诉 agent 可以用 `-` 跳过本轮。只有 require_mention=False
    的群才该开——被 @ 了就得答，给了逃生阀反而变成"艾特没反应"。
    """
    backend = (runner or "claude").strip().lower()
    timeout_ctx = _build_timeout_ctx(profile, backend)
    shared_ctx = {
        **timeout_ctx,
        "ask_cmd": 'lark-cli ... im +messages-reply --as user ... --text "<问题>"',
    }
    ctx = {
        **timeout_ctx,
        "brand": profile.brand_label,
        "owner_name": owner_name,
        "cli_profile": cli_profile,
        "location_block": _build_external_location_block(
            chat_id, thread_id, group_name, owner_name, profile.brand_label, cli_profile,
        ),
        # 外部群不给运行时 MCP：wake/dispatch 的落点是 bot 能发卡片的话题，
        # 这里 bot 不在群里，排了也送不到，不如明确告诉它没有。
        "runtime_mcp_section": render("_runtime_mcp_other", shared_ctx),
        "runtime_env_section": render("_runtime_env", shared_ctx),
        "skip_section": _SKIP_SECTION if allow_skip else "",
        **_build_external_commands(cli_profile, thread_id),
    }
    return render("external_user", ctx)

# ── 自检 ───────────────────────────────────────────────────────────

def _self_test():
    """跑一遍 default 模板渲染，确认没遗漏变量。"""
    from bot_config import Profile

    fake = Profile(
        name="test",
        app_id="cli_test",
        app_secret="secret",
        platform="lark",
        domain="open.larksuite.com",
        default_cwd="/tmp",
    )
    out = render_lark_prompt(
        fake,
        raw_chat_id="oc_xxx",
        thread_id="",
        user_message_id="om_yyy",
        is_group=False,
        asker_open_id="ou_zzz",
    )
    assert "你正在通过 Lark" in out or "你正在通过Lark" in out
    assert "oc_xxx" in out
    assert "om_yyy" not in out, "本轮消息 id 不该进 system prompt（会打断 prompt cache）"
    assert "$CC_LARK_MESSAGE_ID" in out
    assert "lark-cli --profile test" in out
    print(f"default template render OK, {len(out)} chars")

    # 带 dispatch 的渲染
    fake_with_dispatch = Profile(
        name="test",
        app_id="cli_test",
        app_secret="secret",
        platform="lark",
        domain="open.larksuite.com",
        default_cwd="/tmp",
        dispatch_chat_id="oc_dispatch",
    )
    out2 = render_lark_prompt(
        fake_with_dispatch,
        raw_chat_id="oc_other",
        thread_id="",
        user_message_id="om_yyy",
        is_group=True,
        asker_open_id="ou_zzz",
    )
    assert "调度 / 派单" in out2
    assert "oc_dispatch" in out2
    print(f"default+dispatch template render OK, {len(out2)} chars")


if __name__ == "__main__":
    _self_test()


# 能接 Lark 提问卡时（claude print 后端 + stream-json 输入 + 全自动，见 ask_user.py）
_ASK_USER_RULE_CARD = (
    "- **需要用户拍板 / 让用户选的时候，可以直接调 `AskUserQuestion`**：bot 会把问题做成一张"
    "选项卡片发到话题里（会推送通知），用户点选或直接打字回答后，答案在**同一轮**里回到你手上，"
    "你接着干，不用结束本轮。适合「做到一半要用户选方案 / 确认有风险的操作」。注意：\n"
    "  1. 每题 2~4 个选项、写清楚，选项的 label 本身就是答案；用户也可能写「其他」，按原话理解。\n"
    "  2. 用户最长 30 分钟不回答会返回「没回答」——那时把问题写进最终回复、结束本轮，别再调。\n"
    "  3. 只在全自动模式（bypassPermissions，默认）下可用；用户用 `/mode` 切到别的模式时别调，会一直挂着。\n"
    "  4. 本轮主体已经做完、只是顺带问下一步的，直接在最终回复里问就行，不必用卡片。"
)
# 接不了提问卡的后端 / 渠道：沿用老规矩（${ask_cmd} 在下面现填）
_ASK_USER_RULE_TEXT = """- **不要调用 `AskUserQuestion`**：cc-lark 环境没有承接选项卡 UI 的前端，AskUserQuestion 会一直挂着等不到响应（卡片上表现为「⚠️ 无输出 N 分钟」直到 15 分钟红线被强杀），用户根本看不到选项也没法点。需要向用户提问 / 让用户做决策时，二选一：
  1. **直接在本轮文字回复里把问题问出来**（带选项编号或清晰候选），用户下一条消息就是答案，下一轮自然继续；
  2. **或者用 `${ask_cmd}` 主动把问题作为一条新消息发到当前 thread**，然后本轮收尾结束对话，等用户回复触发下一轮。
  两种都行，由你根据"这个问题是不是本轮回复的自然延伸"来决定——是就走方式 1，不是（比如本轮主体已经做完一件事，只是顺便要确认下一步方向）就走方式 2 或直接收尾。"""


def _ask_user_rule(profile, backend: str, ask_cmd: str) -> str:
    if backend == "claude" and not getattr(profile, "is_telegram", False):
        try:
            from claude_runner import ask_user_supported
            env = {"CLAUDE_RUNNER": profile.claude_runner} if getattr(profile, "claude_runner", "") else None
            if ask_user_supported(None, env):
                return _ASK_USER_RULE_CARD
        except Exception:  # noqa: BLE001 —— 判断不了就按老规矩
            pass
    return _ASK_USER_RULE_TEXT.replace("${ask_cmd}", ask_cmd)
