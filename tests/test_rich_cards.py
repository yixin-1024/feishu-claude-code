"""富卡片（12-03）：标题栏状态色、折叠「过程」、停止按钮、下拉框、提问卡、/cron、汇总表。"""

import asyncio
import json
import os
import sys
from unittest import mock

os.environ.setdefault("FEISHU_APP_ID", "test-app-id")
os.environ.setdefault("FEISHU_APP_SECRET", "test-app-secret")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

import agent_runner
import ask_user
import card_ui
import claude_runner
import feishu_client
import run_control
from bot_config import Profile
from bot_instance import BotInstance
from card_security import verify_action_value
from command_handlers import crons, model_panel, session_status
from relay import batches, card_actions, command_cards, run_entry, run_view, tool_trace

# ── card_ui ──────────────────────────────────────────────────────────


def test_summary_text_strips_markdown_and_takes_first_line():
    md = "\n\n**结论**：`opus` 比 [sonnet](http://x) 快\n- 第二行"
    assert card_ui.summary_text(md) == "结论：opus 比 sonnet 快"
    assert card_ui.summary_text("---\n\n" + "长" * 100, 10) == "长" * 9 + "…"
    assert card_ui.summary_text("") == ""


def test_header_respects_env_switch(monkeypatch):
    monkeypatch.setenv("LARK_CARD_HEADER", "0")
    assert card_ui.header("done") is None
    # 提问卡强制带标题栏（要醒目）
    assert card_ui.header("ask", force=True)["template"] == "orange"
    monkeypatch.setenv("LARK_CARD_HEADER", "1")
    h = card_ui.header("running", tags=["opus[1m]", ""])
    assert h["template"] == "blue" and h["title"]["content"] == "⏳ 运行中"
    assert [t["text"]["content"] for t in h["text_tag_list"]] == ["opus[1m]"]


def test_md_splits_long_content_with_continuation_label():
    els = card_ui.md("a\n" * 3000)
    assert len(els) >= 2 and els[1]["content"].startswith("**（续 1）**")
    assert all(len(e["content"]) <= card_ui.MD_CHUNK + 20 for e in els)


def test_select_initial_only_when_present():
    el = card_ui.select([("A", "/m a"), ("B", "/m b")], {"action": "x"}, initial="/m b")
    assert el["initial_option"] == "/m b"
    el = card_ui.select([("A", "/m a")], {"action": "x"}, initial="/m zzz")
    assert "initial_option" not in el


# ── feishu_client：下拉框转换 / 签名 / v1 降级 ─────────────────────────


def _btn(text, cmd, **extra):
    return {
        "text": text,
        "value": {"action": "run_cmd", "cmd": cmd, "cid": "oc_1", "profile": "p", "_cc_uid": "ou_1", **extra},
    }


def test_select_from_buttons_folds_prefix_buttons_and_keeps_others():
    buttons = [_btn("Opus", "/model opus"), _btn("Sonnet", "/model sonnet"), _btn("↩️ 跟随默认", "/model default")]
    dropdown, rest = feishu_client._select_from_buttons(
        buttons, {"prefix": "/model ", "keep": ["/model default"], "initial": "/model opus"}
    )
    assert [b["text"] for b in rest] == ["↩️ 跟随默认"]
    assert dropdown["tag"] == "select_static" and dropdown["initial_option"] == "/model opus"
    val = dropdown["behaviors"][0]["value"]
    assert val["action"] == "run_cmd_select"
    assert val["opts"] == ["/model opus", "/model sonnet"]
    assert val["cid"] == "oc_1" and val["_cc_uid"] == "ou_1"


def test_select_from_buttons_needs_two_options():
    buttons = [_btn("Opus", "/model opus"), _btn("刷新", "/usage")]
    dropdown, rest = feishu_client._select_from_buttons(buttons, {"prefix": "/model "})
    assert dropdown is None and rest == buttons


def _client():
    return feishu_client.FeishuClient(mock.MagicMock(), app_id="cli_x", app_secret="secret")


def test_protect_signs_dropdowns_and_form_submits():
    c = _client()
    els = [
        card_ui.select([("A", "a"), ("B", "b")], {"action": "run_cmd_select", "opts": ["a", "b"], "_cc_uid": "ou_1"}),
        {
            "tag": "form",
            "name": "f",
            "elements": [
                {
                    "tag": "button",
                    "name": "s",
                    "text": card_ui.plain("提交"),
                    "form_action_type": "submit",
                    "behaviors": [{"type": "callback", "value": {"action": "ask_answer", "_cc_uid": "ou_1"}}],
                }
            ],
        },
    ]
    out = c._protect_card_elements(els, "om_card")
    sel_val = out[0]["behaviors"][0]["value"]
    assert "value" not in out[0]  # 下拉框只改 behaviors，不凭空加 value 字段
    assert verify_action_value(sel_val, "secret", user_id="ou_1", message_id="om_card")[0]
    sub_val = out[1]["elements"][0]["behaviors"][0]["value"]
    assert verify_action_value(sub_val, "secret", user_id="ou_1", message_id="om_card")[0]
    # 原数据不被改
    assert "_cc_sig" not in els[0]["behaviors"][0]["value"]


