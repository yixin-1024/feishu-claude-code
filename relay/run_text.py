"""一轮任务里和文字有关的整理：过程与结论的切分、用量 footer、报错文案、从回答里认选项、每轮开头那行。"""

from __future__ import annotations

import re

from auto_continue import IncompleteTaskError
from claude_runner import ClaudeConfigError


def thread_ctx_error_hint(err: str) -> str:
    """话题历史拉取失败时给用户的兜底提示。

    识别权限类错误（230027 / 缺 scope）给出可操作建议，否则原样带上原因。
    目的：避免新 bot 因读不到历史而"看起来很蠢"——明确告诉用户是读不到，
    不是没内容。
    """
    e = (err or "").lower()
    if "230027" in e or "scope" in e or "permission" in e:
        return (
            "⚠️ 我读不到这个话题的历史消息——本应用缺少群消息读取权限 "
            "`im:message.group_msg`。请到 Lark 开发者后台给本应用加上该权限并发布新版本。\n"
            "在那之前，请把要我做的事**直接贴在消息里**，我就能处理。"
        )
    return f"⚠️ 我读不到这个话题的历史消息（拉取失败：{err}）。请把要我做的事直接贴在消息里。"


# ── 每轮用户消息开头的【本轮】行 ─────────────────────────────
# 本轮消息 id / 提问者不再写进 system prompt（会打断 prompt cache，见
# lark_prompts._build_lark_commands），改为放在用户消息最前面一行 + CC_LARK_* env。
# Lark 话题的 thread_id 也在这一行：它每条话题不同，写进 system prompt 的话同一个群
# 里新开的话题互相读不到缓存（见 lark_prompts._build_location_block）。Telegram 的
# 会话键一个群只有一个，仍在它自己的 system prompt 里，这里不重复。
def turn_header(message_id: str, asker_open_id: str, thread_id: str = "") -> str:
    parts = []
    if message_id:
        parts.append(f"消息 id: {message_id}")
    if asker_open_id:
        parts.append(f"提问者 open_id: {asker_open_id}")
    if (thread_id or "").startswith("omt_"):
        parts.append(f"话题 thread_id: {thread_id}")
    header = ""
    if parts:
        header = "【本轮 · " + " · ".join(parts) + "】\n\n"

    if thread_id:
        try:
            import scheduler

            wakes = scheduler.get_pending_wakes_for_thread(thread_id)
            if wakes:
                wake_descs = []
                for w in wakes:
                    fire_at = w.get("fire_at", "")
                    time_str = fire_at[11:16] if len(fire_at) >= 16 else fire_at
                    note = (w.get("note") or "").strip()
                    wake_descs.append(f"原定 {time_str} 唤醒（note: {note!r}）")
                header += (
                    "【⏰ 待办唤醒提醒】当前话题存在未触发的排定唤醒："
                    + "；".join(wake_descs)
                    + "。如果本次用户交互已覆盖该待办或不再需要唤醒，请主动调用 `cancel_wake` 取消它，避免后续重复唤醒。\n\n"
                )
        except Exception:
            pass

    return header


# ── Lark 系统提示词（薄包装到 lark_prompts.render_lark_prompt） ──


def _context_window_for(model: str) -> int:
    m = (model or "").lower()
    if "[1m]" in m or "1m" in m:
        return 1_000_000
    if m.startswith("gpt-5") or "codex" in m:
        return 258_400
    return 200_000


# 模型会照抄它在话题历史里看到的旧卡片尾巴（lark-cli 读回来的卡片正文带着
# 「— 📊 上下文 56.4k / 1M (5.6%)」），自己在回答末尾编一行假的；bot 再追加真的，
# 卡片底部就出现两行、数字还对不上（11-10 prod 告警分诊：假 48k + 真 59.1k）。
# 只认整行就是 footer 的写法（行首是破折号），反引号里引用的不算。
_FAKE_FOOTER_LINE_RE = re.compile(r"^[ \t]*[—–-]+[ \t]*📊[ \t]*上下文[^\n]*$", re.M)


def strip_fake_usage_footer(text: str) -> str:
    """去掉模型仿写的「— 📊 上下文 …」行（真 footer 由 format_usage_footer 统一追加）。"""
    if not text or "📊" not in text:
        return text
    cleaned = _FAKE_FOOTER_LINE_RE.sub("", text)
    if cleaned == text:
        return text
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def usage_context_tokens(usage: dict | None) -> int:
    """卡片 footer 上「上下文」那个数：最后一次请求的 prompt + 输出。
    qoder 不回 token 数，只给上下文占比：runner 按「占比 × 模型窗口」估出 _context_tokens。"""
    u = usage or {}
    total = sum(
        int(u.get(k, 0) or 0)
        for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")
    )
    return total if total > 0 else int(u.get("_context_tokens") or 0)


