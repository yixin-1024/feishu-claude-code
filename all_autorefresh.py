"""/all 卡自动刷新：私聊里最后一条 /all 的回复卡，隔几分钟原地重跑一遍。

用户 2026-12-06 要的：「我和运营的最后一条 /all 的回复改成每 3 分钟自动刷新一次，
只定时刷新我和运营的最后一条 /all 即可」。所以范围收得很窄：

- 只跟 .env 里点了名的人：`<PREFIX>_ALL_AUTO_REFRESH_OPEN_IDS=ou_a,ou_b`
  （没配 = 这个 profile 不开）；
- 只跟私聊，群里的 /all 不跟；
- 每人只跟最后一条：再发一次 /all，旧卡就停在原地不再刷。

间隔 `ALL_AUTO_REFRESH_SEC`（默认 180，0 = 关）。跟的是哪张卡落盘在
`~/.feishu-claude/all_autorefresh.json`，重启后接着刷。Lark 只让改 14 天内发的消息，
过期或连续失败太多轮就不再跟，重新发一次 /all 即可。

本模块只管「跟哪张卡、什么时候该刷」；真正重跑 /all、改卡片的是
`card_actions.refresh_all_card`（main.py 启动时传进来，避免循环 import）。
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from collections.abc import Awaitable, Callable, Iterable

from bot_config import _profile_env_prefix
from log_util import log

DEFAULT_INTERVAL_SEC = 180
MIN_INTERVAL_SEC = 30
# Lark 只让改 14 天内发的消息；留一小时余量，别卡着边去撞。
MAX_AGE_SEC = 14 * 86400 - 3600
# 连续失败这么多轮就不再跟（默认间隔下 = 1 小时）。每轮失败只多花几次额度探测，
# 所以放得宽：Lark 抖一阵子不至于把卡丢掉。
MAX_FAILS = 20
_TICK_SEC = 15

RefreshFn = Callable[[object, str, str], Awaitable[None]]

_lock = threading.Lock()
_last: dict[str, float] = {}  # message_id → 上次发出 / 尝试刷新的时间
_fails: dict[str, int] = {}  # message_id → 连续失败轮数


def interval_sec() -> int:
    """刷新间隔（秒）。0 = 整个功能关掉。"""
    raw = (os.getenv("ALL_AUTO_REFRESH_SEC") or "").strip()
    if not raw:
        return DEFAULT_INTERVAL_SEC
    try:
        n = int(float(raw))
    except ValueError:
        return DEFAULT_INTERVAL_SEC
    return 0 if n <= 0 else max(MIN_INTERVAL_SEC, n)


def enabled_users(profile_name: str) -> set[str]:
    raw = os.getenv(_profile_env_prefix(profile_name) + "ALL_AUTO_REFRESH_OPEN_IDS") or ""
    return {x.strip() for x in raw.split(",") if x.strip()}


def enabled_for(profile_name: str, user_id: str) -> bool:
    return bool(user_id) and interval_sec() > 0 and user_id in enabled_users(profile_name)


def configured_profiles(profile_names: Iterable[str]) -> list[str]:
    """开了自动刷新的 profile。一个都没有就不用起循环。"""
    if interval_sec() <= 0:
        return []
    return [name for name in profile_names if enabled_users(name)]


def _store_path() -> str:
    override = (os.environ.get("CC_LARK_ALL_AUTOREFRESH_STORE") or "").strip()
    return override or os.path.join(os.path.expanduser("~/.feishu-claude"), "all_autorefresh.json")


def _load() -> dict[str, dict]:
    try:
        with open(_store_path(), encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        log("all", "autorefresh", "warn", f"读 {_store_path()} 失败，当作没有在跟的卡: {e}")
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if ":" in k and isinstance(v, dict) and v.get("message_id")}


def _save(data: dict[str, dict]) -> None:
    path = _store_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def tracked() -> dict[str, dict]:
    """现在跟着的卡：{"<profile>:<open_id>": {"message_id", "sent_at"}}。"""
    return _load()


def track(profile_name: str, user_id: str, message_id: str, *, now: float | None = None) -> bool:
    """记下这人私聊里刚发出的 /all 卡，顶掉他之前那张。没给这人开就什么都不做。"""
    if not message_id or not enabled_for(profile_name, user_id):
        return False
    now = time.time() if now is None else now
    key = f"{profile_name}:{user_id}"
    with _lock:
        data = _load()
        old = (data.get(key) or {}).get("message_id")
        data[key] = {"message_id": message_id, "sent_at": int(now)}
        _save(data)
        if old and old != message_id:
            _last.pop(old, None)
            _fails.pop(old, None)
        _last[message_id] = now  # 刚发出来的是新鲜的，下一次刷新从现在起算
        _fails.pop(message_id, None)
    return True


def _drop(key: str, message_id: str, why: str) -> None:
    """不再跟这张卡。期间这人又发了新的 /all（记录已换成别的卡）就不动。"""
    with _lock:
        data = _load()
        if (data.get(key) or {}).get("message_id") == message_id:
            del data[key]
            _save(data)
        _last.pop(message_id, None)
        _fails.pop(message_id, None)
    log(key.partition(":")[0], "autorefresh", "warn", f"/all 卡 {message_id} 不再自动刷新：{why}")


async def refresh_due(bots: dict, refresh: RefreshFn, *, now: float | None = None) -> int:
    """把到点的卡刷一遍，返回刷成功的张数。"""
    interval = interval_sec()
    if interval <= 0:
        return 0
    done = 0
    for key, entry in _load().items():
        profile_name, _, user_id = key.partition(":")
        message_id = entry["message_id"]
        bot = bots.get(profile_name)
        if bot is None or user_id not in enabled_users(profile_name):
            continue  # 名单里拿掉了：记录留着，加回来就接着刷
        now_ts = time.time() if now is None else now
        try:
            sent_at = float(entry.get("sent_at") or 0)
        except (TypeError, ValueError):
            sent_at = 0.0
        if now_ts - sent_at > MAX_AGE_SEC:
            _drop(key, message_id, "发出超过 14 天，Lark 不让再改；重新发一次 /all 即可")
            continue
        if now_ts - _last.get(message_id, 0.0) < interval:
            continue
        _last[message_id] = now_ts
        try:
            await refresh(bot, user_id, message_id)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            n = _fails[message_id] = _fails.get(message_id, 0) + 1
            if n >= MAX_FAILS:
                _drop(key, message_id, f"连续 {n} 轮刷新失败（{type(e).__name__}: {e}）")
            elif n == 1:
                log(
                    profile_name,
                    "autorefresh",
                    "warn",
                    f"/all 卡 {message_id} 自动刷新失败，下一轮再试: {type(e).__name__}: {e}",
                )
            continue
        _fails.pop(message_id, None)
        done += 1
    return done


async def run_loop(bots: dict, refresh: RefreshFn) -> None:
    """常驻循环（main.py 起在 bot loop 上）：每 _TICK_SEC 秒看一眼有没有到点的卡。"""
    while True:
        await asyncio.sleep(_TICK_SEC)
        try:
            await refresh_due(bots, refresh)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log("all", "autorefresh", "error", f"自动刷新这一轮出错: {type(e).__name__}: {e}")