def test_v1_downgrade_handles_rich_parts(monkeypatch):
    monkeypatch.setenv("LARK_CARD_MODE", "v1")
    card = card_ui.card(
        [
            card_ui.panel("🔍 过程", card_ui.md("step 1")),
            card_ui.select([("A", "a"), ("B", "b")], {"action": "x"}),
            card_ui.table(
                [card_ui.col("k", "项目"), card_ui.col("s", "状态", "options")],
                [{"k": "任务一", "s": card_ui.tag_cell("完成", "green")}],
            ),
            card_ui.chart({"type": "bar"}),
            card_ui.button("停", {"action": "stop_run"}, type="danger"),
        ],
        head=card_ui.header("done", "✅ 已完成 · 3s"),
        summary="✅ ok",
    )
    v1 = json.loads(feishu_client._serialize_card(card))
    assert v1["header"]["template"] == "green" and "summary" not in v1.get("config", {})
    text = json.dumps(v1, ensure_ascii=False)
    assert "collapsible_panel" not in text and '"chart"' not in text and '"table"' not in text
    assert "step 1" in text and "任务一" in text and "完成" in text
    actions = [e for e in v1["elements"] if e["tag"] == "action"]
    assert actions[0]["actions"][0]["tag"] == "select_static"
    assert actions[0]["actions"][0]["value"] == {"action": "x"}
    assert actions[1]["actions"][0]["value"] == {"action": "stop_run"}


async def test_update_card_with_card_kwarg_patches_rich_card():
    c = _client()
    c.client.im.v1.message.apatch = mock.AsyncMock(return_value=mock.Mock(success=lambda: True))
    card = card_ui.card(
        card_ui.md("hi") + [card_ui.button("停", {"action": "stop_run", "_cc_uid": "ou_1"})],
        head=card_ui.header("running"),
    )
    await c.update_card("om_1", "hi text", card=card)
    req = c.client.im.v1.message.apatch.await_args.args[0]
    sent = json.loads(req.request_body.content)
    assert sent["header"]["template"] == "blue"
    btn = sent["body"]["elements"][1]
    assert verify_action_value(btn["value"], "secret", user_id="ou_1", message_id="om_1")[0]
    assert c.get_card_text("om_1") == "hi text"


# ── ask_user ─────────────────────────────────────────────────────────

_ASK_INPUT = {
    "questions": [
        {
            "question": "用哪个方案？",
            "header": "方案",
            "multiSelect": False,
            "options": [{"label": "A", "description": "快"}, {"label": "B", "description": "稳"}],
        }
    ]
}
_ASK_MULTI = {
    "questions": [
        {
            "question": "要哪些？",
            "header": "",
            "multiSelect": True,
            "options": [{"label": "x"}, {"label": "y"}, {"label": "z"}],
        },
        {"question": "什么时候？", "options": ["今天", "明天"]},
    ]
}


async def test_ask_quick_buttons_for_single_question():
    ask = ask_user.create(ask_user.normalize_questions(_ASK_INPUT), user_id="ou_1", chat_id="oc_1:omt_1", profile="p")
    try:
        card = ask_user.question_card(ask)
        tags = [e["tag"] for e in card["body"]["elements"]]
        assert "column_set" in tags and "form" in tags  # 一排按钮 + 「其他」表单
        assert card["header"]["template"] == "orange"
        assert ask_user.answers_from_option(ask, 1) == {"用哪个方案？": "B"}
        assert ask_user.answers_from_option(ask, 9) is None
        ans, err = ask_user.answers_from_form(ask, {"q0_other": "都不要，用 C"})
        assert ans == {"用哪个方案？": "都不要，用 C"} and not err
        ans, err = ask_user.answers_from_form(ask, {})
        assert ans is None and "还没选" in err
    finally:
        ask_user.discard(ask.ask_id)


async def test_ask_form_for_multi_select_and_multiple_questions():
    ask = ask_user.create(ask_user.normalize_questions(_ASK_MULTI), user_id="ou_1", chat_id="oc_1", profile="p")
    try:
        card = ask_user.question_card(ask)
        form = next(e for e in card["body"]["elements"] if e["tag"] == "form")
        kinds = [e["tag"] for e in form["elements"]]
        assert "multi_select_static" in kinds and "select_static" in kinds
        ans, err = ask_user.answers_from_form(ask, {"q0": ["0", "2"], "q1": "1", "q1_other": "下午"})
        assert ans == {"要哪些？": "x, z", "什么时候？": "明天（补充：下午）"}
        ans, err = ask_user.answers_from_form(ask, {"q0": ["0"]})
        assert ans is None and "第 2 题" in err
    finally:
        ask_user.discard(ask.ask_id)


async def test_ask_resolve_once_and_from_other_thread():
    ask = ask_user.create(ask_user.normalize_questions(_ASK_INPUT), user_id="ou_1", chat_id="oc_1", profile="p")
    loop = asyncio.get_running_loop()
    ok = await loop.run_in_executor(None, lambda: ask_user.resolve(ask, {"用哪个方案？": "A"}, via="card"))
    assert ok
    assert await asyncio.wait_for(ask.future, 1) == {"用哪个方案？": "A"}
    assert not ask_user.resolve(ask, {"用哪个方案？": "B"}, via="text")  # 只认第一次
    ask_user.discard(ask.ask_id)
    assert ask_user.get(ask.ask_id) is None


