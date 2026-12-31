"""走 PATCH 的终态卡：确认写放在后台，而且必须是这张卡的最后一次写（card_confirm.py）。"""

import asyncio
import time

import pytest

import pending_start
from feishu_client import FeishuClient
from tests.fake_lark_cards import FakeLark
from tests.fake_lark_cards import client as _client
from tests.test_card_push_ordering import SlowCard, _run


@pytest.fixture
def lark_(monkeypatch):
    monkeypatch.setenv("LARK_CARDKIT", "off")
    monkeypatch.delenv("LARK_CARD_MODE", raising=False)
    monkeypatch.setattr(FeishuClient._retry_with_backoff, "__defaults__", (3, 0.0))
    return FakeLark()


async def test_final_card_returns_at_once_and_is_confirmed_in_the_background(lark_):
    c = _client(lark_, confirm=0.1)
    began = time.monotonic()
    await c.update_card_final("om_1", "结论")
    assert time.monotonic() - began < 0.08 and lark_.calls == ["patch"]
    await asyncio.sleep(0.2)
    assert lark_.calls == ["patch", "patch"] and "结论" in lark_.shown
    assert not c._confirms._tasks and not c._confirms._sending


async def test_old_frame_landing_late_is_covered(lark_):
    """收尾时掐掉的那一帧其实已经到了 Lark，比终态卡晚生效。"""
    c = _client(lark_, confirm=0.1)
    lark_.delay["patch"] = [0.05]
    late = asyncio.create_task(c.update_card("om_1", "运行中", retry=False))
    await asyncio.sleep(0.01)
    await c.update_card_final("om_1", "结论")
    await late
    assert "运行中" in lark_.shown
    await asyncio.sleep(0.15)
    assert "结论" in lark_.shown


async def test_buttons_card_is_confirmed_too(lark_):
    c = _client(lark_, confirm=0.05)
    began = time.monotonic()
    await c.update_card_with_buttons("om_1", "选", [{"text": "好", "value": {"reply": "好", "_cc_uid": "ou_1"}}])
    assert time.monotonic() - began < 0.04
    await asyncio.sleep(0.1)
    assert lark_.calls == ["patch", "patch"] and '"button"' in lark_.shown


async def test_newer_write_cancels_the_pending_confirm(lark_):
    """终态刚写完用户就点了按钮，卡片改成了别的：旧结论不能再盖回来。"""
    c = _client(lark_, confirm=0.05)
    await c.update_card_final("om_1", "结论")
    await c.update_card("om_1", "已选「好」")
    await asyncio.sleep(0.15)
    assert lark_.calls == ["patch", "patch"] and "已选" in lark_.shown


async def test_newer_write_waits_for_a_confirm_already_on_the_way(lark_):
    c = _client(lark_, confirm=0.02)
    lark_.delay["patch"] = [0, 0.15]  # 确认写在路上要走 0.15 秒
    await c.update_card_final("om_1", "结论")
    await asyncio.sleep(0.05)
    assert lark_.calls == ["patch", "patch"]
    await c.update_card("om_1", "已选「好」")
    await asyncio.sleep(0.2)
    assert lark_.calls == ["patch"] * 3 and "已选" in lark_.shown


async def test_another_card_is_not_affected(lark_):
    c = _client(lark_, confirm=0.05)
    await c.update_card_final("om_1", "结论")
    await c.update_card("om_2", "别的卡")
    await asyncio.sleep(0.1)
    assert len(lark_.calls) == 3


async def test_restart_waits_for_the_confirm(lark_):
    c = _client(lark_, confirm=0.05)
    await c.update_card_final("om_1", "结论")
    await asyncio.sleep(0)
    assert pending_start.is_busy()
    await asyncio.sleep(0.1)
    assert not pending_start.is_busy()


async def test_confirm_failure_is_only_logged(lark_, capsys):
    c = _client(lark_, confirm=0.01)
    lark_.fail["patch"] = [None, (230011, "withdrawn")]
    await c.update_card_final("om_1", "结论")
    await asyncio.sleep(0.05)
    assert "收尾确认写失败（忽略）" in capsys.readouterr().out
    assert not pending_start.is_busy()


async def test_card_that_fell_back_from_cardkit_is_confirmed(lark_, monkeypatch):
    """CardKit 写终态失败退回 PATCH：之前那次更新可能还会落地，所以也要补。"""
    monkeypatch.setenv("LARK_CARDKIT", "main")
    c = _client(lark_, confirm=0.02)
    lark_.fail["put"] = [TimeoutError()] * 2
    await c.update_card_final("om_1", "结论")
    await asyncio.sleep(0.06)
    assert lark_.calls.count("patch") == 2


async def test_zero_delay_turns_it_off(lark_):
    c = _client(lark_, confirm=0)
    await c.update_card_final("om_1", "结论")
    assert lark_.calls == ["patch"] and not c._confirms._tasks


async def test_done_mark_and_session_lock_do_not_wait_for_the_confirm(lark_):
    """走一遍整轮任务：✅ 发出、会话放开，都在确认写之前。"""
    c = _client(lark_, confirm=0.5)
    bot = SlowCard().bot()
    bot.feishu = c
    replies = []

    async def reply_text(_mid, text):
        replies.append((text, list(lark_.calls)))

    c.reply_text = reply_text

    async def agent(**kw):
        await kw["on_text_chunk"]("进度")
        await asyncio.sleep(0.05)
        return "结论", "s1", False

    began = time.monotonic()
    await _run(bot, agent)
    assert time.monotonic() - began < 0.4
    assert replies == [("✅", ["patch", "patch"])], "运行中一帧 + 终态，之后立刻 ✅"
    await asyncio.sleep(0.6)
    assert lark_.calls == ["patch"] * 3 and "结论" in lark_.shown


