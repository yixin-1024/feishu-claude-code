"""切号只许管理员：`/usage` 卡片的 switch_usage 按钮在三个回调入口都要拦（命令那边见快照测试）。"""

import asyncio
from types import SimpleNamespace

import pytest
from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTrigger

import http_server
import main
import telegram_gateway
from card_security import sign_action_value
from command_handlers import account_admin
from relay import card_actions
from tests.test_http_server import _card_payload, _request, _running

ADMIN, USER = "ou_admin", "ou_user"
# (管理员名单, 点按钮的人, 拦不拦)。没配管理员 = 谁都能切
CASES = [({ADMIN}, ADMIN, False), ({ADMIN}, USER, True), (set(), USER, False)]


def _bot(admins, runner="claude", **extra):
    profile = SimpleNamespace(
        name="work",
        runner=runner,
        app_id="app_work",
        app_secret="secret_work",
        allowed_open_ids={ADMIN, USER},
        allowed_group_chat_ids={"oc_allowed"},
        admin_open_ids=admins,
    )
    return SimpleNamespace(profile=profile, **extra)


def _signed(user, action="switch_usage"):
    value = {"action": action, "name": "mar", "cmd": "/usage", "cid": "oc_allowed", "profile": "work"}
    return sign_action_value(value, "secret_work", user_id=user, message_id="om_card")


@pytest.fixture
def switched(monkeypatch):
    """三个入口最后都调 handle_switch_usage；记下谁真的走到了那一步。"""
    calls = []

    async def handle_switch_usage(_bot, user_id, _chat_id, name, _msg_id):
        calls.append((user_id, name))

    monkeypatch.setattr(card_actions, "handle_switch_usage", handle_switch_usage)
    monkeypatch.setattr("card_security._seen_events", {})
    return calls


def _run(coro, _loop=None):
    asyncio.run(coro)


def _ws_event(user, action="switch_usage"):
    return P2CardActionTrigger(
        {
            "schema": "2.0",
            "header": {"event_id": "evt", "event_type": "card.action.trigger", "app_id": "app_work"},
            "event": {
                "operator": {"open_id": user},
                "action": {"value": _signed(user, action)},
                "context": {"open_message_id": "om_card", "open_chat_id": "oc_allowed"},
            },
        }
    )


@pytest.mark.parametrize(("admins", "user", "blocked"), CASES)
def test_ws_switch_button(monkeypatch, switched, admins, user, blocked):
    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", _run)
    toast = card_actions.on_card_action(_bot(admins), _ws_event(user)).toast
    assert switched == ([] if blocked else [(user, "mar")])
    assert (toast.content == account_admin.BUTTON_ADMIN_ONLY) is blocked


def test_ws_other_buttons_still_work_for_everyone(monkeypatch, switched):
    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", lambda coro, _loop: coro.close())
    toast = card_actions.on_card_action(_bot({ADMIN}), _ws_event(USER, "run_cmd")).toast
    assert toast.content == "正在刷新用量…"


def test_ws_entry_is_the_guarded_one():
    """main 装配时登记的必须是带检查的那几个。"""
    source = open(main.__file__, encoding="utf-8").read()
    assert "on_card_action=card_actions.on_card_action" in source
    assert "card_action_ext=card_actions.card_action_ext" in source


@pytest.mark.parametrize(("admins", "user", "blocked"), CASES)
def test_http_switch_button(monkeypatch, switched, admins, user, blocked):
    monkeypatch.setattr(http_server, "_bots", {"work": _bot(admins)})
    monkeypatch.setattr(http_server, "_handlers", SimpleNamespace(card_action_ext=card_actions.card_action_ext))
    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", _run)
    payload = _card_payload(_signed(user), event_id="evt")
    payload["header"]["app_id"] = "app_work"
    payload["event"]["operator"]["open_id"] = user
    with _running(http_server.start_callback_server(0)) as (base, _host):
        _status, result = _request(base, "/callback", method="POST", payload=payload)
    assert switched == ([] if blocked else [(user, "mar")])
    assert (result["toast"]["content"] == account_admin.BUTTON_ADMIN_ONLY) is blocked


@pytest.mark.parametrize(("admins", "user", "blocked"), CASES)
def test_telegram_switch_button(monkeypatch, switched, admins, user, blocked):
    acks = []

    async def answer_callback(_id, text, alert):
        acks.append(text)

    value = {"action": "switch_usage", "name": "mar", "cid": user, "profile": "work", "_cc_uid": user}
    feishu = SimpleNamespace(answer_callback=answer_callback, resolve_callback=lambda _t: {"value": value})
    monkeypatch.setattr(telegram_gateway, "acl_reject", lambda *_a: "")
    cq = {"id": "1", "from": {"id": user}, "data": "t", "message": {"chat": {"id": user, "type": "private"}}}
    telegram_gateway.handle_callback(_bot(admins, feishu=feishu), cq, _run)
    assert switched == ([] if blocked else [(user, "mar")])
    assert (acks == [account_admin.BUTTON_ADMIN_ONLY]) is blocked