# ── claude_runner：control_request 应答 ─────────────────────────────


class _FakeInput:
    def __init__(self):
        self.written = []

    def _write(self, obj):
        self.written.append(obj)
        return True

    async def _drain(self):
        return None


async def test_control_request_ask_user_allow_with_answers():
    fake = _FakeInput()
    seen = {}

    async def on_ask(inp):
        seen["inp"] = inp
        return {"用哪个方案？": "B"}

    await claude_runner._answer_control_request(
        fake,
        {
            "type": "control_request",
            "request_id": "r1",
            "request": {"subtype": "can_use_tool", "tool_name": "AskUserQuestion", "input": _ASK_INPUT},
        },
        on_ask,
    )
    resp = fake.written[0]["response"]
    assert resp["request_id"] == "r1" and resp["subtype"] == "success"
    assert resp["response"]["behavior"] == "allow"
    assert resp["response"]["updatedInput"]["answers"] == {"用哪个方案？": "B"}
    assert resp["response"]["updatedInput"]["questions"] == _ASK_INPUT["questions"]
    assert seen["inp"] == _ASK_INPUT


async def test_control_request_denies_when_unanswered_or_other_tool():
    fake = _FakeInput()

    async def no_answer(_inp):
        return None

    await claude_runner._answer_control_request(
        fake,
        {
            "request_id": "r1",
            "request": {"subtype": "can_use_tool", "tool_name": "AskUserQuestion", "input": _ASK_INPUT},
        },
        no_answer,
    )
    await claude_runner._answer_control_request(
        fake, {"request_id": "r2", "request": {"subtype": "can_use_tool", "tool_name": "Bash", "input": {}}}, no_answer
    )
    await claude_runner._answer_control_request(
        fake, {"request_id": "r3", "request": {"subtype": "something_new"}}, no_answer
    )
    r1, r2, r3 = (w["response"] for w in fake.written)
    assert r1["response"]["behavior"] == "deny" and "AskUserQuestion" in r1["response"]["message"]
    assert r2["response"]["behavior"] == "deny"
    assert r3["subtype"] == "error"


def test_ask_user_supported_needs_print_stream_and_bypass(monkeypatch):
    monkeypatch.setenv("CLAUDE_RUNNER", "print")
    monkeypatch.setenv("CLAUDE_PRINT_STREAM_INPUT", "1")
    monkeypatch.delenv("CC_LARK_ASK_USER", raising=False)
    assert claude_runner.ask_user_supported("bypassPermissions")
    assert not claude_runner.ask_user_supported("plan")
    assert not claude_runner.ask_user_supported("bypassPermissions", {"CLAUDE_RUNNER": "pty"})
    monkeypatch.setenv("CC_LARK_ASK_USER", "0")
    assert not claude_runner.ask_user_supported("bypassPermissions")
    monkeypatch.delenv("CC_LARK_ASK_USER")
    monkeypatch.setenv("CLAUDE_PRINT_STREAM_INPUT", "0")
    assert not claude_runner.ask_user_supported("bypassPermissions")


# ── dispatcher：卡片排版 / 回调动作 ────────────────────────────────


def test_live_run_card_folds_steps_and_shows_stop_button():
    tools = [f"🔧 **执行命令：** `cmd{i} *.py`" for i in range(7)]
    card = run_view.live_run_card(
        tools_short=tools,
        tools_full=tools,
        body="正在想",
        footer="⏱ 5s",
        model="claude-opus-5-5[1m]",
        stop_value={"action": "stop_run"},
    )
    els = card["body"]["elements"]
    # 运行中步骤也收进默认不展开的「过程」面板（12-04），跟收尾卡同款
    panel = els[0]
    assert panel["tag"] == "collapsible_panel" and panel["expanded"] is False
    assert "7 步" in panel["header"]["title"]["content"]
    assert all(f"cmd{i}" in panel["elements"][0]["content"] for i in range(7))
    assert sum(e["tag"] == "collapsible_panel" for e in els) == 1
    assert els[1]["content"] == "正在想"
    footer = els[-1]
    btn = footer["columns"][1]["elements"][0]
    assert btn["tag"] == "button" and btn["value"] == {"action": "stop_run"} and "confirm" in btn
    assert card["header"]["text_tag_list"][0]["text"]["content"] == "opus-5-5[1m]"


