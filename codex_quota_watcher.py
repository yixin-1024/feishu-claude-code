"""
Codex 用量监控：后台每 30 min 拉一次 Codex 额度快照，窗口重置了、或者快用完了，就主动通报。

背景：Codex Pro 现在只有一个 7 天固定窗口（没有 5h 窗口了），到 `resets_at` 时刻
整段回血。用户常年顶到 100% 被限流，最关心的就是"什么时候能接着用"。所以这个
watcher 先做的是：检测到某个窗口的 used_percent 确实从高位回落（并结合
resets_at 跳变辅助判断）时，给 owner 发一条 Lark 私信提醒可以继续用了。

2027-01-01 加「快用完」提醒：用量到 80% / 95% 而且照这个窗口到现在的平均速度撑不到
重置，各私信一次（一个窗口最多两条），写明大约多久后用完、有没有备用号可切。起因是
一个 codex bot 的用量几天里翻了五倍，两天用掉一周额度的 86%，离重置还有 5 天，而撞墙
之前没有任何东西会告诉 owner。撑得到重置的不提醒；`CODEX_QUOTA_WARN=0` 关掉。

reset 判据必须能看到真实额度恢复：
- used_percent 从高位显著回落；或
- resets_at 向后跳一段，同时 used_percent 已从高位回落到可用区间。

不能只凭 resets_at 向后跳就通报：Codex 有时会调整该时间戳，即使用量仍在上升。
state 的读改写由文件锁保护，避免滚动部署或残留双进程对同一次重置重复通报。

首次启动只静默落地当前水位，不通报（避免重启 bot 就刷一条）。
state 持久化到 ~/.feishu-claude/codex_quota_state.json。

接口：start_watcher_thread(send_fn, interval) 起后台线程；send_fn(text) 同步签名，
实现者负责把消息投到 bot_loop 上发出去（见 runtime.start_codex_quota_watcher）。
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager

import codex_account_switcher
import codex_quota
import quota_format

# 默认 poll 间隔：30 分钟
DEFAULT_INTERVAL_SEC = 1800

# used_percent 回落这么多（百分点）视为窗口重置的兜底信号
_RESET_DROP = 20.0
# 且回落前至少到过这个水位，避免小波动误报
_RESET_MIN_PREV = 50.0
# resets_at 跳变时，当前用量还必须回到这个可用区间
_RESET_AVAILABLE_MAX = 50.0
# resets_at 向后跳超过这么多秒 = 窗口滚到下一段（忽略 1~2s 的微漂移）
_RESET_ADVANCE_SEC = 3600

# 「快用完」提醒：到这些水位各提醒一次（每个窗口），前提是照现在的速度撑不到重置
_WARN_LEVELS = (80.0, 95.0)
# 预计用完的时刻比重置早不到这么多秒就不提醒（只差一两个小时，不值得打扰）
_WARN_MIN_SHORTFALL_SEC = 2 * 3600
_FALSY = ("0", "false", "no", "off")

_STATE_DIR = os.path.expanduser("~/.feishu-claude")
_STATE_FILE = os.path.join(_STATE_DIR, "codex_quota_state.json")
_STATE_LOCK_FILE = os.path.join(_STATE_DIR, "codex_quota_state.lock")


@contextmanager
def _state_lock():
    """跨线程/进程串行化 state 的读改写，防止同一重置被重复通报。"""
    os.makedirs(_STATE_DIR, exist_ok=True)
    with open(_STATE_LOCK_FILE, "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _load_state() -> dict:
    if not os.path.isfile(_STATE_FILE):
        return {}
    try:
        with open(_STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(state: dict) -> None:
    try:
        os.makedirs(_STATE_DIR, exist_ok=True)
        tmp = _STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
        os.replace(tmp, _STATE_FILE)
    except Exception as e:
        print(f"[codex_quota_watcher] save state 失败: {e}", flush=True)


def _detect_reset(prev_used: float | None, cur_used: float, prev_resets: int | None, cur_resets: int | None) -> bool:
    """判定窗口是否重置。prev 缺失（冷启动）一律不算重置。"""
    if prev_used is None:
        return False
    advanced = bool(prev_resets and cur_resets and (cur_resets - prev_resets) > _RESET_ADVANCE_SEC)
    dropped = prev_used >= _RESET_MIN_PREV and (prev_used - cur_used) >= _RESET_DROP
    advanced_with_recovery = bool(
        advanced and prev_used >= _RESET_MIN_PREV and cur_used < prev_used and cur_used <= _RESET_AVAILABLE_MAX
    )
    return dropped or advanced_with_recovery


def warn_enabled() -> bool:
    """.env 里 CODEX_QUOTA_WARN=0 关掉「快用完」提醒，重置通报不受影响。

    每次现读 os.environ；.env 热重读（bot_config._LIVE_ENV_MODEL_KEYS）会把改动同步进来，不用重启。
    """
    return (os.getenv("CODEX_QUOTA_WARN") or "1").strip().lower() not in _FALSY


def _warn_level(used: float) -> float:
    """used 落在哪一档提醒水位；最低一档都没到 = 0。"""
    return max((lv for lv in _WARN_LEVELS if used >= lv), default=0.0)


def _runs_out_in(used: float, resets: int | None, window_mins, now: float) -> float | None:
    """照这个窗口到现在的平均速度，还要多少秒用完。缺重置时刻 / 窗口时长就算不出来，返回 None。"""
    if not resets or not window_mins:
        return None
    if used >= 100:
        return 0.0
    elapsed = now - (resets - float(window_mins) * 60)
    if elapsed <= 0 or used <= 0:
        return None
    return (100.0 - used) * elapsed / used


def _fmt_span(secs: float) -> str:
    """秒数 → 「7 小时」/「4 天 18 小时」/「40 分钟」。"""
    secs = max(0, int(secs))
    days, hours, minutes = secs // 86400, secs % 86400 // 3600, secs % 3600 // 60
    if days:
        return f"{days} 天 {hours} 小时" if hours else f"{days} 天"
    if hours:
        return f"{hours} 小时"
    return f"{minutes} 分钟"


def _spare_line() -> str:
    """撞墙以后怎么办：有备用号就说会自动切，没有就说要等到重置。"""
    spare = codex_account_switcher.spare_accounts()
    if spare:
        return f"用完后会自动切到备用号（另存了 {len(spare)} 个）。"
    return "没有能切的备用号：用完后本机的 Codex bot 都要等到重置。"


def _warn_block(window: dict, used: float, resets: int | None, now: float) -> str | None:
    """这个窗口要不要发「快用完」提醒；要发就返回那一段文字，不发返回 None。"""
    eta = _runs_out_in(used, resets, window.get("windowDurationMins"), now)
    if eta is not None and resets - now - eta < _WARN_MIN_SHORTFALL_SEC:
        return None  # 撑得到重置（或只差一点）
    label = codex_quota.codex_window_label(window.get("windowDurationMins"))
    block = f"**{label}窗口**：已用 {used:.0f}%"
    if resets:
        block += f"，下次重置 {quota_format.fmt_codex_reset_ts(resets)}"
    if eta is None:
        return block
    if eta <= 0:
        return block + f"\n已经用完，离重置还有 {_fmt_span(resets - now)}。"
    return block + (
        f"\n照这个窗口到现在的平均速度，约 {_fmt_span(eta)}后用完，比重置早 {_fmt_span(resets - now - eta)}。"
    )


def _current_account_key() -> str:
    """当前 ~/.codex/auth.json 是哪个号（account_id + email 的短哈希，不落明文）。"""
    try:
        acc, mail = codex_account_switcher.blob_identity(codex_account_switcher.current_blob())
    except Exception:
        return ""
    if not acc:
        return ""
    return hashlib.sha256(f"{acc}|{mail}".encode()).hexdigest()[:16]


def _process_snapshot(rate_limits: dict, send_fn: Callable[[str], None]) -> None:
    """比对一份额度快照和 state：检测到重置、或者快用完了，就 send_fn。poll 和运行中推送共用。"""
    reset_blocks: list[str] = []
    warn_blocks: list[str] = []
    now = time.time()
    account = _current_account_key()
    # 只串行化本地 state 的读改写，避免慢请求长期占锁。
    with _state_lock():
        state = _load_state()
        # 切过 codex 账号（/switch 或撞墙自动切）：新号的水位和旧号没有可比性，
        # 静默换基线，别把「换了个额度低的号」当成「额度重置」来通报。
        if account and state.get("account") and state.get("account") != account:
            state = {}
        if account:
            state["account"] = account

        for key in ("primary", "secondary"):
            window = rate_limits.get(key) or {}
            used = window.get("usedPercent")
            if used is None:
                continue
            used = float(used)
            resets = window.get("resetsAt")
            resets = int(resets) if resets else None

            win_state = state.get(key) or {}
            prev_used = win_state.get("used")
            prev_resets = win_state.get("resets")

            warned = float(win_state.get("warned") or 0)
            if _detect_reset(prev_used, used, prev_resets, resets):
                label = codex_quota.codex_window_label(window.get("windowDurationMins"))
                prev_txt = f"（之前 {prev_used:.0f}%）" if prev_used is not None else ""
                block = f"**{label}窗口**：当前 {used:.1f}%{prev_txt}"
                if resets:
                    block += f"\n  下次重置：{quota_format.fmt_codex_reset_ts(resets)}"
                reset_blocks.append(block)
                warned = 0.0

            # 快用完：每一档只提醒一次。没有上一份水位（冷启动 / 刚换号）只记档位不提醒，
            # 和重置通报一个规矩；撑得到重置的先不记，之后速度上来了还能在同一档补提醒。
            level = _warn_level(used)
            if level < warned:
                warned = level  # 水位回落（没被认成重置的回血）：下次再涨上来要重新提醒
            elif level > warned:
                if prev_used is None:
                    warned = level
                elif warn_enabled():
                    block = _warn_block(window, used, resets, now)
                    if block:
                        warn_blocks.append(block)
                        warned = level

            state[key] = {"used": used, "resets": resets, "warned": warned}

        # 必须在释放锁前持久化；下一条并发 poll 才能看到本次已处理的快照。
        _save_state(state)

    msgs = []
    if reset_blocks:
        msgs.append("♻️ **Codex 额度已重置**\n\n" + "\n".join(reset_blocks) + "\n\n可以继续用 Codex 了 🎉")
        print(f"[codex_quota_watcher] 重置通报：{' / '.join(b.splitlines()[0] for b in reset_blocks)}", flush=True)
    if warn_blocks:
        msgs.append("⚠️ **Codex 额度快用完了**\n\n" + "\n".join(warn_blocks) + "\n" + _spare_line())
        print(f"[codex_quota_watcher] 快用完提醒：{' / '.join(b.splitlines()[0] for b in warn_blocks)}", flush=True)
    for msg in msgs:
        try:
            send_fn(msg)
        except Exception as e:
            print(f"[codex_quota_watcher] send_fn 失败: {e}", flush=True)


def poll_once(send_fn: Callable[[str], None]) -> None:
    """跑一次：拉 codex 额度 → 比对 state → 重置了 / 快用完了就 send_fn。"""
    rate_limits = codex_quota.get_codex_rate_limits()
    if not rate_limits:
        # 拉取失败（codex 未登录 / app-server 起不来）——跳过这轮，不改 state
        print("[codex_quota_watcher] 额度获取失败，跳过本轮", flush=True)
        return
    # RPC 在锁外；_process_snapshot 只锁本地 state。
    _process_snapshot(rate_limits, send_fn)


def start_watcher_thread(send_fn: Callable[[str], None], interval: int = DEFAULT_INTERVAL_SEC) -> threading.Thread:
    """起后台线程定期 poll。send_fn 同步签名，内部自己 schedule 到 bot_loop。

    同时登记到 codex_quota：运行中推送来的快照也当场比对一次，不用干等下一轮 poll。
    """
    codex_quota.on_pushed(lambda record: _process_snapshot(record, send_fn))

    def _loop():
        # 首轮延迟，等 bot 完全起来 + 错开 Claude quota_watcher
        time.sleep(45)
        while True:
            try:
                poll_once(send_fn)
            except Exception as e:
                print(f"[codex_quota_watcher] 异常: {e}", flush=True)
            time.sleep(interval)

    t = threading.Thread(target=_loop, daemon=True, name="codex-quota-watcher")
    t.start()
    print(f"[codex_quota_watcher] 已启动，每 {interval}s 查一次 Codex 额度（重置、快用完都通报）", flush=True)
    return t
