"""一次 agent 调用失败之后怎么办：认出是哪种错、切账号 / 换模型、排唤醒，以及续跑时给模型的提示。"""

from __future__ import annotations

import os
import re
import time

from bot_config import normalize_model
from bot_instance import BotInstance
from claude_runner import is_safeguards_error_text
from log_util import log
from relay import run_text, shared, tool_trace


# ── Hung 自动重试黑名单 ────────────────────────────────────
# 命中即跳过 auto-retry：这些是写操作（开卡 / 开户 / 扣费类），上一轮可能已经
# commit 了一半，重试会 double-write。user text + tool_history 任一命中即黑名单。
# 部署相关的 skill / endpoint 标记放 env CC_LARK_WRITE_OP_MARKERS（逗号分隔），
# 不进代码库；未设置则为空（通用框架默认无写操作黑名单）。
def _write_op_markers() -> tuple[str, ...]:
    raw = os.environ.get("CC_LARK_WRITE_OP_MARKERS", "")
    return tuple(m.strip() for m in raw.split(",") if m.strip())


def is_write_op_context(user_text: str, tool_history: list[str]) -> bool:
    blob = (user_text or "") + "\n" + "\n".join(tool_history or [])
    return any(m in blob for m in _write_op_markers())


# ── 上游中断自动续跑预算 ───────────────────────────────────
# 上游中断（流被掐断 / 5xx / 连接关闭 / CLI 进程炸）比 hung 安全得多——崩溃前的
# session 干净，resume 同一会话就能接着跑，所以给独立且更宽的预算，冷却递增避免
# 上游正在抖动时连撞。次数可用 CC_LARK_STALL_RETRY_MAX 调（0 = 关掉自动续跑）。
STALL_RETRY_MAX_DEFAULT = 3
STALL_COOLDOWNS = (10, 30, 60)

# 上游中断后 resume 续跑用的提示：既补全被截断的回复，又明令别重复已做的副作用。
STALL_RESUME_NUDGE = (
    "继续。上一轮回复在流式返回时被上游中断（API Error：连接中断 / 响应截断），"
    "请基于已经完成的工作补全最终回复；"
    "不要重复执行上一轮已经做过的写操作 / 命令 / 文件改动。"
)
# 写操作场景（开户 / 发卡 / 部署这类有外部副作用的）不能盲目续跑，但也不该直接
# 断在半路——改成「先核实再继续」，把幂等判断交给带完整上下文的同一个会话。
STALL_RESUME_NUDGE_WRITE = (
    "继续。上一轮回复在流式返回时被上游中断（API Error：连接中断 / 响应截断）。"
    "本轮涉及写操作 / 外部接口调用：请先核实上一轮最后一步是否已经生效"
    "（查库 / 查接口返回 / 看已有记录），已经生效的绝对不要重复执行，"
    "只补做剩下的步骤，然后给出最终回复。"
)


# ── 模型 safeguards 拦截自动降级 ──────────────────────────────
# Fable 5 的 safeguards 拦截（"...safeguards flagged this message... Try
# rephrasing the request in a new session or change your model."）对同一模型
# 重试 / 续跑必然复现，重试无益。命中时不走 stall 重试，直接把本对话模型切到
# 降级模型（默认 opus[1m]，env CC_LARK_SAFEGUARDS_FALLBACK_MODEL 可改），
# resume 同一 session 接着跑，并显式通知用户「因为这个错误已切换模型」。
_SAFEGUARDS_FALLBACK_MODEL_DEFAULT = "opus[1m]"


def safeguards_fallback_model() -> str:
    raw = os.environ.get("CC_LARK_SAFEGUARDS_FALLBACK_MODEL", "").strip()
    # 支持 /model 同款别名（opus / sonnet / …）
    return normalize_model(raw) or _SAFEGUARDS_FALLBACK_MODEL_DEFAULT


SAFEGUARDS_RESUME_NUDGE = (
    "继续。上一轮消息被模型 safeguards 误拦截，已自动切换模型接管本会话；"
    "请基于已经完成的工作继续任务并给出最终回复，"
    "不要重复执行上一轮已经做过的写操作 / 命令 / 文件改动。"
)
SAFEGUARDS_RESUME_NUDGE_WRITE = (
    "继续。上一轮消息被模型 safeguards 误拦截，已自动切换模型接管本会话。"
    "本轮涉及写操作 / 外部接口调用：请先核实上一轮最后一步是否已经生效"
    "（查库 / 查接口返回 / 看已有记录），已经生效的绝对不要重复执行，"
    "只补做剩下的步骤，然后给出最终回复。"
)