def test_header_shows_effort_next_to_model():
    # 12-07 yixin：标题栏模型旁边带上当前推理强度
    card = run_view.live_run_card(
        tools_short=[], tools_full=[], body="", footer="⏱ 1s", model="opus[1m]", effort="medium"
    )
    assert [t["text"]["content"] for t in card["header"]["text_tag_list"]] == ["opus[1m]", "medium"]
    simple = run_view.simple_live_card("🔄 重试中", model="opus[1m]", effort="xhigh")
    assert [t["text"]["content"] for t in simple["header"]["text_tag_list"]] == ["opus[1m]", "xhigh"]
    parts = run_view.final_run_parts(
        status="done", elapsed=3, model="opus[1m]", effort="max", tools_full=[], process_text="", body_md="ok"
    )
    assert [t["text"]["content"] for t in parts["head"]["text_tag_list"]] == ["opus[1m]", "max"]
    # 档位不知道（CLI 默认）就只显示模型
    parts = run_view.final_run_parts(
        status="done", elapsed=3, model="opus[1m]", tools_full=[], process_text="", body_md="ok"
    )
    assert [t["text"]["content"] for t in parts["head"]["text_tag_list"]] == ["opus[1m]"]


def test_card_effort_prefers_thread_override_then_profile_default(monkeypatch):
    from types import SimpleNamespace

    bot = SimpleNamespace(
        store=SimpleNamespace(profile="main"), profile=SimpleNamespace(name="main", claude_env_file="")
    )
    # /medium 快捷或 /effort 落到 session.effort（群级默认也已并进来）
    sess = SimpleNamespace(effort="medium", runner="claude")
    assert run_view.card_effort(bot, sess) == "medium"
    # 没覆盖：跟 runner 一样落到全局 CLAUDE_EFFORT
    monkeypatch.setenv("CLAUDE_EFFORT", "xhigh")
    assert run_view.card_effort(bot, SimpleNamespace(effort=None, runner="claude")) == "xhigh"
    # 什么都没配 = CLI 默认，不显示
    monkeypatch.delenv("CLAUDE_EFFORT")
    assert run_view.card_effort(bot, SimpleNamespace(effort=None, runner="claude")) == ""
    # codex 走 <PROFILE>_CODEX_REASONING_EFFORT
    monkeypatch.setenv("MAIN_CODEX_REASONING_EFFORT", "ultra")
    assert run_view.card_effort(bot, SimpleNamespace(effort=None, runner="codex")) == "ultra"


def test_final_parts_fold_process_and_keep_conclusion():
    parts = run_view.final_run_parts(
        status="done",
        elapsed=125,
        model="opus",
        tools_full=["🔧 a", "🔧 b"],
        process_text="先看了日志",
        body_md="**结论**：没问题",
        footer_md="— 📊 上下文 1k",
    )
    assert parts["head"]["title"]["content"] == "✅ 已完成 · 2m05s"
    assert parts["summary"] == "✅ 结论：没问题"
    panel = parts["lead"][0]
    assert panel["tag"] == "collapsible_panel" and panel["expanded"] is False
    assert "2 步" in panel["header"]["title"]["content"]
    inner = panel["elements"]
    assert [e["tag"] for e in inner] == ["markdown", "hr", "markdown"]
    assert "🔧 b" in inner[0]["content"] and "先看了日志" in inner[2]["content"]
    assert parts["body"][-1]["text_size"] == "notation"
    # 没工具也没过程：不出面板
    assert (
        run_view.final_run_parts(status="done", elapsed=1, model="", tools_full=[], process_text="", body_md="ok")[
            "lead"
        ]
        == []
    )


def test_tools_panel_text_keeps_recent_when_too_long():
    lines = [f"🔧 {'x' * 100} {i}" for i in range(200)]
    text = run_view._tools_panel_text(lines)
    assert len(text) <= run_view._PANEL_TOOLS_MAX_CHARS + 200
    assert "199" in text and "步省略" in text


def test_format_tool_full_keeps_long_command():
    cmd = "echo " + "a" * 250
    short = tool_trace.format_tool("Bash", {"command": cmd})
    full = tool_trace.format_tool_full("Bash", {"command": cmd})
    assert "…" in short and cmd in full
    # contextvar 用完就还原
    assert "…" in tool_trace.format_tool("Bash", {"command": cmd})


def _bot():
    bot = BotInstance.__new__(BotInstance)
    bot.profile = Profile(
        name="test", app_id="cli_x", app_secret="s", platform="lark", domain="open.larksuite.com", default_cwd="/tmp"
    )
    bot.feishu = mock.AsyncMock()
    bot.store = mock.AsyncMock()
    bot.active_runs = mock.MagicMock()
    bot.chat_locks = {}
    return bot


def test_stop_button_only_stops_its_own_run(monkeypatch):
    bot = _bot()
    run = mock.Mock(card_msg_id="om_new", stop_requested=False)
    bot.active_runs.get_run.return_value = run
    submitted = []
    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", lambda coro, loop: (submitted.append(coro), coro.close()))
    # 旧卡上的停止按钮：不能停掉后来的新任务
    assert card_actions.card_action_ext(
        bot, "stop_run", {}, user_id="ou_1", chat_id="oc_1", clicked_msg_id="om_old"
    ) == ("info", "这个任务已经结束了")
    assert not submitted
    assert card_actions.card_action_ext(
        bot, "stop_run", {}, user_id="ou_1", chat_id="oc_1", clicked_msg_id="om_new"
    ) == ("info", "正在停止…")
    assert len(submitted) == 1


