"""任务卡走 CardKit 整卡更新（card_kit.py + FeishuClient._write_card）。

FakeLark 按实测的行为来：序号不涨就拒（300317）、同一个去重 id 拒（200770）、撤回了的卡更新照样
返回成功、PATCH 不看序号（谁后到显示谁）。
"""

import asyncio
import json
import time
from types import SimpleNamespace as NS

import lark_oapi as lark
import pytest

import card_kit
import feishu_client as fc
from card_pusher import CardPusher
from feishu_client import FeishuClient, is_message_gone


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


@pytest.fixture
def lark_(monkeypatch):
    monkeypatch.setenv("LARK_CARDKIT", "main")
    monkeypatch.delenv("LARK_CARD_MODE", raising=False)
    monkeypatch.setattr(FeishuClient._retry_with_backoff, "__defaults__", (3, 0.0))
    return FakeLark()


def _client(lark_, label="main", confirm=0.0) -> FeishuClient:
    c = FeishuClient(lark.Client.builder().app_id("x").app_secret("y").build(), app_secret="y", label=label)
    c.client = lark_.client
    c._FINAL_CONFIRM_DELAY = confirm
    return c


def _card(text):
    return {"schema": "2.0", "body": {"elements": [{"tag": "markdown", "content": text}]}}


async def _frame(c, text):
    await c.update_card("om_1", text, card=_card(text), retry=False)


# ── 走哪条路 ─────────────────────────────────────────────


async def test_run_card_goes_through_cardkit_without_a_confirm_write(lark_):
    c = _client(lark_, confirm=5.0)
    await _frame(c, "第一帧")
    await _frame(c, "第二帧")
    began = time.monotonic()
    await c.update_card_final("om_1", "结论", card=_card("结论"))
    assert time.monotonic() - began < 1, "有序号保先后，不用再隔一会儿补写"
    assert lark_.calls == ["convert", "put", "put", "put", "get"]
    assert "结论" in lark_.shown and c.get_card_text("om_1") == "结论"


async def test_final_card_with_buttons_stays_on_cardkit(lark_):
    c = _client(lark_, confirm=5.0)
    await _frame(c, "帧")
    button = {"text": "好", "value": {"reply": "好", "_cc_uid": "ou_1"}}
    await asyncio.wait_for(c.update_card_with_buttons("om_1", "选一个", [button]), 1)
    assert "patch" not in lark_.calls
    assert '"button"' in lark_.shown and "选一个" in lark_.shown


async def test_other_cards_keep_using_patch(lark_):
    """命令卡、提问卡不是任务卡：没推过运行中的帧，也不是终态。"""
    await _client(lark_).update_card("om_1", "命令结果")
    assert lark_.calls == ["patch"]


@pytest.mark.parametrize(
    ("setting", "label", "on"),
    [
        (None, "main", True),  # 默认只开 main
        (None, "regtank", False),
        ("main, Regtank", "regtank", True),
        ("all", "grok", True),
        ("off", "main", False),
        ("", "main", False),
    ],
)
async def test_switch_is_per_bot(lark_, monkeypatch, setting, label, on):
    monkeypatch.delenv("LARK_CARDKIT") if setting is None else monkeypatch.setenv("LARK_CARDKIT", setting)
    await _frame(_client(lark_, label), "帧")
    assert ("put" in lark_.calls) is on and ("patch" in lark_.calls) is not on


async def test_v1_cards_never_use_cardkit(lark_, monkeypatch):
    monkeypatch.setenv("LARK_CARD_MODE", "v1")
    c = _client(lark_)
    await _frame(c, "帧")
    await c.update_card_final("om_1", "结论")
    assert set(lark_.calls) == {"patch"}


# ── 先后 ─────────────────────────────────────────────────


async def test_late_frame_cannot_cover_the_final_card(lark_):
    """收尾时在途的那一帧比终态卡晚到：Lark 按序号拒掉。"""
    c = _client(lark_)
    await _frame(c, "第一帧")
    lark_.delay["put"] = [0.1, 0]
    late = asyncio.create_task(_frame(c, "旧帧"))
    await asyncio.sleep(0.02)
    await c.update_card_final("om_1", "结论")
    await late  # 被拒不算失败：后面已经有更新的内容了
    assert "结论" in lark_.shown and "patch" not in lark_.calls


async def test_new_process_continues_the_same_card(lark_):
    """热重启 / 续跑：新进程手里只有 message_id，换回 card_id、序号自己接得上。"""
    old = _client(lark_)
    for i in range(20):
        await _frame(old, f"帧 {i}")
    await asyncio.sleep(2.2)  # 20 帧连发把序号顶到了 2 秒后；真实一帧要半秒，追不上时钟
    new = _client(lark_)
    await _frame(new, "重启后的第一帧")
    await new.update_card_final("om_1", "结论")
    assert "patch" not in lark_.calls and "结论" in lark_.shown


async def test_sequence_fits_int32_and_never_repeats(lark_):
    kit = _client(lark_)._kit
    kit.start("om_1")
    seqs = []
    for _ in range(5):
        kit.update("om_1", "{}", live=True)
        seqs.append(kit._cards["om_1"].sequence)
    assert seqs == sorted(set(seqs)) and 0 < seqs[-1] < 2**31


# ── 重试 ─────────────────────────────────────────────────


async def test_retry_after_a_lost_reply_counts_as_done(lark_):
    c = _client(lark_)
    await _frame(c, "帧")
    lark_.lost_reply = 1
    await c.update_card_final("om_1", "结论")
    assert "patch" not in lark_.calls and c._kit.uses("om_1")
    assert "结论" in lark_.shown


