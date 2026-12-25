"""工具调用 → 卡片上的一行字（「🔧 执行命令：`ls`」），以及认出同一次调用用的标识。"""

from __future__ import annotations

import contextvars
import os

from feishu_client import defuse_at_text

# 卡片上工具轨迹保留几条。5 条太少——一轮里 agent 常连着跑十来个命令，
# 用户回看时只剩最后几个就等于看不见过程。
TOOL_HISTORY_SHOWN = 10

# 各后端"主参数"的字段名（Claude / agy / 常见变体混在一起按优先级取第一个命中）。
# 通用兜底靠它把 `⚙️ some_tool` 变成 `⚙️ some_tool `真实入参``。
_TOOL_PRIMARY_KEYS = (
    "command",
    "CommandLine",  # shell
    "file_path",
    "path",
    "AbsolutePath",
    "TargetFile",
    "target_file",
    "notebook_path",
    "image_path",
    "image_paths",  # 图片读取
    "pattern",
    "Pattern",
    "query",
    "Query",  # 搜索
    "DirectoryPath",
    "SearchDirectory",
    "SearchPath",
    "url",
    "Url",
    "description",
    "prompt",
    "tool_name",
    "name",
)


# 折叠面板里要看完整命令：_format_tool_full 临时把 _short_arg 的截断放宽到这么长
_TOOL_ARG_LIMIT: contextvars.ContextVar[int] = contextvars.ContextVar("_TOOL_ARG_LIMIT", default=0)
_TOOL_FULL_ARG_LIMIT = 300


def short_arg(value: object, limit: int = 96) -> str:
    """把入参压成一行短文本：家目录换 ~、去掉换行、超长中间省略。"""
    wide = _TOOL_ARG_LIMIT.get()
    if wide and limit < wide:
        limit = wide
    text = str(value or "").replace("\n", " ").strip()
    if not text:
        return ""
    home = os.path.expanduser("~")
    if text.startswith(home):
        text = "~" + text[len(home) :]
    if len(text) > limit:
        head = text[: limit - 24]
        text = f"{head}…{text[-20:]}"
    return text


def _tool_primary_arg(inp: dict) -> str:
    """按 _TOOL_PRIMARY_KEYS 优先级取一个能说明"在干什么"的入参。"""
    if not isinstance(inp, dict):
        return ""
    for key in _TOOL_PRIMARY_KEYS:
        val = inp.get(key)
        if isinstance(val, (str, int, float)) and str(val).strip():
            return short_arg(val)
        if isinstance(val, list) and val:
            strs = [str(x).strip() for x in val if isinstance(x, (str, int, float)) and str(x).strip()]
            if strs:
                return short_arg(", ".join(strs))
    # 支持 Kiro CLI 等将参数放在 operations: [{mode: ..., path: ..., image_paths: [...]}] 里的结构
    ops = inp.get("operations")
    if isinstance(ops, list) and ops:
        targets: list[str] = []
        for op in ops:
            if not isinstance(op, dict):
                continue
            for key in _TOOL_PRIMARY_KEYS:
                v = op.get(key)
                if isinstance(v, (str, int, float)) and str(v).strip():
                    targets.append(str(v).strip())
                    break
                if isinstance(v, list) and v:
                    strs = [str(x).strip() for x in v if isinstance(x, (str, int, float)) and str(x).strip()]
                    if strs:
                        targets.extend(strs)
                        break
            else:
                for k, val in op.items():
                    if not k.startswith("_") and isinstance(val, str) and val.strip() and k not in ("mode",):
                        targets.append(val.strip())
                        break
        if targets:
            return short_arg(", ".join(targets))
    # 没命中已知字段名时，退而取第一个非空短字符串（未知后端的新工具也能有内容）。
    # 跳过 _ 开头的键——那是 runner 塞进来的内部标记（如 _agy_state），
    # 不能进 identity，否则 ACTIVE→DONE 会被当成两个不同的工具各占一行。
    for key, val in inp.items():
        if key.startswith("_"):
            continue
        if isinstance(val, str) and val.strip():
            return short_arg(val)
        if isinstance(val, list) and val:
            strs = [str(x).strip() for x in val if isinstance(x, (str, int, float)) and str(x).strip()]
            if strs:
                return short_arg(", ".join(strs))
    return ""


