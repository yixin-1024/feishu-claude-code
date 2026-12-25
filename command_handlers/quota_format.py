"""额度怎么写成字：剩余百分比、进度条、重置时刻（Claude / codex / agy 共用）。"""

import time
from datetime import datetime


def fmt_pct_bar(val) -> str:
    if val is None:
        return "未知"
    pct = float(val) * 100
    bar_len = 20
    filled = round(pct / 100 * bar_len)
    bar = "█" * filled + "░" * (bar_len - filled)
    return f"{bar} {pct:.1f}%"


# /usage 卡片主要在手机上看，一行大约只放得下 17 个汉字：每个额度只占一行，
# 写「剩多少」而不是「用了多少」，不再画进度条（20 格的条自己就占满一行）。
# 周额度就叫「剩余」，不写「7天窗口」；Ultra（原 Max 20x）2026-10-31 起陆续取消
# 5 小时限额，没有这个窗口的号就不显示那一行（还有的号才多一行「5 小时剩余」）。

# 只有真撞墙才标出来；allowed / allowed_warning 看剩余百分比就够了
QUOTA_BLOCKED_STATUSES = ("rejected", "blocked")


def fmt_left_pct(used) -> str:
    """已用比例（0~1）→ 剩余百分比；没用完但剩不到 1% 写 `<1%`，免得看着像 0%。"""
    if used is None:
        return "未知"
    left = max(0.0, 1.0 - float(used)) * 100
    if 0 < left < 1:
        return "<1%"
    return f"{left:.0f}%"


def fmt_reset_when(ts) -> str:
    """重置时刻的口语短串：今天/明天/后天 HH:MM，再远写 MM/DD HH:MM。"""
    try:
        dt = datetime.fromtimestamp(int(ts))
    except Exception:
        return str(ts)
    day = {0: "今天", 1: "明天", 2: "后天"}.get((dt.date() - datetime.now().date()).days)
    return f"{day or dt.strftime('%m/%d')} {dt.strftime('%H:%M')}"


def _fmt_reset_in(ts) -> str:
    """距重置还有多久：`1天5小时后` / `6小时59分后` / `12分钟后`；已过 / 读不出来返回空串。"""
    try:
        secs = int(ts) - int(time.time())
    except Exception:
        return ""
    if secs <= 0:
        return ""
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days:
        return f"{days}天{hours}小时后"
    if hours:
        return f"{hours}小时{mins}分后"
    return f"{max(mins, 1)}分钟后"


def fmt_reset(ts, countdown: bool = False) -> str:
    """`明天 18:00 重置`；countdown=True 时后面再跟 ` (1天5小时后)`（/all 用）。"""
    text = f"{fmt_reset_when(ts)} 重置"
    left = _fmt_reset_in(ts) if countdown else ""
    return f"{text} ({left})" if left else text


def fmt_codex_reset_ts(ts) -> str:
    """codex resets_at（unix 秒）→ '07/26 23:01（6天3h 后）'。窗口常跨天，故带天。"""
    if not ts:
        return "未知"
    try:
        dt = datetime.fromtimestamp(int(ts))
        diff = (dt - datetime.now()).total_seconds()
        if diff <= 0:
            return f"{dt.strftime('%m/%d %H:%M')}（已重置）"
        days = int(diff // 86400)
        hours = int((diff % 86400) // 3600)
        minutes = int((diff % 3600) // 60)
        if days:
            rel = f"{days}天{hours}h 后"
        elif hours:
            rel = f"{hours}h{minutes}m 后"
        else:
            rel = f"{minutes}m 后"
        return f"{dt.strftime('%m/%d %H:%M')}（{rel}）"
    except Exception:
        return str(ts)
