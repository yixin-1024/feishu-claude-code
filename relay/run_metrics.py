"""每轮任务收尾时往 runs.jsonl 记一行：耗时、首响、token、成败。"""

from __future__ import annotations

import json
import os
import time

from log_util import log
from relay import run_text

# ── 每轮运行记录（runs.jsonl）────────────────────────────────────
# 以前跑完只记一行「完成 runner=claude session=…」：没有耗时、首响、token、成败，
# 「哪个群最费额度 / 最近是不是变慢了」答不上来。每轮收尾追加一行 JSON：
#   ~/.feishu-claude/runs.jsonl（CC_LARK_RUNS_LOG 改路径；设成空串关掉）
# 超过 50MB 滚一代（.1），不用另配 logrotate。


def _runs_log_path() -> str:
    raw = os.getenv("CC_LARK_RUNS_LOG")
    if raw is None:
        raw = "~/.feishu-claude/runs.jsonl"
    return os.path.expanduser(raw.strip()) if raw.strip() else ""


_WAKE_PROMPT_MARK = "[⏰ 自动唤醒]"  # scheduler._build_wake_prompt 的开头

# 话题（oc:omt）-> 触发它的定时任务名。spawning._handle_spawn 登记，这条话题的第一轮收尾时取走，
# 写进 runs.jsonl 的 cron 列：哪条定时任务最费、是不是经常白跑，按这一列一加就知道。
# 只放内存：热重启接管的那一轮会丢标记，按 thread 还能和同话题别的行对上。
RUN_CRON: dict[str, str] = {}


def is_wake_turn(text: str, preview_text: str = "") -> bool:
    """这一轮是不是 wake_me_in 到点的自动唤醒。

    text 进到 run_core.execute_run 时前面已经拼好了话题上下文 / 别的 bot 的工作过程，唤醒标记
    常排在几千字之后——只看 text 开头会漏（2026-12-20 当天 58 次唤醒全记成了 False）。
    preview_text 是这条消息的原文，有它就只看它；全文搜不行，话题历史里上一次的唤醒
    消息会把普通轮次也算进去。
    """
    return _WAKE_PROMPT_MARK in (preview_text or text or "")[:200]


def record_run_metrics(
    bot,
    *,
    chat_id: str,
    session,
    run_t0: float,
    first_output_ts: float,
    success: bool,
    usage: dict | None,
    retries: int,
    error,
    stopped: bool,
    adopted: bool,
    wake: bool,
    session_id: str = "",
    effort: str = "",
    limit_hits: int = 0,
    compact_s: float = 0.0,
    compact_n: int = 0,
) -> None:
    """session_id / effort：这一轮实际用的。session 对象上的 session_id 要到收尾之后才
    写回（话题第一轮还是空的），effort 没在话题里钉过时也是空的（跟默认走），所以由
    调用方把跑完拿到的 id 和卡片上显示的那个档位传进来。

    limit_hits：这一轮撞了几次用量墙（撞墙后切号续跑不算进 retries；2026-12-22 晚 14 个
    会话同时撞墙、全部自动续上，runs.jsonl 里却一点痕迹没有，只能去翻 cc-lark.log）。

    compact_s：这一轮花在压缩上下文上的秒数。压缩排在开口之前时首响会多出 1~3 分钟，
    看首响离群先看这一列（以前只能去翻会话记录里的 compact_boundary）。

    compact_n：这一轮压了几次。压缩线设得低的 bot 会一轮里连着压（2026-12-23 夜 research
    的 100k 线：一轮 30 分钟压 7 次、22 分钟在压缩，压完上下文已有 7~9 万，离线只剩一两次
    工具调用），compact_n ≥ 3 或 compact_s 占了大半轮就是压缩线偏低。

    context_tokens / context_limit：收尾时卡片 footer 上的「上下文 X / Y」，Y 是这个 bot
    的压缩线（没设就是模型窗口）。

    run_*_tokens / session_cost_usd：算「哪个群、哪条定时任务最费」用这几列。input_tokens 那四列
    只是最后一次调用（2026-12-27 拿它算成本，比实际少了 40 倍）。"""
    path = _runs_log_path()
    if not path:
        return
    try:
        now = time.time()
        u = usage or {}
        raw_chat, _, thread = (chat_id or "").partition(":")
        rec = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "profile": bot.profile.name,
            "chat": raw_chat,
            "thread": thread,
            "runner": getattr(session, "runner", "") or "",
            "model": getattr(session, "model", "") or "",
            "effort": effort or getattr(session, "effort", "") or "",
            "session": str(session_id or getattr(session, "session_id", "") or "")[:36],
            "elapsed_s": round(now - run_t0, 1),
            "first_output_s": round(first_output_ts - run_t0, 1) if first_output_ts else None,
            "ok": bool(success) and not stopped,
            "stopped": bool(stopped),
            "retries": int(retries or 0),
            "limit_hits": int(limit_hits or 0),
            "compact_s": round(float(compact_s or 0.0), 1),
            "compact_n": int(compact_n or 0),
            "error": f"{type(error).__name__}: {str(error)[:160]}" if error else "",
            "input_tokens": u.get("input_tokens"),
            "output_tokens": u.get("output_tokens"),
            "cache_read_tokens": u.get("cache_read_input_tokens", u.get("_cached_input_tokens")),
            "cache_write_tokens": u.get("cache_creation_input_tokens"),
            "context_tokens": run_text.usage_context_tokens(u) or None,
            "context_limit": int(u.get("_context_window") or 0) or None,
            # 这一轮所有调用加起来（上面四列只是最后一次调用，卡片上的「上下文」用）。现在只有
            # claude 报：主循环的合计，不含子 agent
            "run_input_tokens": u.get("_run_input_tokens"),
            "run_output_tokens": u.get("_run_output_tokens"),
            "run_cache_read_tokens": u.get("_run_cache_read_tokens"),
            "run_cache_write_tokens": u.get("_run_cache_write_tokens"),
            # 这一轮花了多少：按 token 计价、自己算了钱的后端（pi）才有
            "cost_usd": u.get("total_cost_usd") or u.get("cost_usd") or u.get("_turn_cost_usd"),
            # claude 报的是这个会话到现在的累计（含子 agent）：同一个 session 相邻两行相减
            "session_cost_usd": u.get("_session_cost_usd"),
            "adopted": adopted,
            "wake": wake,
            "cron": RUN_CRON.pop(chat_id or "", ""),
        }
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        try:
            if os.path.getsize(path) > 50 * 1024 * 1024:
                os.replace(path, path + ".1")
        except OSError:
            pass
        with open(path, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception as e:
        log(bot.profile.name, "metrics", "warn", f"runs.jsonl 写入失败: {type(e).__name__}: {e}")