# ── 上游内容安全拦截（Codex / OpenAI）─────────────────────────
# "This content was flagged for possible cybersecurity risk. If this seems wrong, try
# rephrasing your request…"：被拦的内容留在会话里，接着同一个会话问别的照样被拦，所以
# 不能照常提示「发『继续』即可」。线上依据（套利群 larkgpt）：12-20 21:27 被拦的会话，
# 23:04 用户在同一话题问了句别的，resume 这个会话 70 秒后又被拦；12-21 01:17 被拦后
# 用户发 /new，新会话在同一话题连跑 4 轮都正常。
# （Claude 的 safeguards 拦截是另一条路：自动换模型续跑，见上。）
_UPSTREAM_CONTENT_FLAG_MARKERS = ("content was flagged", "flagged for possible")
UPSTREAM_CONTENT_FLAG_HINT = (
    "🚧 这是上游模型的内容安全拦截，不是 bot 故障。被拦的内容还留在这个会话里，"
    "直接发『继续』或接着问多半还会被拦：发 `/new` 开新会话再问，或换个说法，"
    "或交给别的 bot 接手。"
)

# Claude 自己的 safeguards（内容安全）拦截，而且已经自动换过一次模型（降级 fallback）
# 仍被拦：和上游内容拦截同理，被拦的消息还在会话里，发『继续』会用同一会话 + 同一模型
# 重发、几乎必然再次被拦。所以失败卡绝不能给「发继续即可接着跑」的误导提示（线上实例：
# 12-24 套利/sigma 漏洞分析那条，fable→opus 两个模型都拦，卡片却提示发『继续』）。
SAFEGUARDS_FINAL_HINT = (
    "🛡 这是模型 safeguards（内容安全）拦截，不是 bot 故障：已自动换过一次模型，仍被拦。"
    "发『继续』会在同一会话里重发、多半再次被拦——换个说法重新提问、发 `/new` 开新会话，"
    "或把这件事交给非 Claude 的 bot 接手。"
)


def is_upstream_content_flag(exc: BaseException | None) -> bool:
    text = str(exc or "").lower()
    return any(marker in text for marker in _UPSTREAM_CONTENT_FLAG_MARKERS)


# ── Claude Max 用量墙：一次性紧急切账户 + resume 续跑 + 配额恢复自动唤醒 ──
# 线上 7 天里 15 轮直接 ❌ 在用量墙上、用户手点 13 次切账户。这里把三件事自动化：
#   1) 撞墙 → account_switcher.emergency_switch_on_limit() 切到有余量的 saved 账户，
#      resume 崩溃前的 session 接着跑（不受 ACCOUNT_AUTO_SWITCH 影响，单独开关
#      ACCOUNT_SWITCH_ON_LIMIT，默认开）；
#   2) 没有可切的账户 → 在话题里排一个 wake_me_in 到配额重置时刻，醒来自动『继续』
#      （CC_LARK_WAKE_ON_LIMIT，默认开；只在话题群里可用）。
_RATE_LIMIT_MARKERS = (
    "用量已达上限",
    "hit your session limit",
    "hit your weekly limit",
    "hit your limit",
    "usage limit reached",
)
# ── 凭证失效（token 被另一台机器刷新顶掉 / 被吊销）→ 复用同一套紧急切账户 ──
# 本机 Mac 与财务机 spx-pay 共用同一批订阅号，OAuth 是 rolling refresh token：
# 谁刷新，对方手上那份当场作废，之后 refresh 报 400 "Refresh token not found or
# invalid"、请求报 401。这类 auth 死法**不带任何用量墙文案**，所以原来完全不触发
# 切换、一轮直接 ❌（2026-09-09 财务机真炸过一次）。开关 ACCOUNT_SWITCH_ON_AUTH_FAIL。
_AUTH_FAIL_MARKERS = (
    "refresh token not found or invalid",
    "oauth token revoked",
    "invalid bearer token",
    "authentication_error",
    "authentication failed",
    "invalid api key",
    "invalid_api_key",
    "please run /login",
)
# 凭证被 env 钉死时（setup-token CLAUDE_CODE_OAUTH_TOKEN / 三方中转 ANTHROPIC_*），
# 它优先级高于 ~/.claude 的凭证 —— 账户池被架空，切了也白切，直接别切。
_ACCOUNT_POOL_PINNING_ENVS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")
LIMIT_RESUME_NUDGE = (
    "继续。上一轮因 Claude Max 用量墙中断，已自动切换账户接管本会话；"
    "请基于已经完成的工作继续任务并给出最终回复，"
    "不要重复执行上一轮已经做过的写操作 / 命令 / 文件改动。"
)
LIMIT_RESUME_NUDGE_WRITE = (
    "继续。上一轮因 Claude Max 用量墙中断，已自动切换账户接管本会话。"
    "本轮涉及写操作 / 外部接口调用：请先核实上一轮最后一步是否已经生效"
    "（查库 / 查接口返回 / 看已有记录），已经生效的绝对不要重复执行，"
    "只补做剩下的步骤，然后给出最终回复。"
)
AUTH_RESUME_NUDGE = (
    "继续。上一轮因当前账户凭证失效中断，已自动切换到另一个账户接管本会话；"
    "请基于已经完成的工作继续任务并给出最终回复，"
    "不要重复执行上一轮已经做过的写操作 / 命令 / 文件改动。"
)
AUTH_RESUME_NUDGE_WRITE = (
    "继续。上一轮因当前账户凭证失效中断，已自动切换到另一个账户接管本会话。"
    "本轮涉及写操作 / 外部接口调用：请先核实上一轮最后一步是否已经生效"
    "（查库 / 查接口返回 / 看已有记录），已经生效的绝对不要重复执行，"
    "只补做剩下的步骤，然后给出最终回复。"
)
_RESET_TEXT_RE = re.compile(
    r"resets?\s+(?:([A-Z][a-z]{2})\s+(\d{1,2}),?\s+)?(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)"
    r"(?:\s*\(?\s*(UTC|GMT)\s*\)?)?",
    re.IGNORECASE,
)