def _pick(inp: dict, *keys: str) -> str:
    """按 keys 优先级取入参；都没命中就回落到通用主参数。

    各后端字段名不统一（Claude=file_path、agy=AbsolutePath/TargetFile、
    grok=target_file、opencode/mimo 把入参压成一个 command 字符串、
    kiro 把读取放在 operations: [{mode: ..., path: ..., image_paths: [...]}]），
    这里统一兜住，卡片上就不会出现「读取：``」这种空壳。
    """
    for key in keys:
        val = inp.get(key)
        if isinstance(val, (str, int, float)) and str(val).strip():
            return short_arg(val)
        if isinstance(val, list) and val:
            strs = [str(x).strip() for x in val if isinstance(x, (str, int, float)) and str(x).strip()]
            if strs:
                return short_arg(", ".join(strs))
    # 支持 Kiro CLI 等将参数放在 operations: [{mode: ..., path: ..., image_paths: [...]}] 里的结构
    ops = inp.get("operations")
    if isinstance(ops, list) and ops:
        targets: list[str] = []
        for op in ops:
            if not isinstance(op, dict):
                continue
            found = False
            for k in keys:
                v = op.get(k)
                if isinstance(v, (str, int, float)) and str(v).strip():
                    targets.append(str(v).strip())
                    found = True
                    break
                if isinstance(v, list) and v:
                    strs = [str(x).strip() for x in v if isinstance(x, (str, int, float)) and str(x).strip()]
                    if strs:
                        targets.extend(strs)
                        found = True
                        break
            if not found:
                for subk in ("path", "file_path", "image_paths", "image_path", "AbsolutePath", "target_file"):
                    v = op.get(subk)
                    if isinstance(v, (str, int, float)) and str(v).strip():
                        targets.append(str(v).strip())
                        break
                    if isinstance(v, list) and v:
                        strs = [str(x).strip() for x in v if isinstance(x, (str, int, float)) and str(x).strip()]
                        if strs:
                            targets.extend(strs)
                            break
        if targets:
            return short_arg(", ".join(targets))
    return _tool_primary_arg(inp)


def tool_identity(name: str, inp: dict) -> str:
    """同一工具名下"这次调用"的标识（= 主参数），空串表示"还没拿到入参"。

    调用方拿它判断新事件是"同一个工具的后续状态"（覆盖上一行）还是
    "下一个工具/下一条命令"（新起一行）：名字相同 且（上一条没入参 或
    入参一致）→ 覆盖。

    ⚠️ 这是 2026-09-03 修掉的一个真 bug：老逻辑是 `if inp and tool_history:
    tool_history[-1] = tool_line`，只对"先报名字(inp 空)再补入参"的 Claude 有效；
    agy / 任何一次就带全参数上报的后端，每个新工具都会覆盖掉上一行，
    卡片上永远只剩一条工具记录。name 只为可读性保留，不参与标识。
    """
    del name
    return _tool_primary_arg(inp)


def format_tool_full(name: str, inp: dict) -> str:
    """同 _format_tool，但入参不截到 96 字（运行卡折叠面板里看完整命令）。"""
    token = _TOOL_ARG_LIMIT.set(_TOOL_FULL_ARG_LIMIT)
    try:
        return format_tool(name, inp)
    finally:
        _TOOL_ARG_LIMIT.reset(token)


def format_tool(name: str, inp: dict) -> str:
    """过程区的一行步骤。命令 / 入参是原文照贴给人看的，里面的 <at> 不能让卡片当成真 @：
    id 无效整张卡被拒（12-22 定格在「运行中」），id 有效就真把人叫了。"""
    return defuse_at_text(_format_tool_raw(name, inp))