def test_dropdown_option_must_be_in_signed_opts(monkeypatch):
    bot = _bot()
    submitted = []
    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", lambda coro, loop: (submitted.append(coro), coro.close()))
    val = {"opts": ["/model opus", "/model sonnet"]}
    assert (
        card_actions.card_action_ext(
            bot, "run_cmd_select", val, user_id="u", chat_id="c", clicked_msg_id="m", option="/exec rm -rf /"
        )[0]
        == "warning"
    )
    assert not submitted
    kind, _ = card_actions.card_action_ext(
        bot, "run_cmd_select", val, user_id="u", chat_id="c", clicked_msg_id="m", option="/model sonnet"
    )
    assert kind == "info" and len(submitted) == 1


async def test_ask_answer_callback_resolves_pending_question():
    bot = _bot()
    ask = ask_user.create(ask_user.normalize_questions(_ASK_INPUT), user_id="ou_1", chat_id="oc_1", profile="test")
    loop = asyncio.get_running_loop()
    try:
        r = await loop.run_in_executor(
            None,
            lambda: card_actions.card_action_ext(
                bot,
                "ask_answer",
                {"ask_id": ask.ask_id, "form": 1},
                user_id="ou_1",
                chat_id="oc_1",
                clicked_msg_id="m",
                form_value={},
            ),
        )
        assert r[0] == "warning"  # 空表单
        r = await loop.run_in_executor(
            None,
            lambda: card_actions.card_action_ext(
                bot, "ask_answer", {"ask_id": ask.ask_id, "opt": 0}, user_id="ou_1", chat_id="oc_1", clicked_msg_id="m"
            ),
        )
        assert r == ("success", "已提交，AI 接着干")
        assert await asyncio.wait_for(ask.future, 1) == {"用哪个方案？": "A"}
        r = await loop.run_in_executor(
            None,
            lambda: card_actions.card_action_ext(
                bot, "ask_answer", {"ask_id": ask.ask_id, "opt": 1}, user_id="ou_1", chat_id="oc_1", clicked_msg_id="m"
            ),
        )
        assert r == ("info", "已经回答过了")
    finally:
        ask_user.discard(ask.ask_id)
    assert card_actions.card_action_ext(
        bot, "ask_answer", {"ask_id": "gone"}, user_id="ou_1", chat_id="oc_1", clicked_msg_id="m"
    ) == ("info", "这个问题已经失效了")


async def test_run_routes_ask_user_question_through_card(monkeypatch):
    """模型调 AskUserQuestion → 发提问卡 → 用户点选 → 答案回到同一轮，提问卡改成「已回答」。"""
    monkeypatch.setenv("CLAUDE_RUNNER", "print")
    monkeypatch.setenv("CLAUDE_PRINT_STREAM_INPUT", "1")
    monkeypatch.delenv("CC_LARK_ASK_USER", raising=False)
    bot = _bot()
    bot.feishu.reply_rich_card.return_value = "om_ask"
    active_run = run_control.ActiveRun(user_id="u1", chat_id="oc_1:omt_1", card_msg_id="card_1")
    bot.active_runs.start_run.return_value = active_run
    bot.active_runs.get_run.return_value = active_run
    session = mock.Mock(
        session_id=None, model="opus[1m]", effort=None, cwd="/tmp", permission_mode="bypassPermissions", runner="claude"
    )
    got = {}

    async def fake_run_agent(**kw):
        assert "on_ask_user" in kw
        task = asyncio.create_task(kw["on_ask_user"](_ASK_INPUT))
        for _ in range(100):
            await asyncio.sleep(0.01)
            if active_run.pending_ask:
                break
        ask = ask_user.get(active_run.pending_ask)
        assert ask is not None and ask.card_msg_id == "om_ask"
        assert ask_user.resolve(ask, ask_user.answers_from_option(ask, 1), via="card")
        got["answers"] = await task
        return "选了 B，继续做完了", "sess_1", False

    with mock.patch.object(agent_runner, "run_agent", fake_run_agent):
        await run_entry.run_and_display(
            bot,
            user_id="u1",
            chat_id="oc_1:omt_1",
            is_group=True,
            text="hi",
            card_msg_id="card_1",
            session=session,
            notify_msg_id="msg_1",
        )
    assert got["answers"] == {"用哪个方案？": "B"}
    assert active_run.pending_ask == ""
    # 提问卡发到了话题里（回复锚点消息），最后被改成「已回答」
    assert bot.feishu.reply_rich_card.await_args.args[0] == "msg_1"
    answered = [c for c in bot.feishu.update_card.await_args_list if c.args[0] == "om_ask"]
    assert answered and answered[-1].kwargs["card"]["header"]["template"] == "green"
    # 收尾卡：绿色标题栏
    final = bot.feishu.update_card_final.await_args
    assert final.kwargs["card"]["header"]["template"] == "green"
    assert "继续做完了" in final.args[1]


def test_bind_card_values_adds_profile_and_requester():
    bot = _bot()
    els = [
        {
            "tag": "column_set",
            "columns": [
                {
                    "tag": "column",
                    "elements": [card_ui.button("暂停", {"action": "cron_op", "op": "pause", "name": "n"})],
                }
            ],
        }
    ]
    command_cards._bind_card_values(els, bot, "ou_9")
    val = els[0]["columns"][0]["elements"][0]["behaviors"][0]["value"]
    assert val["profile"] == "test" and val["_cc_uid"] == "ou_9"