def is_rate_limit_error(exc: BaseException | None) -> bool:
    if exc is None:
        return False
    low = str(exc).lower()
    return any(m.lower() in low for m in _RATE_LIMIT_MARKERS)


def is_auth_failure_error(exc: BaseException | None) -> bool:
    """错误是否为「当前账户凭证已失效」（换个账户就能继续，跟额度无关）。"""
    if exc is None:
        return False
    low = str(exc).lower()
    return any(m in low for m in _AUTH_FAIL_MARKERS)


def account_pool_pinned(bot=None) -> bool:
    """凭证是否被 env / profile 的 claude_env_file 钉死（钉死则账户池不生效）。"""
    if any((os.environ.get(k) or "").strip() for k in _ACCOUNT_POOL_PINNING_ENVS):
        return True
    return bool((getattr(getattr(bot, "profile", None), "claude_env_file", "") or "").strip())


def env_token_pool_switchable() -> bool:
    """登记了 ≥2 个 env token：凭证钉死也能在它们之间切（见 account_switcher）。"""
    try:
        from account_switcher import env_token_names

        return len(env_token_names()) > 1
    except Exception:
        return False


def limit_detail(exc: BaseException) -> str:
    """把「Claude Max 用量已达上限：You've hit your session limit · resets 12:20pm」
    里冒号后的那截抠出来给用户看。"""
    text = str(exc)
    if "：" in text:
        text = text.split("：", 1)[1]
    return text.strip()[:160]


def _parse_reset_minutes(text: str, now: float | None = None) -> int | None:
    """从 Anthropic 的限流文案里解析 "resets 12:20pm" / "resets 11pm" /
    "resets Sep 5 at 3pm" / "resets 5:50am (UTC)" → 距现在多少分钟
    （带 (UTC)/(GMT) 后缀按 UTC，否则按 Asia/Shanghai，与文案一致）。
    解析不出来或超过 24h（wake 上限）返回 None。"""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    m = _RESET_TEXT_RE.search(text or "")
    if not m:
        return None
    mon, day, hh, mm, ampm, tzname = m.groups()
    # 文案大多是本地时区（"resets 12:20pm"），但撞 session limit 时 Anthropic 会给
    # "resets 5:50am (UTC)" —— 按北京解释会把唤醒排晚十几个小时。
    tz = ZoneInfo("UTC") if (tzname or "").upper() in ("UTC", "GMT") else ZoneInfo("Asia/Shanghai")
    now_dt = datetime.fromtimestamp(now if now is not None else time.time(), tz)
    hour = int(hh) % 12 + (12 if ampm.lower() == "pm" else 0)
    minute = int(mm or 0)
    try:
        target = now_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if mon and day:
            month = datetime.strptime(mon, "%b").month
            target = target.replace(month=month, day=int(day))
            if target < now_dt - timedelta(days=1):
                target = target.replace(year=target.year + 1)
        elif target <= now_dt:
            target += timedelta(days=1)
    except ValueError:
        return None
    return _minutes_until(target.timestamp(), now_dt.timestamp())


