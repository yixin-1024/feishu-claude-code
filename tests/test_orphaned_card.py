"""进程硬死后留在「运行中」的旧卡片：下次启动补成「被中断」。

2026-12-30：一条命令误杀了整个用户的进程，bot 起来后 6 个话题都自动续跑了，但旧卡还显示
「运行中」、新卡也在跑，同一个话题看着像有两个任务（yixin：「为什么有俩？」）。
"""

import asyncio
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import thread_delivery

import card_ui
import resume_store
import scheduler
from feishu_client import _card_dict
from relay import run_view, wakeups


def _as_read_back(card: dict) -> dict:
    """平台读回来的样子：每个元素多一个它自己编的 element_id。"""
    card = json.loads(json.dumps(card))
    for i, el in enumerate(card_ui.iter_elements(card["body"]["elements"])):
        el["element_id"] = f"_{i}"
    return card


def _live():
    return _as_read_back(
        run_view.live_run_card(
            tools_short=[],
            tools_full=["🔧 跑测试", "🔧 推代码"],
            body="改完了，正在构建。",
            footer="⏱ 2m54s · 🔧 Bash",
            model="opus[1m]",
            effort="xhigh",
            stop_value={"action": "stop"},
        )
    )


def _dump(card) -> str:
    return json.dumps(card, ensure_ascii=False)


def test_running_card_becomes_interrupted_and_keeps_progress():
    card = run_view.orphaned_card(_live(), "这一轮停在这里")

    assert card["header"]["title"]["content"] == "♻️ 被中断"
    assert card["header"]["template"] == "grey"
    assert [t["text"]["content"] for t in card["header"]["text_tag_list"]] == ["opus[1m]", "xhigh"]
    text = _dump(card)
    assert "跑测试" in text and "改完了，正在构建。" in text and "这一轮停在这里" in text
    # 按钮点了没用、计时不会再走，都不留；平台编的 element_id 发回去会被拒
    assert "停止" not in text and "2m54s" not in text and "element_id" not in text
    assert "运行中" not in text


def test_placeholder_card_is_closed_too():
    """卡片刚发出来、一帧都没刷就死了。"""
    card = run_view.orphaned_card(_as_read_back(_card_dict("", loading=True)), "这一轮停在这里")

    assert "思考中" not in _dump(card) and "这一轮停在这里" in _dump(card)


def test_one_line_status_card_is_closed_too():
    live = run_view.simple_live_card("🔄 重试中", stop_value={"action": "stop"})
    card = run_view.orphaned_card(_as_read_back(live), "这一轮停在这里")

    assert "重试中" in _dump(card) and "button" not in _dump(card)


def test_finished_card_is_left_alone():
    """收尾卡已经写上、续跑记录还没来得及删就死了：别把「已完成」改成「被中断」。"""
    parts = run_view.final_run_parts(
        status="done", elapsed=3, model="opus", tools_full=[], process_text="", body_md="做完了"
    )
    assert run_view.orphaned_card(_as_read_back(run_view.assemble(parts)), "x") is None


def _bot(card):
    feishu = AsyncMock()
    feishu.read_card.return_value = card
    return SimpleNamespace(profile=SimpleNamespace(name="test"), feishu=feishu)


@pytest.mark.parametrize(("resuming", "tail"), [(True, "看下面的新卡片"), (False, "没有自动接着跑")])
async def test_close_writes_final_state(resuming, tail):
    bot = _bot(_live())

    await wakeups.close_orphaned_card(bot, {"card_msg_id": "om_old"}, resuming=resuming)

    (mid, _text), kw = bot.feishu.update_card_final.await_args
    assert mid == "om_old" and tail in _dump(kw["card"])


async def test_close_never_raises():
    bot = _bot(_live())
    bot.feishu.read_card.side_effect = [RuntimeError("网络断了"), None]

    await wakeups.close_orphaned_card(bot, {"card_msg_id": "om_old"}, resuming=True)
    await wakeups.close_orphaned_card(bot, {"card_msg_id": "om_old"}, resuming=True)
    await wakeups.close_orphaned_card(bot, {}, resuming=True)

    bot.feishu.update_card_final.assert_not_awaited()


def _leftover(**fields):
    key = resume_store.record(
        profile="test",
        user_id="ou_user",
        chat_id="oc_group:omt_t",
        is_group=True,
        thread_id="omt_t",
        anchor="om_anchor",
        card_msg_id="om_old",
        prompt="接着跑",
    )
    resume_store._write(lambda data: data[key].update(fields))


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({}, [("om_old", True)]),  # 硬死
        ({"attempt": 99}, [("om_old", False)]),  # 硬死，次数用完不再续跑
        ({"reason": "restart"}, []),  # /restart 自己写过中断卡了
        ({"reason": "pending"}, []),  # 接着用原来那张卡跑
    ],
)
def test_startup_closes_only_cards_nobody_closed(monkeypatch, fields, expected):
    loop = asyncio.new_event_loop()
    closed = []

    async def fake_close(_bot, rec, *, resuming):
        closed.append((rec["card_msg_id"], resuming))

    thread_delivery.install(monkeypatch, close_orphaned_card=fake_close, notify_resume_skipped=AsyncMock())
    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", lambda coro, _loop: loop.run_until_complete(coro))
    for name, value in {
        "scheduler": SimpleNamespace(add_job=lambda *a, **k: None),
        "bots": {"test": _bot(_live())},
        "bot_loop": loop,
        "spawn_fn": None,
    }.items():
        monkeypatch.setitem(scheduler._STATE, name, value)
    _leftover(**fields)

    scheduler.restore_pending_resumes()

    assert closed == expected
    loop.close()