def test_dispatch_summary_card_lists_each_task():
    results = [("查日志", "omt_a", "**没问题**，一切正常", True), ("跑测试", "omt_b", "（未完成）超时", False)]
    card, text = batches._batch_card({"results": results, "durations": {"omt_a": 65}})
    assert card["header"]["template"] == "orange"
    assert "1/2 完成" in card["header"]["title"]["content"]
    els = card["body"]["elements"]
    assert not any(e["tag"] == "table" for e in els)  # 手机上 4 列表格放不下
    assert els[0]["content"].startswith("✅ **查日志**") and "1m05s" in els[0]["content"]
    assert els[1]["text"]["content"] == "没问题，一切正常"
    assert els[2]["content"] == "⚠️ **跑测试**"  # 没耗时就不写
    assert "查日志（1m05s）：没问题" in text and "跑测试：" in text


# ── commands ─────────────────────────────────────────────────────────


def test_current_option_cmd_matches_alias_or_exact():
    buttons = [{"text": "Opus", "value": {"cmd": "/model opus"}}, {"text": "默认", "value": {"cmd": "/model default"}}]
    assert model_panel._current_option_cmd(buttons, "/model ", "opus") == "/model opus"
    assert model_panel._current_option_cmd(buttons, "/model ", "nothing-like-it") == ""


def test_cron_overview_requires_group():
    assert "按群归属" in crons.cron_overview("ou_dm_user")


def test_cron_overview_lists_tasks_with_buttons(monkeypatch):
    import cron_store

    monkeypatch.setattr(
        cron_store,
        "list_active",
        lambda chat: [{"name": "agent_cron_1", "cron": "0 9 * * mon-fri", "title": "早报", "model": "haiku"}],
    )
    monkeypatch.setattr(
        cron_store, "list_paused", lambda chat: [{"name": "agent_cron_2", "cron": "0 18 * * *", "title": "晚报"}]
    )
    reply = crons.cron_overview("oc_1:omt_1")
    assert "1 个在跑，1 个暂停" in reply["text"]
    # 文字版（给 AI / 快照）保留原始 cron 和任务名
    assert "`0 9 * * mon-fri`" in reply["text"] and "agent_cron_2" in reply["text"]
    metas = [e["text"]["content"] for e in reply["body"] if e["tag"] == "div"]
    assert metas[0].startswith("工作日 09:00") and metas[0].endswith("haiku")
    assert metas[1] == "每天 18:00 · 已暂停"
    ops = []
    for el in card_ui.iter_elements(reply["body"]):
        for b in el.get("behaviors", []) or []:
            if b.get("type") == "callback":
                ops.append((b["value"]["op"], b["value"]["name"], b["value"]["cid"]))
    assert ("pause", "agent_cron_1", "oc_1:omt_1") in ops
    assert ("resume", "agent_cron_2", "oc_1:omt_1") in ops
    assert sum(1 for o in ops if o[0] == "cancel") == 2


def test_cron_overview_shows_one_off_task_as_single_run(monkeypatch):
    """只跑一次的任务：写「只跑一次 · 哪一刻」，不照 cron 念成每年 / 每月。"""
    import cron_store
    import scheduler

    monkeypatch.setattr(
        cron_store,
        "list_active",
        lambda chat: [
            {"name": "agent_cron_9", "cron": "0 10 27 12 *", "title": "清盘前复查", "model": "", "once": True}
        ],
    )
    monkeypatch.setattr(cron_store, "list_paused", lambda chat: [])
    monkeypatch.setattr(
        scheduler,
        "list_crons",
        lambda chat: {"ok": True, "jobs": [{"name": "agent_cron_9", "next_run": "2026-12-27 10:00:00+08:00"}]},
    )
    reply = crons.cron_overview("oc_1:omt_1")
    metas = [e["text"]["content"] for e in reply["body"] if e["tag"] == "div"]
    assert metas[0] == "只跑一次 · 12-27 10:00"


@pytest.mark.parametrize(
    "expr,human",
    [
        ("0 9 * * *", "每天 09:00"),
        ("30 8 * * mon-fri", "工作日 08:30"),
        ("0 10 * * sat,sun", "周末 10:00"),
        ("0 9 * * mon,wed", "每周一、三 09:00"),
        ("0 9,18 * * *", "每天 09:00、18:00"),
        ("*/30 * * * *", "每 30 分钟"),
        ("0 * * * *", "每小时整点"),
        ("15 */2 * * *", "每 2 小时（第 15 分）"),
        ("0 9 1 * *", "每月 1 号 09:00"),
        ("0 9 * * 0", "0 9 * * 0"),  # 数字星期（本机 0=周一）不翻，免得翻错
        ("0 9-18 * * *", "0 9-18 * * *"),
        ("0 9 * 6 *", "0 9 * 6 *"),
        ("bad", "bad"),
    ],
)
def test_cron_human(expr, human):
    assert crons.cron_human(expr) == human


