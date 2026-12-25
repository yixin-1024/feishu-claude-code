"""假 Lark 的卡片接口，按 2026-12-25 的实测行为来：序号不涨就拒（300317）、同一个去重 id 拒
（200770）、撤回了的卡 CardKit 更新照样返回成功、PATCH 不看序号（谁后到显示谁）。"""

import asyncio
from types import SimpleNamespace as NS

import lark_oapi as lark

from feishu_client import FeishuClient


class FakeLark:
    def __init__(self):
        self.calls = []  # 每次请求的接口名
        self.shown = ""  # 用户现在看到的正文
        self.sequence, self.seen = 0, set()
        self.withdrawn = False
        self.fail = {}  # 接口名 → [(code, msg) | 异常 | None(照常)]，按次序用掉
        self.lost_reply = 0  # 接下来这么多次更新：其实到了，但回包丢了
        self.delay = {}  # 接口名 → [秒]：这次请求过多久才落地
        card = NS(aid_convert=self._convert, aupdate=self._update)
        self.client = NS(cardkit=NS(v1=NS(card=card)), im=NS(v1=NS(message=NS(apatch=self._patch, aget=self._get))))

    async def _enter(self, name):
        self.calls.append(name)
        if self.delay.get(name):
            await asyncio.sleep(self.delay[name].pop(0))
        err = self.fail[name].pop(0) if self.fail.get(name) else None
        if isinstance(err, BaseException):
            raise err
        return err

    @staticmethod
    def _resp(err=None, **data):
        code, msg = err or (0, "success")
        return NS(code=code, msg=msg, data=NS(**data), success=lambda: code == 0)

    async def _convert(self, req):
        err = await self._enter("convert")
        return self._resp(err, card_id="7001" if not err else None)

    async def _update(self, req):
        err = await self._enter("put")
        body = req.request_body
        assert req.card_id == "7001" and body.card.type == "card_json"
        if err:
            return self._resp(err)
        if body.uuid in self.seen:
            return self._resp((200770, "uuid duplicated"))
        if body.sequence <= self.sequence:
            return self._resp((300317, "ErrMsg: sequence number compare failed; "))
        self.seen.add(body.uuid)
        self.sequence = body.sequence
        if not self.withdrawn:
            self.shown = body.card.data
        if self.lost_reply:
            self.lost_reply -= 1
            raise TimeoutError("read timeout")
        return self._resp()

    async def _patch(self, req):
        err = await self._enter("patch")
        if self.withdrawn:
            err = (230011, "The message was withdrawn.")
        if not err:
            self.shown = req.request_body.content
        return self._resp(err)

    async def _get(self, req):
        err = await self._enter("get")
        return self._resp(err, items=[NS(deleted=self.withdrawn)])


def client(lark_, label="main", confirm=0.0) -> FeishuClient:
    c = FeishuClient(lark.Client.builder().app_id("x").app_secret("y").build(), app_secret="y", label=label)
    c.client = lark_.client
    c._FINAL_CONFIRM_DELAY = confirm
    return c