# ── 终态压根没写上：过一阵在后台补写（card_confirm.retry_later）──────────────

_SINGLE_LIMIT = (230020, "This operation triggers the frequency limit, ext=Update the single messages too frequently")


@pytest.fixture
def late(monkeypatch):
    """当场重试不等；补写隔 0.03 秒一次，共三次。"""
    import feishu_client

    monkeypatch.setattr(feishu_client, "_MESSAGE_LIMIT_DELAYS", (0.0, 0.0, 0.0))
    monkeypatch.setattr(feishu_client, "_LATE_FINAL_DELAYS", (0.03, 0.03, 0.03))


async def test_final_card_locked_out_is_written_later(lark_, late, capsys):
    """12-31：单条消息限频把收尾的四次全拒了，卡片停在「运行中」再没人管。调用方照旧拿到异常
    （它去另发结果），原卡过一阵补写成终态。"""
    c = _client(lark_)
    lark_.shown = "运行中"
    lark_.fail["patch"] = [_SINGLE_LIMIT] * 5  # 当场 4 次 + 第一次补写
    with pytest.raises(Exception, match="single messages"):
        await c.update_card_final("om_1", "结论")
    assert lark_.calls == ["patch"] * 4 and lark_.shown == "运行中"
    assert not pending_start.is_busy()  # 等的这段不拖住重启
    await asyncio.sleep(0.15)
    assert lark_.calls == ["patch"] * 6 and "结论" in lark_.shown  # 第二次补写上了，不再发第三次
    out = capsys.readouterr().out
    assert "终态卡没写上" in out and "补写第 1 次没成 " in out and "补写上了（第 2 次" in out
    assert not c._confirms._tasks and not c._confirms._sending


async def test_cardkit_card_refused_both_ways_is_written_later(lark_, late, monkeypatch):
    """12-31 的原样：CardKit 连报 300308，换 PATCH 又被单条消息限频拒。"""
    monkeypatch.setenv("LARK_CARDKIT", "main")
    c = _client(lark_)
    lark_.fail["put"] = [(300308, "Server Internal Error")] * 9
    lark_.fail["patch"] = [_SINGLE_LIMIT] * 4
    with pytest.raises(Exception, match="single messages"):
        await c.update_card_final("om_1", "结论")
    assert "结论" not in lark_.shown
    await asyncio.sleep(0.1)
    assert lark_.calls[-1] == "patch" and "结论" in lark_.shown


async def test_buttons_card_locked_out_is_written_later(lark_, late):
    c = _client(lark_)
    lark_.fail["patch"] = [_SINGLE_LIMIT] * 4
    with pytest.raises(Exception, match="single messages"):
        await c.update_card_with_buttons("om_1", "选", [{"text": "好", "value": {"reply": "好", "_cc_uid": "ou_1"}}])
    await asyncio.sleep(0.1)
    assert lark_.calls == ["patch"] * 5 and '"button"' in lark_.shown


async def test_newer_write_cancels_the_late_final(lark_, late):
    """补写之前这张卡又被改成了别的（点了停止、续跑接着推帧）：旧结论不能再盖回来。"""
    c = _client(lark_)
    lark_.fail["patch"] = [_SINGLE_LIMIT] * 4
    with pytest.raises(Exception, match="single messages"):
        await c.update_card_final("om_1", "结论")
    await c.update_card("om_1", "已停止")
    await asyncio.sleep(0.15)
    assert lark_.calls == ["patch"] * 5 and "已停止" in lark_.shown
    assert not c._confirms._tasks


async def test_late_final_gives_up_after_the_last_try(lark_, late, capsys):
    c = _client(lark_)
    lark_.fail["patch"] = [_SINGLE_LIMIT] * 9
    with pytest.raises(Exception, match="single messages"):
        await c.update_card_final("om_1", "结论")
    await asyncio.sleep(0.2)
    assert lark_.calls == ["patch"] * 7  # 当场 4 次 + 补写 3 次，每次补写只发一下
    assert "补写第 3 次没成，不再试" in capsys.readouterr().out
    assert not c._confirms._tasks and not pending_start.is_busy()


async def test_late_final_stops_once_the_card_is_gone(lark_, late, capsys):
    c = _client(lark_)
    lark_.fail["patch"] = [_SINGLE_LIMIT] * 4
    with pytest.raises(Exception, match="single messages"):
        await c.update_card_final("om_1", "结论")
    lark_.withdrawn = True
    await asyncio.sleep(0.2)
    assert lark_.calls == ["patch"] * 5
    assert "补写第 1 次没成，不再试" in capsys.readouterr().out


@pytest.mark.parametrize(
    "err", [(230011, "The message was withdrawn."), (230031, "message too old"), (99991403, "quota exhausted")]
)
async def test_final_that_can_never_land_is_not_retried_later(lark_, late, err, capsys):
    """卡没了、超过 14 天、额度用完：过一阵再写也是这个结果。"""
    c = _client(lark_)
    lark_.fail["patch"] = [err] * 9
    with pytest.raises(Exception, match=str(err[0])):
        await c.update_card_final("om_1", "结论")
    sent = len(lark_.calls)
    await asyncio.sleep(0.15)
    assert len(lark_.calls) == sent and "终态卡没写上" not in capsys.readouterr().out
    assert not c._confirms._tasks