def test_status_card_elements_kpis_and_details():
    lines = [
        "📊 **当前 Session 状态**",
        "Session ID: `abc`",
        "Runner: `claude`",
        "模型: `claude-opus-5-5[1m]`",
        "推理强度: `high`（跟随默认）",
        "工作目录: `/home/yixin/feishu-claude-code`",
        "上下文: `70k / 1M (7.0%)`",
        "Claude 配额: `5h 12.0% · 7d 75.5%` （5h 重置 1h2m 后）",
    ]
    els = session_status._status_card_elements(
        lines, model="claude-opus-5-5[1m]", context_line="上下文: `70k / 1M (7.0%)`"
    )
    kpi = els[1]
    titles = [c["elements"][0]["content"] for c in kpi["columns"]]
    vals = [c["elements"][1]["content"] for c in kpi["columns"]]
    assert len(kpi["columns"]) == 4  # 2×2，手机上不会剩一个孤零零的
    assert "周额度已用" in titles[3] and "76%" in vals[3] and "orange" in vals[3]
    assert any("opus-5-5[1m]" in v for v in vals) and any("high" in v for v in vals)
    detail = els[2]["content"]
    assert els[2]["tag"] == "markdown"  # 不用表格：长值不会被截成「…」
    assert "/home/yixin/feishu-claude-code" in detail and "Session ID" in detail
    assert "Claude 配额" not in detail and "推理强度" not in detail  # 指标卡里有的不重复


def test_status_card_falls_back_to_runner_tile():
    lines = [
        "📊 **当前 Session 状态**",
        "Session ID: `abc`",
        "Runner: `opencode`",
        "模型: `x`",
        "上下文: `1k / 200k (0.5%)`",
    ]
    els = session_status._status_card_elements(lines, model="x", context_line="上下文: `1k / 200k (0.5%)`")
    titles = [c["elements"][0]["content"] for c in els[1]["columns"]]
    assert any("Runner" in t for t in titles)


async def test_ask_quick_card_keeps_free_text_compact():
    ask = ask_user.create(
        ask_user.normalize_questions(
            {
                "questions": [
                    {
                        "question": "部署到哪？",
                        "options": [
                            {"label": "staging", "description": "先验"},
                            {"label": "都不要", "description": ""},
                        ],
                    }
                ]
            }
        ),
        user_id="ou_1",
        chat_id="oc_1",
        profile="p",
    )
    try:
        card = ask_user.question_card(ask)
        els = card["body"]["elements"]
        text = els[0]["content"]
        assert "staging" in text and "都不要" not in text  # 没说明的选项按钮上有，不再列一遍
        form = next(e for e in els if e["tag"] == "form")
        row = form["elements"][0]
        assert row["tag"] == "column_set"  # 输入框和发送钮一行
        inp = row["columns"][0]["elements"][0]
        btn = row["columns"][1]["elements"][0]
        assert inp["tag"] == "input" and "max_length" not in inp  # 不出 0/1000 计数
        assert btn["form_action_type"] == "submit" and btn["type"] == "default"
    finally:
        ask_user.discard(ask.ask_id)


def test_v1_downgrade_keeps_plain_line_content(monkeypatch):
    monkeypatch.setenv("LARK_CARD_MODE", "v1")
    v1 = json.loads(
        feishu_client._serialize_card(card_ui.card([card_ui.plain_line("🔧 执行命令： ls", lines=2), card_ui.hr()]))
    )
    assert v1["elements"][0] == {"tag": "div", "text": {"tag": "plain_text", "content": "🔧 执行命令： ls", "lines": 2}}
    assert v1["elements"][1] == {"tag": "hr"}


# ── 表格数超限（Lark 230099 / 11310 "card table number over limit"）────────────

_TBL = "| a | b |\n|---|---:|\n| 1 | 2 |"


def _n_tables(md: str) -> int:
    return card_ui.TABLE_LIMIT * 10 - card_ui.limit_md_tables(md, card_ui.TABLE_LIMIT * 10)[1]


def test_limit_md_tables_fences_the_extra_ones():
    md = f"前言\n\n{_TBL}\n\n中间\n\n{_TBL}\n尾巴\n\nh1 | h2\n---|---\nv1 | v2"
    out, left = card_ui.limit_md_tables(md, 1)
    assert left == 0
    assert out.startswith(f"前言\n\n{_TBL}\n\n中间\n\n```\n{_TBL}\n```\n尾巴")
    assert out.endswith("```\nh1 | h2\n---|---\nv1 | v2\n```")
    # 额度够：原样不动，用掉 3 个
    assert card_ui.limit_md_tables(md, 5) == (md, 2)


def test_limit_md_tables_ignores_code_blocks_and_rules():
    md = f"```\n{_TBL}\n```\n\na | b\n\n---\n\n{_TBL}"
    assert card_ui.limit_md_tables(md, 1) == (md, 0)  # 代码块里的、分隔线都不算表格