def _format_tool_raw(name: str, inp: dict) -> str:
    n = (name or "").lower()
    inp = inp if isinstance(inp, dict) else {}
    # 完成态两个来源：agy_runner 塞的 _agy_state（DONE/ERROR），
    # 以及 codex/opencode/mimo 自带的 status（in_progress/completed/error）。
    agy_state = str(inp.get("_agy_state") or "").upper()
    status = str(inp.get("status") or "").lower()

    def mark(running: str) -> str:
        if agy_state == "DONE" or status == "completed":
            return "✅"
        if agy_state == "ERROR" or status in ("error", "failed"):
            return "❌"
        return running

    if n == "askuserquestion":
        # 只会是 content_block_start 那一下（入参还没到）；带问题的那次在 on_tool_use 里另走
        return "❓ **向你提问**"
    if n in ("bash", "run_command", "shell"):
        cmd = short_arg(inp.get("command") or inp.get("CommandLine") or "")
        status = str(inp.get("status") or "").lower()
        exit_code = inp.get("exit_code")
        if status == "completed":
            prefix = "✅" if exit_code in (0, "0", None) else "⚠️"
            suffix = "" if exit_code in (0, "0", None) else f"（exit {exit_code}）"
            return f"{prefix} **执行命令：** `{cmd}`{suffix}" if cmd else f"{prefix} **执行命令完成**{suffix}"
        cwd_hint = short_arg(inp.get("Cwd") or "", 40)
        tail = f"  ·  `{cwd_hint}`" if cwd_hint else ""
        return f"{mark('🔧')} **执行命令：** `{cmd}`{tail}" if cmd else f"{mark('🔧')} **执行命令...**"
    elif n in ("read_file", "read", "view_file", "view_code_item", "notebook_read"):
        target = _pick(inp, "file_path", "path", "AbsolutePath", "target_file", "image_path", "image_paths")
        return f"{mark('📄')} **读取：** `{target}`" if target else f"{mark('📄')} **读取文件...**"
    elif n in ("write_file", "write", "write_to_file"):
        target = _pick(inp, "file_path", "path", "TargetFile", "target_file")
        return f"{mark('✏️')} **写入：** `{target}`" if target else f"{mark('✏️')} **写入文件...**"
    elif n in ("edit_file", "edit", "replace_file_content", "multi_replace_file_content", "sed_file", "notebook_edit"):
        target = _pick(inp, "file_path", "path", "TargetFile", "target_file")
        return f"{mark('✂️')} **编辑：** `{target}`" if target else f"{mark('✂️')} **编辑文件...**"
    elif n in ("glob", "find_by_name"):
        pat = _pick(inp, "pattern", "Pattern", "SearchDirectory")
        return f"{mark('🔍')} **搜索文件：** `{pat}`" if pat else f"{mark('🔍')} **搜索文件...**"
    elif n in ("grep", "grep_search"):
        pat = _pick(inp, "pattern", "Query", "query")
        where = short_arg(inp.get("path") or inp.get("SearchPath") or "", 40)
        tail = f"  ·  `{where}`" if where else ""
        return f"{mark('🔎')} **搜索内容：** `{pat}`{tail}" if pat else f"{mark('🔎')} **搜索内容...**"
    elif n in ("list_dir",):
        dir_path = _pick(inp, "DirectoryPath", "path")
        return f"{mark('📁')} **列目录：** `{dir_path}`" if dir_path else f"{mark('📁')} **列目录...**"
    elif n in ("task", "invoke_subagent", "define_subagent", "manage_subagents"):
        detail = _pick(inp, "description", "prompt", "name")[:60]
        return f"{mark('🤖')} **子任务：** {detail}" if detail else f"{mark('🤖')} **子任务**"
    elif n in ("webfetch", "read_url_content", "open_browser_url"):
        url = _pick(inp, "url", "Url")
        return f"{mark('🌐')} **抓取网页：** `{url}`" if url else f"{mark('🌐')} **抓取网页...**"
    elif n in ("websearch", "search_web"):
        q = _pick(inp, "query", "Query")
        return f"{mark('🔍')} **搜索：** {q}" if q else f"{mark('🔍')} **网络搜索...**"
    elif n == "call_mcp_tool":
        server = short_arg(inp.get("ServerName") or inp.get("server") or "", 30)
        tool = short_arg(inp.get("ToolName") or inp.get("tool_name") or inp.get("tool") or "", 40)
        label = " / ".join(x for x in (server, tool) if x)
        return f"{mark('🔌')} **MCP：** `{label}`" if label else f"{mark('🔌')} **MCP 调用**"
    else:
        arg = _tool_primary_arg(inp)
        return f"{mark('⚙️')} **{name}** `{arg}`" if arg else f"{mark('⚙️')} **{name}**"
