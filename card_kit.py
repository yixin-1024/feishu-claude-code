"""任务卡（运行中的帧、终态卡）改用 CardKit 整卡更新；出任何问题都退回老的消息 PATCH。

为什么换（2026-12-25 实测，Lark）：
- 一次更新 p50 470ms，老 PATCH 797ms；
- 每次更新带一个递增的序号，旧帧后到会被 Lark 拒收。老 PATCH 不保证先后，收尾只好隔 0.6 秒
  把同样的内容再写一遍。

做法：
- 占位卡照旧当普通消息发，第一次更新时拿 message_id 换 card_id（约 85ms，每张卡一次）。
  不先建卡片实体再发：那样占位卡要晚半秒出来。
- 序号取时间（0.1 秒一格）。card_id 能随时换回来、序号自己就比重启前的大，所以热重启和续跑
  不用交接任何东西，新进程直接接着更新。
- 只有任务卡走这里：开始推运行中的帧、或写终态时 start()。命令卡、提问卡照旧 PATCH。
- 某张卡用不了就 give_up()，它从此只走 PATCH；bot 没开 cardkit:card:write 权限，整个 bot 都
  走 PATCH，本进程内不再试。

开关 LARK_CARDKIT：写 bot 名，逗号分隔（默认 main）；all = 全开，off = 全关。

不开 streaming_mode：开了会禁止转发、10 分钟自动关，整卡更新也用不上它。
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from lark_oapi.api.cardkit.v1.model import (
    Card,
    IdConvertCardRequest,
    IdConvertCardRequestBody,
    UpdateCardRequest,
    UpdateCardRequestBody,
)
from lark_oapi.api.im.v1.model import GetMessageRequest

DEFAULT_BOTS = "main"
MAX_CARDS = 500
# 一张卡连续失败几次就退回 PATCH（网络抖一下不算，CardKit 单独出故障时别一直耗着）
MAX_FAILURES = 3
# 运行中的卡隔多久看一眼还在不在（见 _alive）
ALIVE_EVERY = 300.0

_NO_PERMISSION = 99991672
_SAME_REQUEST = 200770  # 这个去重 id 已经处理过：上一次其实成功了，只是回包丢了
_STALE_SEQUENCE = 300317  # 已经有序号更大的更新落地
# 过一会儿再发就好的错，不用因此放弃 CardKit
_TRANSIENT = frozenset(
    {
        2200,  # 网关超时
        99991400,  # 接口限频
        200810,  # 用户正在点这张卡上的按钮
        230020,  # 单群 / 单条消息限频
        # 换 card_id 时「查不到」：占位卡刚发出去不到一秒，Lark 那边还没查得到（12-26 一张卡因此
        # 整张退回 PATCH，事后再换是成功的）。下一帧再换；一直查不到的照样到 MAX_FAILURES 退回
        200740,
        # 「Server Internal Error」：官方错误码表里没有这个码，是 Lark 那边一时出错（12-27 晚并发最高
        # 的几个小时里 4 张跑了一两个小时的卡各撞一次，整张退回了慢四成的 PATCH）。下一帧再发
        300308,
    }
)
# 序号是 int32，从这个时刻起每 0.1 秒加一，够用到 2032 年（一张卡只能改 14 天，到时换个起点就行）
_EPOCH = 1_767_225_600  # 2026-01-01 UTC


class CardKitError(Exception):
    """str() 里带着 Lark 的原文，无效 @ 之类靠它认（和 FeishuApiError 一样有 code / msg）。"""

    def __init__(self, op: str, code: int | None, msg: str | None):
        self.code, self.msg = code, msg
        super().__init__(f"{op}: {code} {msg}")


def _now_sequence() -> int:
    return int((time.time() - _EPOCH) * 10)


@dataclass
class _State:
    card_id: str = ""
    sequence: int = 0
    failures: int = 0
    checked_at: float = field(default_factory=time.monotonic)


class CardKit:
    """一个 bot 一个。client 是函数：每次现取，SDK 客户端换掉也跟着换。
    gone_codes = 「这条消息已经没了」的错误码。"""

    def __init__(self, client: Callable, label: str, gone_codes: frozenset[int]):
        self._client = client
        self._label = label
        self._gone_codes = gone_codes
        self._cards: dict[str, _State] = {}
        self._given_up: dict[str, None] = {}
        self._denied = False

    def enabled(self) -> bool:
        names = {n.strip().lower() for n in os.getenv("LARK_CARDKIT", DEFAULT_BOTS).split(",")}
        return not self._denied and bool(names & {"all", self._label.lower()})

    def start(self, message_id: str) -> None:
        """这是一张任务卡，之后的更新走 CardKit。已经放弃过的不再试。"""
        if message_id and message_id not in self._cards and message_id not in self._given_up and self.enabled():
            _bound(self._cards)
            self._cards[message_id] = _State()

    def uses(self, message_id: str) -> bool:
        return message_id in self._cards and not self._denied

    def give_up(self, message_id: str, why: BaseException) -> None:
        """这张卡以后只走 PATCH：两种接口来回换，先后又没保证了。"""
        self._cards.pop(message_id, None)
        _bound(self._given_up)
        self._given_up[message_id] = None
        if getattr(why, "code", None) == _NO_PERMISSION:
            if not self._denied:
                print(f"[cardkit] [{self._label}] 没开 cardkit:card:write 权限，卡片都走 PATCH", flush=True)
            self._denied = True
        else:
            print(f"[cardkit] [{self._label}] 更新失败，这张卡退回 PATCH msg={message_id[:16]}: {why!r}", flush=True)

    def worth_waiting(self, message_id: str, err: BaseException) -> bool:
        """运行中的一帧失败了：True = 等下一帧再试 CardKit，False = 这张卡该退回 PATCH 了。"""
        state = self._cards.get(message_id)
        if state is None:
            return False
        code = getattr(err, "code", None)
        return (code is None or code in _TRANSIENT) and state.failures < MAX_FAILURES

    def update(self, message_id: str, content: str, *, live: bool) -> Callable[[], Awaitable[None]]:
        """准备一次更新，返回可以重复调用的「发」：重试用同一个序号和去重 id。

        序号在这里就定下，不等到真正发出去：先准备的内容旧，先后要按准备的顺序算。
        live = 运行中的帧；否则（终态、停止）每次都确认一下卡片还在。"""
        state = self._cards[message_id]
        state.sequence = sequence = max(state.sequence + 1, _now_sequence())
        dedup = uuid.uuid4().hex
        check = not live or time.monotonic() - state.checked_at >= ALIVE_EVERY
        tries = 0

        async def put() -> None:
            nonlocal tries
            tries += 1
            if not state.card_id:
                state.card_id = await self._card_id_of(message_id)
            body = (
                UpdateCardRequestBody.builder()
                .card(Card.builder().type("card_json").data(content).build())
                .sequence(sequence)
                .uuid(dedup)
                .build()
            )
            req = UpdateCardRequest.builder().card_id(state.card_id).request_body(body).build()
            resp = await self._client().cardkit.v1.card.aupdate(req)
            if resp.success() or resp.code == _SAME_REQUEST:
                return
            if resp.code == _STALE_SEQUENCE and (tries > 1 or state.sequence > sequence):
                return  # 上一次其实到了，或者后面已经有更新的一次：这份内容不用再写
            raise CardKitError("CardKit 更新卡片失败", resp.code, resp.msg)

        async def cardkit() -> None:
            state.failures += 1  # 先算失败、成了再清零：被推送协程的超时掐掉时没有异常可记
            if check:
                put_result, alive = await asyncio.gather(put(), self._check_alive(message_id), return_exceptions=True)
                for err in (alive, put_result):  # 卡片没了的话，更新成不成功都不算数
                    if isinstance(err, BaseException):
                        raise err
                state.checked_at = time.monotonic()
            else:
                await put()
            state.failures = 0

        return cardkit

    async def _card_id_of(self, message_id: str) -> str:
        body = IdConvertCardRequestBody.builder().message_id(message_id).build()
        req = IdConvertCardRequest.builder().request_body(body).build()
        resp = await self._client().cardkit.v1.card.aid_convert(req)
        if not resp.success() or not (resp.data and resp.data.card_id):
            raise CardKitError("换 card_id 失败", resp.code, resp.msg)
        return resp.data.card_id

    async def _check_alive(self, message_id: str) -> None:
        """卡片被撤回 / 话题被删后，CardKit 更新照样返回成功（老 PATCH 会报 230011）。不查的话，
        结果写进一张谁也看不见的卡，也不会落 outbox。查不到结论（网络、权限）就当它还在。"""
        try:
            resp = await self._client().im.v1.message.aget(GetMessageRequest.builder().message_id(message_id).build())
            items = (resp.data.items or []) if resp.success() and resp.data else []
        except Exception:
            return
        if resp.code in self._gone_codes:
            raise CardKitError("卡片已经没了", resp.code, resp.msg)
        if items and items[0].deleted:
            raise CardKitError("卡片已被撤回", 230011, "The message was withdrawn.")


def _bound(book: dict) -> None:
    if len(book) >= MAX_CARDS:
        for k in list(book)[: MAX_CARDS // 4]:
            book.pop(k, None)