def test_cap_tables_demotes_the_process_panel_first():
    body_md = "\n\n".join([_TBL] * 4)
    card = card_ui.card(
        [card_ui.panel("🔍 过程", card_ui.md("\n\n".join([_TBL] * 4)))] + card_ui.md(body_md),
        head=card_ui.header("done"),
    )
    capped = card_ui.cap_tables(card)
    panel, body = capped["body"]["elements"]
    assert body["content"] == body_md  # 结论里的 4 个全留
    assert _n_tables(panel["elements"][0]["content"]) == 0
    assert panel["elements"][0]["content"].count("```") == 8
    assert _n_tables(card["body"]["elements"][0]["elements"][0]["content"]) == 4  # 原卡没被改


def test_cap_tables_counts_table_components():
    card = card_ui.card([card_ui.table([card_ui.col("k", "项目")], [{"k": "x"}])] + card_ui.md("\n\n".join([_TBL] * 5)))
    md_el = card_ui.cap_tables(card)["body"]["elements"][1]
    assert _n_tables(md_el["content"]) == card_ui.TABLE_LIMIT - 1


def _table_limit_then_ok():
    calls = []

    async def apatch(req):
        calls.append(json.loads(req.request_body.content))
        n = sum(
            _n_tables(e["content"])
            for e in card_ui.iter_elements(calls[-1]["body"]["elements"])
            if e.get("tag") == "markdown"
        )
        if n > card_ui.TABLE_LIMIT:
            return mock.Mock(
                success=lambda: False,
                code=230099,
                msg="Failed to create card content, ext=ErrCode: 11310; "
                "ErrMsg: card table number over limit; ErrorValue: table; ",
            )
        return mock.Mock(success=lambda: True)

    return calls, apatch


async def test_patch_card_retries_once_with_fewer_tables(capsys):
    c = _client()
    calls, c.client.im.v1.message.apatch = _table_limit_then_ok()
    card = card_ui.card(
        [card_ui.panel("🔍 过程", card_ui.md("\n\n".join([_TBL] * 4)))]
        + card_ui.md("\n\n".join([_TBL] * 4))
        + [card_ui.button("停", {"action": "stop_run", "_cc_uid": "ou_1"})],
        head=card_ui.header("done"),
    )
    c._FINAL_CONFIRM_DELAY = 0.01
    await c.update_card_final("om_1", "text", card=card)
    await asyncio.sleep(0.05)  # 确认写在后台
    # 被拒那次不原样重试；减完表格一次就过。收尾确认写直接发减过的，不再先撞一回
    assert len(calls) == 3
    assert _n_tables(calls[1]["body"]["elements"][1]["content"]) == 4
    assert _n_tables(calls[1]["body"]["elements"][0]["elements"][0]["content"]) == 0
    assert _n_tables(calls[2]["body"]["elements"][0]["elements"][0]["content"]) == 0
    btn = calls[1]["body"]["elements"][2]
    assert verify_action_value(btn["value"], "secret", user_id="ou_1", message_id="om_1")[0]
    assert "原样重发没用" in capsys.readouterr().out
    # 别的卡不受影响：表格没超限的照常原样发
    await c.patch_card("om_2", card_ui.card(card_ui.md("\n\n".join([_TBL] * 4))), "t")
    assert len(calls) == 4 and _n_tables(calls[3]["body"]["elements"][0]["content"]) == 4


async def test_buttons_card_also_falls_back_on_table_limit():
    c = _client()
    c._FINAL_CONFIRM_DELAY = 0
    calls, c.client.im.v1.message.apatch = _table_limit_then_ok()
    await c.update_card_with_buttons(
        "om_1",
        "text",
        [{"text": "好", "value": {"reply": "好", "_cc_uid": "ou_1"}}],
        lead=[card_ui.panel("🔍 过程", card_ui.md("\n\n".join([_TBL] * 3)))],
        body=card_ui.md("\n\n".join([_TBL] * 3)),
    )
    assert len(calls) == 2
    panel, body = calls[1]["body"]["elements"][:2]
    assert _n_tables(body["content"]) == 3 and _n_tables(panel["elements"][0]["content"]) == 1


async def test_other_card_errors_still_propagate():
    c = _client()
    c.client.im.v1.message.apatch = mock.AsyncMock(
        return_value=mock.Mock(success=lambda: False, code=99991403, msg="quota")
    )
    with pytest.raises(feishu_client.FeishuApiError):
        await c.patch_card("om_1", card_ui.card(card_ui.md("hi")), "hi")
    assert c.client.im.v1.message.apatch.await_count == 1


@pytest.mark.parametrize(
    ("status", "body", "summary"),
    [
        ("error", "❌ Agent 执行出错：炸了", "❌ Agent 执行出错：炸了"),
        ("incomplete", "⚠️ 任务未完成：没做完", "⚠️ 任务未完成：没做完"),
        ("done", "改好了", "✅ 改好了"),
        ("done", "", "✅ 已完成"),
    ],
)
def test_final_summary_has_one_status_icon(status, body, summary):
    """会话列表里那一行预览以前是「❌ ❌ Agent 执行出错」：正文自己带了图标，拼摘要时又加一个。"""
    parts = run_view.final_run_parts(status=status, elapsed=1, model="", tools_full=[], process_text="", body_md=body)
    assert parts["summary"] == summary