# 压缩上下文占了这一轮多大比例，才在跑完的卡片上交代一句
_COMPACT_NOTE_SHARE = 0.25


def compact_footer_note(count: int, seconds: float, elapsed: float) -> str:
    """跑完的卡片上交代压缩上下文花掉的时间：「🗜 压缩 7 次 21m46s」。

    压缩期间卡片有提示，跑完就没痕迹了，回头看只知道这一轮慢。只在它确实拖慢了这一轮时
    才写：一轮里压了两次以上，或者压缩占了四分之一以上的时间；长任务里顺带压一次的不写。"""
    if count <= 0 or seconds < 1:
        return ""
    if count < 2 and seconds < max(0.0, elapsed) * _COMPACT_NOTE_SHARE:
        return ""
    return f"🗜 压缩 {count} 次 {fmt_elapsed(seconds)}"


def format_usage_footer(usage: dict, model: str) -> str:
    if not usage:
        return ""
    total_context = usage_context_tokens(usage)
    ratio = usage.get("_context_ratio")
    if total_context <= 0:
        if not isinstance(ratio, (int, float)) or ratio <= 0:
            return ""
        line = f"— 📊 上下文 {ratio * 100:.1f}%"
        credits = _credits_suffix(usage)
        return f"{line} · {credits}" if credits else line
    window = int(usage.get("_context_window") or 0) or _context_window_for(model)
    pct = ratio * 100 if isinstance(ratio, (int, float)) and ratio > 0 else total_context / window * 100

    def fmt(n: int) -> str:
        if n >= 1_000_000:
            s = f"{n / 1_000_000:.1f}".rstrip("0").rstrip(".")
            return f"{s}M"
        if n >= 1000:
            s = f"{n / 1000:.1f}".rstrip("0").rstrip(".")
            return f"{s}k"
        return str(n)

    line = f"— 📊 上下文 {fmt(total_context)} / {fmt(window)} ({pct:.1f}%)"
    # 有些后端（agy）一轮里会为每次工具调用重新发一次完整请求，累计消耗远大于
    # 上下文占用。两个数分开显示：百分比只反映上下文，本轮总消耗单独挂后面。
    turn_tokens = int(usage.get("_turn_tokens") or 0)
    if turn_tokens > total_context:
        line += f" · 本轮消耗 {fmt(turn_tokens)}"
    credits = _credits_suffix(usage)
    if credits:
        line += f" · {credits}"
    # 按 token 计价、runner 自己算了钱的后端（pi）：本轮花了多少
    cost = usage.get("_turn_cost_usd")
    if isinstance(cost, (int, float)) and cost > 0:
        line += f" · 本轮 ${cost:.4f}" if cost < 0.01 else f" · 本轮 ${cost:.2f}"
    return line


def _credits_suffix(usage: dict) -> str:
    """按 credits 计费的后端（qoder）：本轮扣了多少 / 会话累计。"""
    if not any(k in usage for k in ("_turn_credits", "_session_credits")):
        return ""
    from qoder_runner import format_credits_suffix

    # 升级前落盘的 last_usage 把会话累计记在 _turn_credits 里，没有 _session_credits
    return format_credits_suffix(usage)


def split_process_and_result(accumulated: str, result: str) -> tuple[str, str]:
    """把流式累积的 assistant 文字拆成「中间过程」和「最终产出」。

    `accumulated` 是整段跑下来所有 assistant 文字的拼接，尾部通常就是 `result`
    ——最终那条消息本身也是流式吐出来的，所以会重复出现在末尾。把尾部的 result
    抠掉，剩下的就是工具调用之间的叙述（中间过程）。工具执行轨迹（tool_history）
    从来没进 accumulated，所以天然不含"执行指令"那些 🔧 行。

    返回 (process, result)：process 为空表示这是一条自包含的单段回复，收尾时
    照旧只显示干净结论、不加过程区。"""
    from agy_runner import clean_leaked_system_output

    proc = clean_leaked_system_output((accumulated or "").strip())
    res = clean_leaked_system_output((result or "").strip())
    if not proc:
        return "", res
    if not res or proc == res:
        return "", res or proc
    if proc.endswith(res):
        proc = proc[: len(proc) - len(res)].strip()
    return proc, res


