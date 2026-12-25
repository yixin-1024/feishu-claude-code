"""BotInstance：一个 profile 的运行时状态封装。

每个 profile 启动后构造一个 BotInstance，持有：
    - Lark SDK 长连接 client（Telegram profile 为 None，它走长轮询）
    - FeishuClient（业务包装，发消息 / 上传文件等）；
      platform=telegram 时换成 TelegramClient —— 同名方法的鸭子类型替身，
      所以 dispatcher / commands / scheduler 一行都不用改
    - SessionStore（per-profile 持久化）
    - ActiveRunRegistry（per-chat 正在跑的 Claude run）
    - chat_locks（同一 chat 内串行，跨 chat 并行）

消息处理函数把 BotInstance 作为首参数传递，相当于上下文/this 指针。
"""

from __future__ import annotations

import asyncio
import os

import lark_oapi as lark

import user_acl
from bot_config import Profile
from feishu_client import FeishuClient
from run_control import ActiveRunRegistry
from session_store import SessionStore


def _api_timeout() -> float:
    """单次 Lark HTTP 请求的超时（秒）。

    lark_oapi 的 Config.timeout 默认是 None —— 直接透传给 httpx/requests 就是
    「永不超时」。网络通路被掐断（ClashX TUN 切节点 / WiFi 抖动）时，已发出的
    请求收不到 RST，会永久挂住：卡片 patch 卡在 in-flight，持锁的那个 run 心跳
    再也推不动，卡片就此定格（而且连收尾的 ✅ 都写不进去）。给它一个上限，让
    死连接变成一个可重试的异常。httpx/requests 的 timeout 是「两次收字节之间的
    间隔」而非请求总时长，所以大文件上传不受影响。
    """
    try:
        return max(1.0, float(str(os.environ.get("CC_LARK_API_TIMEOUT", "")).strip()))
    except (TypeError, ValueError):
        return 15.0


def _api_connect_timeout() -> float:
    """建连阶段（DNS + TCP + TLS 握手）单独的上限（秒），`CC_LARK_API_CONNECT_TIMEOUT` 可调。

    正常建连 40ms 左右；默认 4s 够 SYN 重传两次（1s、3s）再加握手，超过就不是慢、是这条
    连接卡死了，换一条新的几乎立刻就通。
    """
    try:
        return max(0.5, float(str(os.environ.get("CC_LARK_API_CONNECT_TIMEOUT", "")).strip()))
    except (TypeError, ValueError):
        return 4.0


def _install_connect_timeout() -> None:
    """让 Lark SDK 的异步请求在建连阶段更早放弃（幂等，进程里装一次）。

    lark_oapi 每个异步请求都新开一条连接（Transport.aexecute 里 `async with
    httpx.AsyncClient()`），超时只有 conf.timeout 一个数，建连和等响应都按它算。
    2026-12-20~22 三个晚上（20~24 点）卡片更新的 ConnectTimeout 是 13 / 22 / 51 次：每次
    都是干等满 15s，重试换一条新连接立刻成功——卡片因此顿 15s，收尾也晚 15s；连着两次
    还会撞上 dispatcher 的 20s 单帧上限（push 失败: TimeoutError）。机外探针实测卡在 TLS
    握手：TCP 连上了，握手 20s 等不到回包；同一时段一条已经建好的长连接照常收发。

    做法：只在异步这条路上，把传给 httpx 的超时换成「建连 4s、其余照旧」。SDK 取 token
    走的是同步的 requests（它不认 httpx.Timeout），所以不改 Config 本身，只在
    Transport.aexecute 入口给这一次请求用一份改过超时的浅拷贝。

    12-23 起连接改成复用（lark_keepalive.py），握手只在池里没有空闲连接时才做，这个上限
    仍然管着那几次。复用带来一种新的失败：拿到的连接已经被对端关了。那种请求肯定没被
    处理，这里当场换一条新连接重发一次（带文件的上传除外：文件流已经读过，重发会发空）。
    """
    import copy

    import httpx
    from lark_oapi.core.http import Transport

    import lark_keepalive

    orig = Transport.aexecute
    if getattr(orig, "_cc_lark_connect_timeout", False):
        return

    async def aexecute(conf, req, option=None):
        total = getattr(conf, "timeout", None)
        connect = _api_connect_timeout()
        if isinstance(total, (int, float)) and not isinstance(total, bool) and total > connect:
            conf = copy.copy(conf)
            conf.timeout = httpx.Timeout(total, connect=connect)
        if not lark_keepalive.active():
            return await orig(conf, req, option)
        try:
            return await orig(conf, req, option)
        except Exception as e:
            if not lark_keepalive.should_resend(e) or getattr(req, "files", None):
                raise
            lark_keepalive.note_resend(e)
        return await orig(conf, req, option)

    aexecute._cc_lark_connect_timeout = True
    aexecute._cc_lark_orig = orig
    Transport.aexecute = staticmethod(aexecute)


_install_connect_timeout()

import lark_keepalive  # noqa: E402

lark_keepalive.install()


class BotInstance:
    _MAX_CHAT_LOCKS = 200

    def __init__(self, profile: Profile):
        self.profile = profile
        if profile.is_telegram:
            from telegram_client import TelegramClient

            self.lark_client = None
            self.feishu = TelegramClient(profile.bot_token, label=profile.name)
        else:
            self.lark_client = (
                lark.Client.builder()
                .app_id(profile.app_id)
                .app_secret(profile.app_secret)
                .domain(profile.domain)
                .log_level(lark.LogLevel.INFO)
                .timeout(_api_timeout())
                .build()
            )
            self.feishu = FeishuClient(
                self.lark_client,
                app_id=profile.app_id,
                app_secret=profile.app_secret,
                domain=profile.domain,
                label=profile.name,
            )
        self.store = SessionStore(
            profile=profile.name,
            default_cwd=profile.default_cwd,
            chat_default_cwd=profile.chat_default_cwd,
            user_default_cwd=profile.user_default_cwd,
            chat_default_model=profile.chat_default_model,
            chat_default_effort=profile.chat_default_effort,
            default_runner=profile.runner,
            default_model=profile.default_model,
            # .env 里改了默认模型 / 群级模型 / agy 通道，下次取模型就生效，不用 /restart
            env_refresh=lambda: user_acl.refresh(profile),
        )
        profile.env_reload_hooks.append(self._on_env_models_reloaded)
        self.active_runs = ActiveRunRegistry()
        # per-chat 消息队列锁：同一 chat 串行，跨 chat 并行
        self.chat_locks: dict[str, asyncio.Lock] = {}

    def _on_env_models_reloaded(self, profile: Profile) -> None:
        """.env 里的默认模型被热重读了：同步进 SessionStore（没 /model 覆盖的会话下一条就用它）。"""
        import session_store

        self.store.set_default_model(profile.default_model or session_store.DEFAULT_MODEL)

    def _ensure_chat_lock(self, chat_id: str) -> asyncio.Lock:
        if chat_id not in self.chat_locks:
            if len(self.chat_locks) >= self._MAX_CHAT_LOCKS:
                idle = [k for k, v in self.chat_locks.items() if not v.locked()]
                for k in idle[: len(idle) // 2]:
                    del self.chat_locks[k]
            self.chat_locks[chat_id] = asyncio.Lock()
        return self.chat_locks[chat_id]


# profile 名 → BotInstance，本进程全部 bot。main 建完后登记，持有的是同一个 dict。
_registry: dict[str, BotInstance] = {}


def set_registry(bots: dict[str, BotInstance]) -> None:
    global _registry
    _registry = bots


def all_bots() -> list[BotInstance]:
    return list(_registry.values())