def _minutes_until(epoch: float | None, now: float | None = None) -> int | None:
    """epoch → 距现在的分钟数（向上取整 +2 分钟余量），落在 wake_me_in 的 1..1440 内；
    过去 / 超 24h 返回 None。"""
    if not epoch:
        return None
    now = now if now is not None else time.time()
    delta = float(epoch) - now
    if delta > 1440 * 60:
        return None
    minutes = int(delta // 60) + 2
    return max(1, min(1440, minutes))


# 一轮任务里撞用量墙最多切几次号。撞墙的号会记下来不再当候选（limit_walled），
# 所以不会来回切；多给几次是因为「池里已经是别的号、直接续跑」也算一次，那个号也可能没额度。
LIMIT_SWITCH_MAX = 3


def emergency_account_switch(run_account: str = "", exclude: tuple = (), tier: str = "") -> dict:
    """同步、走网络（probe 所有账户）；调用方丢到 to_thread 里跑。
    run_account = 撞墙那次 spawn 实际用的号（runner 挂在 exc.cc_account 上），
    exclude = 本轮之前撞过墙的号，
    tier = 撞墙那轮的档位（runner 挂在 exc.cc_tier 上）：token 池分了 Fable / Opus 等两档，
    只切撞墙的那一档。

    notify=False：切号通报统一由 dispatcher 私聊 owner 发（notify_owner_account_switch），
    这里再发会和它重复。"""
    from account_switcher import TIER_MAIN, emergency_switch_on_limit

    return emergency_switch_on_limit(notify=False, run_account=run_account, exclude=exclude, tier=tier or TIER_MAIN)


# ── 切号通报：私聊 owner 一条，不在每个话题里各发一条（yixin 2026-12-09）──
# 一次撞墙往往同时卡住好几个在跑的任务（12-09 12:22 M2→温泉 一次切号，5 个话题各收到一条
# 「🔁 账户 M2 撞到 Claude Max…」）。现在话题里只在运行卡片上闪一下状态，通报改成私聊
# owner（QUOTA_NOTIFY_PROFILE / QUOTA_NOTIFY_OPEN_ID，和用量通报同一个收件人），
# 同一次切号（原因 + 撞墙的号 + 切到的号）在窗口内只发一条。
_SWITCH_NOTIFY_SENT: dict[str, float] = {}
_SWITCH_NOTIFY_TTL_SEC = 3 * 3600


def _owner_notify_target(bot: BotInstance) -> tuple[BotInstance | None, str]:
    """切号私聊发给谁、用哪个 bot 发。open_id 按 app 隔离，所以 bot 和 open_id 必须配套：
    配了 QUOTA_NOTIFY_PROFILE 就只用那个 bot（没加载就不发）；没配就用本轮的 bot。"""
    prof = (os.getenv("QUOTA_NOTIFY_PROFILE") or "").strip()
    if prof:
        target = shared.bots.get(prof) or (bot if bot.profile.name == prof else None)
    else:
        target = bot
    if target is None:
        return None, ""
    oid = (os.getenv("QUOTA_NOTIFY_OPEN_ID") or "").strip()
    if not oid:
        # 同 main.py 的用量通报：没钉收件人就退回管理员，再退回白名单里排第一的（sorted 保证确定性）
        prof_ids = getattr(target.profile, "admin_open_ids", None) or getattr(target.profile, "allowed_open_ids", None)
        oid = next(iter(sorted(prof_ids or ())), "")
    return target, oid


async def notify_owner_account_switch(bot: BotInstance, key: str, text: str) -> bool:
    """同一 key 在 _SWITCH_NOTIFY_TTL_SEC 内只私聊一次；返回这次是否真发了。"""
    now = time.time()
    for k, ts in list(_SWITCH_NOTIFY_SENT.items()):
        if now - ts > _SWITCH_NOTIFY_TTL_SEC:
            _SWITCH_NOTIFY_SENT.pop(k, None)
    if key in _SWITCH_NOTIFY_SENT:
        return False
    target, oid = _owner_notify_target(bot)
    if target is None or not oid:
        log(bot.profile.name, "limit", "warn", f"切号通报没有收件人，只写日志：{text}")
        return False
    _SWITCH_NOTIFY_SENT[key] = now
    try:
        await target.feishu.send_text_to_user(oid, text)
        return True
    except Exception as e:
        _SWITCH_NOTIFY_SENT.pop(key, None)  # 没发出去，下一个撞墙的任务再试
        log(bot.profile.name, "limit", "warn", f"切号通报私聊失败: {type(e).__name__}: {e}")
        return False


async def schedule_limit_wake(
    bot: BotInstance,
    raw_chat_id: str,
    thread_id: str,
    anchor: str,
    user_id: str,
    exc: BaseException,
    limit_info: dict,
    original_text: str,
) -> str:
    """撞墙且没切成账户时：在本话题排一个到配额重置时刻的自动唤醒。
    返回写进错误卡片的一行说明；排不了（私聊 / 解析不出重置时间 / 关闭）返回空串。"""
    if not (thread_id and shared.env_flag("CC_LARK_WAKE_ON_LIMIT")):
        return ""
    minutes = _minutes_until(limit_info.get("current_reset_epoch")) if limit_info else None
    if minutes is None:
        minutes = _parse_reset_minutes(str(exc))
    if minutes is None:
        return ""
    head = (original_text or "").strip().replace("\n", " ")[:300]
    note = (
        f"上一轮任务因 Claude Max 用量墙中断（{limit_detail(exc)}），现在配额应已恢复。"
        "请续跑上一轮：上下文已保留在本话题 session 里，先看本话题最近的用户消息和卡片里的进度，"
        "已经生效的写操作不要重复，把剩下的做完并给出最终回复。"
        f"原始任务开头：{head}"
    )
    try:
        from scheduler import schedule_wake

        res = schedule_wake(
            profile=bot.profile.name,
            chat_id=raw_chat_id,
            thread_id=thread_id,
            anchor_message_id=anchor or thread_id,
            user_id=user_id,
            minutes=minutes,
            note=note,
        )
    except Exception as e:
        log(bot.profile.name, "limit", "warn", f"排配额恢复唤醒失败: {type(e).__name__}: {e}")
        return ""
    if not res.get("ok"):
        log(bot.profile.name, "limit", "warn", f"排配额恢复唤醒被拒: {res.get('error')}")
        return ""
    log(
        bot.profile.name,
        "limit",
        "info",
        f"已排配额恢复唤醒 +{minutes}min → {res.get('fire_at_local')} thread={thread_id[:12]}...",
    )
    return f"⏰ 已排定 {res.get('fire_at_local')} 配额恢复后自动续跑本话题，无需手动唤醒。"


async def schedule_failed_wake_retry(
    bot: BotInstance,
    raw_chat_id: str,
    thread_id: str,
    anchor: str,
    user_id: str,
    exc: BaseException | None,
    wake_prompt: str,
    *,
    write_op: bool,
    has_session: bool,
) -> str:
    """自动唤醒那一轮没跑成：隔几分钟把同一条待办再排一次（CC_LARK_WAKE_RETRY，默认开）。

    唤醒轮没有人在看，靠它接力的巡检一轮失败整条链就断（2026-12-25 SGB 值班巡检停了
    两小时才被发现）。返回写进错误卡片的一行说明；不排返回空串。补跑次数用完时私聊 owner。
    """
    if not (thread_id and shared.env_flag("CC_LARK_WAKE_RETRY")):
        return ""
    # 内容被拦截：原样再来一遍还是被拦
    if is_upstream_content_flag(exc) or is_safeguards_error_text(str(exc or "")):
        return ""
    # 涉及写操作又没有会话可接：补跑等于从头重做，可能重复写
    if write_op and not has_session:
        log(bot.profile.name, "wake", "warn", "唤醒轮失败但涉及写操作且无会话可接，不自动补跑")
        return ""
    why = tool_trace.short_arg(run_text.format_run_error(exc), 160)
    try:
        from scheduler import parse_wake_prompt, schedule_wake_retry

        res = schedule_wake_retry(
            profile=bot.profile.name,
            chat_id=raw_chat_id,
            thread_id=thread_id,
            anchor_message_id=anchor or thread_id,
            user_id=user_id,
            prompt=wake_prompt,
            why=why,
        )
    except Exception as e:
        log(bot.profile.name, "wake", "warn", f"排唤醒补跑失败: {type(e).__name__}: {e}")
        return ""
    if res.get("ok"):
        log(
            bot.profile.name,
            "wake",
            "warn",
            f"唤醒轮没跑成，已排第 {res.get('attempt')} 次补跑 +{res.get('minutes')}min → "
            f"{res.get('fire_at_local')} thread={thread_id[:12]}...",
        )
        return f"⏰ 已排定 {res.get('fire_at_local')} 自动补跑这次唤醒（第 {res.get('attempt')} 次），无需手动唤醒。"
    if not res.get("gave_up"):
        log(bot.profile.name, "wake", "info", f"唤醒轮没跑成，不补跑：{res.get('error')}")
        return ""
    log(bot.profile.name, "wake", "warn", f"唤醒轮{res.get('error')}仍没跑成，不再重排 thread={thread_id[:12]}...")
    note = ((parse_wake_prompt(wake_prompt) or {}).get("note") or "").replace("\n", " ")
    await notify_owner_account_switch(
        bot,
        f"wake-gave-up:{raw_chat_id}:{thread_id}",
        f"⏰ 有一条自动唤醒{res.get('error')}仍没跑成，接力已中断，需要人来续（到那个话题发『继续』）。\n"
        f"原因：{why}\n待办开头：{tool_trace.short_arg(note, 120)}",
    )
    return f"⏰ 这次唤醒{res.get('error')}仍没跑成，不再自动重排；靠它接力的任务到此中断，发『继续』可手动接上。"


# ── codex：模型不被当前账户支持（间歇性 400）→ 换 fallback 模型重发 ──
# 实测 gpt-5.6-sol 在 ChatGPT 账户下大多数时候能跑，但会间歇性回
# "The 'gpt-5.6-sol' model is not supported when using Codex with a ChatGPT account."
# 请求在第一步就被拒、什么都没做，原样换个模型重发即可。默认不粘住（下一轮仍用
# 原模型试）；CODEX_MODEL_FALLBACK 可改 fallback，空串 = 关掉。
_CODEX_UNSUPPORTED_MARKERS = ("model is not supported", "model' is not supported", "not supported when using codex")
_CODEX_FALLBACK_MODEL_DEFAULT = "gpt-5.5"


def is_codex_model_unsupported(exc: BaseException | None) -> bool:
    if exc is None:
        return False
    low = str(exc).lower()
    return any(m in low for m in _CODEX_UNSUPPORTED_MARKERS)


def codex_fallback_model() -> str:
    raw = os.environ.get("CODEX_MODEL_FALLBACK")
    if raw is None:
        return _CODEX_FALLBACK_MODEL_DEFAULT
    return normalize_model(raw.strip()) or raw.strip()


# ── codex：撞 ChatGPT 周额度墙 → 换一个已存的 codex 号续跑（对齐 Claude 那套）──
# 号存在 ~/.codex/accounts/（codex_account_switcher），本机所有 codex bot 共用一份 auth.json。
# 只有一个已存号 / 其他号也满了 → 什么都不做，照旧报错。开关 CODEX_ACCOUNT_SWITCH_ON_LIMIT。
CODEX_LIMIT_RESUME_NUDGE = (
    "继续。上一轮因 ChatGPT 额度用完中断，已自动切换 codex 账号接管本会话；"
    "请基于已经完成的工作继续任务并给出最终回复，"
    "不要重复执行上一轮已经做过的写操作 / 命令 / 文件改动。"
)
CODEX_LIMIT_RESUME_NUDGE_WRITE = (
    "继续。上一轮因 ChatGPT 额度用完中断，已自动切换 codex 账号接管本会话。"
    "本轮涉及写操作 / 外部接口调用：请先核实上一轮最后一步是否已经生效"
    "（查库 / 查接口返回 / 看已有记录），已经生效的绝对不要重复执行，"
    "只补做剩下的步骤，然后给出最终回复。"
)


def is_codex_usage_limit(exc: BaseException | None) -> bool:
    if exc is None:
        return False
    from codex_account_switcher import is_usage_limit_error

    return is_usage_limit_error(str(exc))


def codex_emergency_switch(run_account: str = "", exclude: tuple = ()) -> dict:
    """同步、走网络（查各号额度）；调用方丢到 to_thread 里跑。"""
    from codex_account_switcher import emergency_switch_on_limit

    return emergency_switch_on_limit(run_account=run_account, exclude=exclude)