async def test_running_frame_is_tried_once_and_stays_on_cardkit(lark_):
    c = _client(lark_)
    lark_.fail["put"] = [(200810, "card is being operated"), None]
    with pytest.raises(card_kit.CardKitError):
        await _frame(c, "帧")
    assert lark_.calls == ["convert", "put"]
    await _frame(c, "下一帧")
    assert "下一帧" in lark_.shown and "patch" not in lark_.calls


# ── 退回 PATCH ───────────────────────────────────────────


async def test_missing_permission_is_probed_once_for_the_whole_bot(lark_, capsys):
    c = _client(lark_)
    lark_.fail["convert"] = [(99991672, "Access denied")] * 9
    await _frame(c, "帧")
    assert "帧" in lark_.shown, "探测失败的这一帧也要当场写上"
    await c.update_card("om_2", "别的卡", retry=False)
    await c.update_card_final("om_1", "结论")
    assert lark_.calls == ["convert", "patch", "patch", "patch"]
    assert capsys.readouterr().out.count("cardkit:card:write") == 1


@pytest.mark.parametrize("err", [(200750, "card expired"), (999, "没见过的错"), ConnectionError("断了")])
async def test_final_card_always_lands(lark_, err):
    c = _client(lark_)
    await _frame(c, "帧")
    lark_.fail["put"] = [err] * 9
    await c.update_card_final("om_1", "结论")
    assert "结论" in lark_.shown and lark_.calls[-1] == "patch"
    # 退回之后这张卡不再换来换去
    before = lark_.calls.count("put")
    await _frame(c, "x")
    assert lark_.calls.count("put") == before


async def test_running_frames_fall_back_after_repeated_failures(lark_):
    c = _client(lark_)
    lark_.fail["put"] = [TimeoutError()] * 9
    for _ in range(card_kit.MAX_FAILURES - 1):
        with pytest.raises(TimeoutError):
            await _frame(c, "帧")
    await _frame(c, "这帧落地")
    assert "这帧落地" in lark_.shown and lark_.calls[-1] == "patch"


async def test_hanging_cardkit_also_counts_as_failure(lark_):
    """推送协程到点会直接掐掉这次请求，没有异常可记；掐够次数也要退回 PATCH。"""
    c = _client(lark_)
    lark_.delay["put"] = [60] * 9
    for _ in range(card_kit.MAX_FAILURES - 1):
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(_frame(c, "帧"), 0.02)
    lark_.delay["put"], lark_.fail["put"] = [], [TimeoutError()]
    await _frame(c, "这帧落地")
    assert "这帧落地" in lark_.shown and lark_.calls[-1] == "patch"


# ── CardKit 不报错的两种坏情况 ───────────────────────────


async def test_withdrawn_card_is_noticed_at_the_end(lark_):
    """撤回后 CardKit 更新照样返回成功：终态不查的话，结果就写进了一张没人看得见的卡。"""
    c = _client(lark_)
    await _frame(c, "帧")
    lark_.withdrawn = True
    with pytest.raises(card_kit.CardKitError) as e:
        await c.update_card_final("om_1", "结论")
    assert is_message_gone(e.value) and "patch" not in lark_.calls


async def test_withdrawn_card_stops_the_pusher_of_a_long_run(lark_, monkeypatch):
    c = _client(lark_)
    await _frame(c, "帧")
    lark_.withdrawn = True
    await _frame(c, "刚撤回，还不知道")
    monkeypatch.setattr(card_kit, "ALIVE_EVERY", 0)
    pusher = CardPusher(
        name="t",
        render=lambda: ("帧", _card("帧")),
        write=lambda text, card, retry: c.update_card("om_1", text, card=card, retry=retry),
        lock=asyncio.Lock(),
        should_stop=lambda: False,
        timeout=5,
    )
    pusher.start()
    pusher.mark()
    await asyncio.wait_for(pusher._task, 2)
    assert pusher.gone


async def test_failing_to_look_does_not_mean_gone(lark_):
    c = _client(lark_)
    lark_.fail["get"] = [(99991672, "no permission")]
    await c.update_card_final("om_1", "结论")
    assert "结论" in lark_.shown


async def test_too_many_tables_are_cut_before_sending(lark_):
    """表格超限 CardKit 不报错（PATCH 会报），等不到报错再改。"""
    c = _client(lark_)
    text = "\n\n".join(f"第{i}个\n\n| a | b |\n|---|---|\n| 1 | 2 |" for i in range(9))
    await c.update_card_final("om_1", text, card=_card(text))
    sent = json.loads(lark_.shown)["body"]["elements"][0]["content"]
    assert sent.count("```") > 0 and "第8个" in sent


async def test_invalid_mention_is_turned_into_text(lark_):
    c = _client(lark_)
    bad = "ou_" + "0" * 32
    msg = f"ErrMsg: there is an invalid user resource (at/person) in your card; ErrorValue: {bad}; "
    lark_.fail["put"] = [(100290, msg)]
    await c.update_card_final("om_1", "x", card=_card(f"<at id={bad}></at> 看这里"))
    assert "<at" not in lark_.shown and "看这里" in lark_.shown
    assert "patch" not in lark_.calls


def test_error_classifiers_read_cardkit_errors():
    e = card_kit.CardKitError("x", 100290, "there is an invalid user resource; ErrorValue: ou_1; ")
    assert fc._is_invalid_at_error(e) and fc._invalid_at_value(e) == "ou_1"