def compose_multi_turn(accumulated: str, turn_results: list[str]) -> tuple[str, str]:
    """一个进程跑了好几轮（插话 / 打断改道）时的收尾拆分。

    结论区 = 每一轮的最终文本依次排开（后面几轮是对插话的回复）；过程区 = 流式
    累积的文字里抠掉这些最终文本，剩下的叙述和插话标记。"""
    from agy_runner import clean_leaked_system_output

    proc = accumulated or ""
    for res in reversed(turn_results):
        i = proc.rfind(res)
        if i >= 0:
            proc = proc[:i] + proc[i + len(res) :]
    proc = clean_leaked_system_output(re.sub(r"\n{3,}", "\n\n", proc).strip())
    cleaned = [clean_leaked_system_output(r) for r in turn_results]
    result = cleaned[0] + "".join(f"\n\n---\n\n📩 **插话的回复**\n\n{r}" for r in cleaned[1:])
    return proc, result


def undelivered_block(texts: list[str]) -> str:
    return "\n\n【任务中途用户还补充了下面这些话，进程中断前没来得及处理，请一并处理】\n\n" + "\n\n---\n\n".join(
        t.strip() for t in texts
    )


# Claude CLI TUI 输出的 ANSI 控制序列（CSI / OSC / DEC private mode / 单字符）。
# PTY runner 抛 RuntimeError 时 detail 里会原样夹带这些，不清洗的话直接 dump 到
# Lark 卡片会变成"[22m [32m ▓▓ shift+tab"这种乱码淹没用户。
_ANSI_RE = re.compile(
    r"\x1b\[[?]?[0-9;]*[a-zA-Z]"  # CSI: ESC [ ... letter
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC: ESC ] ... BEL / ST
    r"|\x1b[=>]"  # 简单单字符
)
_CTRL_CHARS = "".join(chr(c) for c in range(32) if c not in (9, 10))  # 留 \t \n


def format_run_error(exc: BaseException | None) -> str:
    """把 PTY runner / Claude 子进程的异常清洗成给用户看的短文本。

    - ANSI 控制序列 strip 掉（CSI / OSC / DEC private mode）
    - 控制字符 strip（保留 \\t \\n）
    - 折叠空白 / 多余空行
    - 截断到 400 字符，给真正有用的报错头部留位置
    - "new session jsonl never appeared" 加一句业务友好提示
    """
    if exc is None:
        return "（未知错误）"
    raw = str(exc) if isinstance(exc, (IncompleteTaskError, ClaudeConfigError)) else f"{type(exc).__name__}: {exc}"
    s = _ANSI_RE.sub("", raw)
    s = s.translate({ord(c): None for c in _CTRL_CHARS})
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n{2,}", "\n", s).strip()
    if len(s) > 400:
        s = s[:400] + "…"
    if "new session jsonl never appeared" in s:
        s += (
            "\n💡 Claude Code TUI 已启动，但没有接收本轮输入或没有创建会话 JSONL。"
            "请重试；如果连续出现，先用备用 runner 承接或重启 bot。"
        )
    return s


def extract_options(text: str) -> list[tuple[str, str]]:
    """从文本中提取选项，适配 Claude Code 原生输出格式。"""
    lines = text.strip().split("\n")

    option_lines = []
    for line in reversed(lines):
        line = line.strip()
        if not line:
            if option_lines:
                break
            continue
        m = re.match(r"^(\d+|[a-zA-Z])[.）\)、]\s*(.+)", line)
        if m:
            option_lines.append((m.group(1), m.group(2).strip()))
        elif option_lines:
            break
        else:
            break
    option_lines.reverse()
    if len(option_lines) >= 2:
        return [(f"{key}. {desc}" if len(desc) <= 18 else f"{key}. {desc[:16]}..", key) for key, desc in option_lines]

    tail = "\n".join(lines[-3:]) if len(lines) >= 3 else text
    if re.search(r"\by\b.*\bn\b|Y/N|yes.*no|是/否|确认/取消", tail, re.IGNORECASE):
        return [("Yes", "yes"), ("No", "no")]

    return []


def fmt_elapsed(seconds: float) -> str:
    s = int(max(0, seconds))
    if s < 60:
        return f"{s}s"
    m, sec = divmod(s, 60)
    if m < 60:
        return f"{m}m{sec:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m"
