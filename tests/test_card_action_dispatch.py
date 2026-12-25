import asyncio
from types import SimpleNamespace

import pytest
from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTrigger

from card_security import sign_action_value
from relay import card_actions
from run_control import ActiveRunRegistry


def _bot():
    profile = SimpleNamespace(
        name="work",
        app_id="app_work",
        app_secret="secret_work",
        allowed_open_ids={"ou_allowed"},
        allowed_group_chat_ids={"oc_allowed"},
    )
    return SimpleNamespace(profile=profile)


def _event(value, *, event_id="evt_1", app_id="app_work"):
    return P2CardActionTrigger(
        {
            "schema": "2.0",
            "header": {"event_id": event_id, "event_type": "card.action.trigger", "app_id": app_id},
            "event": {
                "operator": {"open_id": "ou_allowed"},
                "action": {"value": value},
                "context": {"open_message_id": "om_card", "open_chat_id": "oc_allowed"},
            },
        }
    )


def test_ws_card_action_uses_bound_bot_and_rejects_value_rerouting(monkeypatch):
    bot = _bot()
    scheduled = []

    def capture(coro, _loop):
        scheduled.append(coro)
        coro.close()

    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", capture)
    monkeypatch.setattr("card_security._seen_events", {})
    value = sign_action_value(
        {"action": "run_cmd", "cmd": "/status", "cid": "oc_allowed", "profile": "other"},
        "secret_work",
        user_id="ou_allowed",
        message_id="om_card",
    )

    response = card_actions.on_card_action(bot, _event(value))

    assert response.toast.type == "warning"
    assert scheduled == []


def test_ws_card_action_dispatches_valid_signed_event_once(monkeypatch):
    bot = _bot()
    scheduled = []

    def capture(coro, _loop):
        scheduled.append(coro)
        coro.close()

    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", capture)
    monkeypatch.setattr("card_security._seen_events", {})
    value = sign_action_value(
        {"action": "run_cmd", "cmd": "/status", "cid": "oc_allowed", "profile": "work"},
        "secret_work",
        user_id="ou_allowed",
        message_id="om_card",
    )

    first = card_actions.on_card_action(bot, _event(value, event_id="evt_once"))
    second = card_actions.on_card_action(bot, _event(value, event_id="evt_once"))

    assert first.toast.type == "info"
    assert second.toast.content == "该操作已处理"
    assert len(scheduled) == 1


@pytest.mark.parametrize(
    ("value", "handler", "toast"),
    [
        ({"action": "set_mode", "mode": "plan"}, "handle_set_mode", ("success", "已切换: plan")),
        ({"action": "run_cmd", "cmd": "/usage"}, "handle_menu_command", ("info", "正在刷新用量…")),
        ({"action": "switch_usage", "name": "fable:b"}, "handle_switch_usage", ("info", None)),
        ({"action": "resume_session", "sid": "s1"}, "handle_resume_session", ("info", "正在恢复...")),
        ({"reply": "甲方案"}, "handle_button_reply", ("info", "已发送: 甲方案")),
        ({"action": "cron_op", "op": "pause", "name": "日报"}, "handle_cron_op", ("info", "正在暂停…")),
        ({"action": "cron_op", "op": "explode", "name": "日报"}, None, ("warning", "按钮无效")),
        ({"action": "stop_run"}, None, ("info", "这个任务已经结束了")),
        ({"action": "ask_answer", "ask_id": "没有这个"}, None, ("info", "这个问题已经失效了")),
    ],
)
def test_ws_click_goes_to_its_handler_with_a_toast(monkeypatch, value, handler, toast):
    """长连接回调：每种按钮交给谁、当场弹什么。"""
    bot = _bot()
    bot.active_runs = ActiveRunRegistry()
    scheduled = []

    def capture(coro, _loop):
        scheduled.append(coro.cr_code.co_name)
        coro.close()

    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", capture)
    monkeypatch.setattr("card_security._seen_events", {})
    signed = sign_action_value(
        {**value, "cid": "oc_allowed", "profile": "work"}, "secret_work", user_id="ou_allowed", message_id="om_card"
    )
    shown = card_actions.on_card_action(bot, _event(signed)).toast
    assert scheduled == ([handler] if handler else [])
    assert shown.type == toast[0]
    assert shown.content == toast[1] if toast[1] else "正在切换到" in shown.content
