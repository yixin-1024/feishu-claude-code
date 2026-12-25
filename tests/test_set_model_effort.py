"""agent 自己给本话题换模型 / 推理强度（MCP set_model_effort）。

- quick_switch.apply_model_effort：校验 + 落库（等于 /effort X 加不开新会话的 /model X）
- dispatcher.set_thread_model_effort：发一行公告 + 排一轮续跑（等当前这轮结束再开）
- cc_mcp_server 的工具 → http_server 端点 → dispatcher 整条链
"""

import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

import cc_mcp_server
import dispatcher
import http_server
from command_handlers.quick_switch import apply_model_effort
from relay import run_entry
from run_control import ActiveRunRegistry
from session_store import SessionStore

CHAT = "oc_test"
THREAD = "omt_thread"
KEY = f"{CHAT}:{THREAD}"
USER = "ou_u"


def _store(tmp_path, runner="claude", model="opus[1m]") -> SessionStore:
    return SessionStore(profile="spx", default_cwd=str(tmp_path), default_runner=runner, default_model=model)


@pytest.fixture(autouse=True)
def _no_global_effort(monkeypatch):
    # 默认强度只看本用例自己设的，别被本机 .env / 环境里的 CLAUDE_EFFORT 带偏
    for key in ("CLAUDE_EFFORT", "SPX_CLAUDE_EFFORT", "CODEX_REASONING_EFFORT", "AGY_EFFORT"):
        monkeypatch.delenv(key, raising=False)


# ── quick_switch.apply_model_effort ─────────────────────────────────────────────


async def test_effort_change_keeps_session_and_model(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_EFFORT", "medium")
    store = _store(tmp_path)
    await store.on_claude_response(USER, KEY, "sid-1", "hello")

    res = await apply_model_effort(USER, KEY, store, effort="MAX")

    assert res["ok"] and res["changed"]
    assert (res["effort_before"], res["effort_after"]) == ("medium", "max")
    assert res["model_before"] == res["model_after"] == "opus[1m]"
    cur = await store.get_current(USER, KEY)
    assert cur.effort == "max" and cur.session_id == "sid-1" and cur.model == "opus[1m]"


async def test_model_alias_switches_without_new_session(tmp_path):
    store = _store(tmp_path)
    await store.on_claude_response(USER, KEY, "sid-1", "hello")

    res = await apply_model_effort(USER, KEY, store, model="fable")

    assert res["ok"] and res["changed"]
    assert (res["model_before"], res["model_after"]) == ("opus[1m]", "fable[1m]")
    cur = await store.get_current(USER, KEY)
    assert cur.model == "fable[1m]" and cur.session_id == "sid-1", "换模型不能重开会话"


async def test_model_and_effort_together(tmp_path):
    store = _store(tmp_path)
    res = await apply_model_effort(USER, KEY, store, model="fable", effort="xhigh")
    assert res["ok"] and res["changed"]
    cur = await store.get_current(USER, KEY)
    assert (cur.model, cur.effort) == ("fable[1m]", "xhigh")


async def test_same_setting_reports_unchanged(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_EFFORT", "xhigh")
    store = _store(tmp_path)
    res = await apply_model_effort(USER, KEY, store, model="opus", effort="xhigh")
    assert res["ok"] and res["changed"] is False


async def test_default_clears_both_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_EFFORT", "medium")
    store = _store(tmp_path)
    await apply_model_effort(USER, KEY, store, model="fable", effort="max")

    res = await apply_model_effort(USER, KEY, store, model="default", effort="default")

    assert res["ok"] and res["changed"]
    assert (res["model_after"], res["effort_after"]) == ("opus[1m]", "medium")
    raw = await store.get_current_raw(USER, KEY)
    assert raw["model_override"] is None and raw["effort_override"] is None


async def test_bad_effort_changes_nothing_even_with_a_good_model(tmp_path):
    """两个一起传时一个不合法就都不改：不能出现「模型换了、强度没换」的半截状态。"""
    store = _store(tmp_path)
    res = await apply_model_effort(USER, KEY, store, model="fable", effort="ludicrous")
    assert not res["ok"] and "`max`" in res["error"]
    raw = await store.get_current_raw(USER, KEY)
    assert raw["model_override"] is None and raw["effort_override"] is None


async def test_model_of_another_backend_is_rejected(tmp_path):
    store = _store(tmp_path)
    res = await apply_model_effort(USER, KEY, store, model="gpt-6.3-astra")
    assert not res["ok"] and "claude" in res["error"]
    assert (await store.get_current_raw(USER, KEY))["model_override"] is None


async def test_effort_level_checked_against_runner(tmp_path):
    """agy 的 Gemini 只有 low/medium/high。"""
    store = _store(tmp_path, runner="agy", model="gemini-3.8-flash")
    res = await apply_model_effort(USER, KEY, store, effort="max")
    assert not res["ok"] and "`high`" in res["error"]
    assert (await apply_model_effort(USER, KEY, store, effort="high"))["changed"]


async def test_runner_without_in_session_model_switch(tmp_path):
    store = _store(tmp_path, runner="kiro", model="auto")
    res = await apply_model_effort(USER, KEY, store, model="kiro-opus")
    assert not res["ok"] and "/model" in res["error"]


async def test_codex_model_switch_keeps_session(tmp_path):
    store = _store(tmp_path, runner="codex", model="gpt-6.3-sol")
    await store.on_claude_response(USER, KEY, "thread-1", "hello")
    res = await apply_model_effort(USER, KEY, store, model="gpt-6.3-astra")
    assert res["ok"] and res["changed"]
    cur = await store.get_current(USER, KEY)
    assert cur.model == "gpt-6.3-astra" and cur.session_id == "thread-1"


async def test_needs_at_least_one_of_model_or_effort(tmp_path):
    res = await apply_model_effort(USER, KEY, _store(tmp_path))
    assert not res["ok"]


# ── dispatcher.set_thread_model_effort ──────────────────────────────────────


class Bot:
    def __init__(self, tmp_path):
        self.profile = NS(name="spx", runner="claude", app_id="app_spx", dispatch_model="", default_model="opus[1m]")
        self.store = _store(tmp_path)
        self.active_runs = ActiveRunRegistry()
        self.locks = {}
        self.feishu = NS(reply_text=AsyncMock(return_value="om_notice"), reply_card=AsyncMock(return_value="om_card"))

    def _ensure_chat_lock(self, key):
        return self.locks.setdefault(key, asyncio.Lock())


@pytest.fixture
async def bot(tmp_path, monkeypatch):
    b = Bot(tmp_path)
    monkeypatch.setattr(dispatcher, "_DISPATCH_TASKS", set())
    monkeypatch.setattr(dispatcher, "_DISPATCH_CHILD_THREADS", set())
    monkeypatch.setattr(dispatcher, "_RETUNE_PENDING", {})
    monkeypatch.setattr(run_entry, "build_lark_system_prompt", lambda *a, **kw: "sys")
    b.execute = AsyncMock(return_value="done")
    monkeypatch.setattr(run_entry, "run_and_display", b.execute)
    yield b
    tasks = list(dispatcher._DISPATCH_TASKS)
    for task in tasks:
        if not task.done():
            task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def _retune(bot, **kw):
    kw.setdefault("reason", "查理要求深度思考")
    return await dispatcher.set_thread_model_effort(
        bot, user_id=USER, group_chat_id=CHAT, thread_id=THREAD, anchor_message_id="om_user_msg", **kw
    )


async def _drain():
    await asyncio.wait_for(asyncio.gather(*list(dispatcher._DISPATCH_TASKS)), 2)


async def test_change_posts_notice_and_continues_after_current_turn(bot, monkeypatch):
    monkeypatch.setenv("CLAUDE_EFFORT", "medium")
    await bot.store.on_claude_response(USER, KEY, "sid-1", "hello")
    lock = bot._ensure_chat_lock(KEY)
    await lock.acquire()  # 当前这一轮还在跑（调工具的那一轮）

    res = await _retune(bot, effort="max")

    assert res["ok"] and res["changed"] and res["continue_scheduled"]
    notice = bot.feishu.reply_text.await_args.args
    assert notice[0] == "om_user_msg"
    assert "medium → max" in notice[1] and "查理要求深度思考" in notice[1]
    await asyncio.sleep(0)
    bot.execute.assert_not_awaited()  # 上一轮没结束，续跑不能抢跑

    lock.release()  # 上一轮收尾
    await _drain()
    args, _kwargs = bot.execute.await_args
    session = args[6]
    assert session.effort == "max" and session.session_id == "sid-1", "同一个会话、新档位"
    assert args[4] == dispatcher._RETUNE_PROMPT
    assert args[7] == "om_notice", "续跑那轮的卡片挂在公告底下"
    bot.feishu.reply_card.assert_awaited_once_with("om_notice", loading=True)
    assert dispatcher._RETUNE_PENDING == {}


async def test_two_calls_in_one_turn_continue_only_once(bot):
    lock = bot._ensure_chat_lock(KEY)
    await lock.acquire()

    first = await _retune(bot, effort="max")
    second = await _retune(bot, model="fable")

    assert first["continue_scheduled"] and second["continue_scheduled"]
    lock.release()
    await _drain()
    assert bot.execute.await_count == 1
    session = bot.execute.await_args.args[6]
    assert (session.model, session.effort) == ("fable[1m]", "max"), "续跑读到的是两次调用之后的设置"


async def test_call_inside_the_continued_turn_schedules_another(bot):
    """续跑那一轮开跑后「排队中」标记要摘掉：这一轮里人又让换一次，得再续一轮。"""
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def run(*args, **kwargs):
        calls.append(args[6].effort)
        if len(calls) == 1:
            started.set()
            await release.wait()
        return "done"

    bot.execute.side_effect = run
    await _retune(bot, effort="high")
    await asyncio.wait_for(started.wait(), 2)  # 第一轮续跑已经在跑

    res = await _retune(bot, effort="max")
    assert res["continue_scheduled"]
    release.set()
    await _drain()
    assert calls == ["high", "max"]


async def test_stopped_turn_is_not_continued(bot):
    """调工具的那一轮被用户点了「停止」：新设置留着，但不能自己又跑起来。"""
    run = bot.active_runs.start_run(USER, KEY, "om_running_card")
    lock = bot._ensure_chat_lock(KEY)
    await lock.acquire()

    res = await _retune(bot, effort="max")
    assert res["continue_scheduled"]
    run.stop_requested = True
    lock.release()
    await _drain()

    bot.execute.assert_not_awaited()
    bot.feishu.reply_card.assert_not_awaited()
    assert (await bot.store.get_current(USER, KEY)).effort == "max"
    assert dispatcher._RETUNE_PENDING == {}


async def test_unchanged_setting_does_nothing(bot, monkeypatch):
    monkeypatch.setenv("CLAUDE_EFFORT", "max")
    res = await _retune(bot, effort="max")
    assert res["ok"] and res["changed"] is False and res["continue_scheduled"] is False
    bot.feishu.reply_text.assert_not_awaited()
    assert not dispatcher._DISPATCH_TASKS


async def test_invalid_request_does_nothing(bot):
    res = await _retune(bot, effort="ludicrous")
    assert not res["ok"]
    bot.feishu.reply_text.assert_not_awaited()
    assert not dispatcher._DISPATCH_TASKS


async def test_dispatch_child_first_run_is_refused(bot):
    """子任务首轮结束 = 结果回报给派发方，不能让它用「结束本轮」来换档。"""
    dispatcher._DISPATCH_CHILD_THREADS.add(THREAD)
    res = await _retune(bot, effort="max")
    assert not res["ok"] and "dispatch_task" in res["error"]
    assert (await bot.store.get_current_raw(USER, KEY))["effort_override"] is None
    bot.feishu.reply_text.assert_not_awaited()


async def test_notice_failure_still_continues(bot):
    bot.feishu.reply_text.side_effect = RuntimeError("lark down")
    res = await _retune(bot, effort="max")
    assert res["ok"] and res["continue_scheduled"]
    await _drain()
    assert bot.execute.await_args.args[7] == "om_user_msg", "公告没发出去就挂回原消息"


async def test_requires_thread_context(bot):
    res = await dispatcher.set_thread_model_effort(bot, user_id=USER, group_chat_id=CHAT, thread_id="", effort="max")
    assert not res["ok"]


# ── MCP 工具 → HTTP 端点 → dispatcher ───────────────────────────────────────


def _mcp_env(monkeypatch):
    monkeypatch.setenv("CC_LARK_PROFILE", "spx")
    monkeypatch.setenv("CC_LARK_CHAT_ID", CHAT)
    monkeypatch.setenv("CC_LARK_THREAD_ID", THREAD)
    monkeypatch.setenv("CC_LARK_ANCHOR", "om_user_msg")
    monkeypatch.setenv("CC_LARK_USER_ID", USER)


def _text(result: dict) -> str:
    return result["content"][0]["text"]


def test_tool_is_listed_with_reason_required():
    tools = {t["name"]: t for t in cc_mcp_server.TOOLS}
    tool = tools["set_model_effort"]
    assert tool["inputSchema"]["required"] == ["reason"]
    assert set(tool["inputSchema"]["properties"]) == {"effort", "model", "reason"}
    assert "set_model_effort" in cc_mcp_server._HANDLERS


def test_tool_posts_thread_context_and_tells_agent_to_end_turn(monkeypatch):
    _mcp_env(monkeypatch)
    sent = {}

    def fake_post(path, payload, timeout=35):
        sent.update(path=path, payload=payload)
        return {
            "ok": True,
            "changed": True,
            "continue_scheduled": True,
            "model_before": "opus[1m]",
            "model_after": "opus[1m]",
            "effort_before": "medium",
            "effort_after": "max",
        }

    monkeypatch.setattr(cc_mcp_server, "_post_json", fake_post)
    out = cc_mcp_server._tool_set_model_effort({"effort": "max", "reason": "用户说深度思考"})

    assert sent["path"] == "/set_model_effort"
    assert sent["payload"] == {
        "profile": "spx",
        "chat_id": CHAT,
        "thread_id": THREAD,
        "anchor_message_id": "om_user_msg",
        "user_id": USER,
        "effort": "max",
        "model": "",
        "reason": "用户说深度思考",
    }
    assert out["isError"] is False
    assert "END YOUR TURN NOW" in _text(out) and "medium → max" in _text(out)


def test_tool_unchanged_tells_agent_to_keep_working(monkeypatch):
    _mcp_env(monkeypatch)
    monkeypatch.setattr(
        cc_mcp_server,
        "_post_json",
        lambda *a, **kw: {
            "ok": True,
            "changed": False,
            "continue_scheduled": False,
            "model_after": "opus[1m]",
            "effort_after": "max",
        },
    )
    out = cc_mcp_server._tool_set_model_effort({"effort": "max", "reason": "x"})
    assert out["isError"] is False
    assert "Nothing changed" in _text(out) and "END YOUR TURN" not in _text(out)


def test_tool_surfaces_bot_error(monkeypatch):
    _mcp_env(monkeypatch)
    monkeypatch.setattr(cc_mcp_server, "_post_json", lambda *a, **kw: {"ok": False, "error": "没有 `ludicrous` 这一档"})
    out = cc_mcp_server._tool_set_model_effort({"effort": "ludicrous", "reason": "x"})
    assert out["isError"] is True and "ludicrous" in _text(out)


@pytest.mark.parametrize(
    "args",
    [
        {"reason": "x"},  # 什么都没要换
        {"effort": "max"},  # 没写是谁要求的
        {"effort": "max", "reason": "  "},
    ],
)
def test_tool_validates_arguments_before_calling_bot(monkeypatch, args):
    _mcp_env(monkeypatch)
    monkeypatch.setattr(cc_mcp_server, "_post_json", lambda *a, **kw: pytest.fail("must not reach the bot"))
    assert cc_mcp_server._tool_set_model_effort(args)["isError"] is True


def test_tool_needs_thread_context(monkeypatch):
    for key in ("CC_LARK_CHAT_ID", "CC_LARK_THREAD_ID"):
        monkeypatch.delenv(key, raising=False)
    out = cc_mcp_server._tool_set_model_effort({"effort": "max", "reason": "x"})
    assert out["isError"] is True


async def test_http_endpoint_reaches_dispatcher(bot, monkeypatch):
    """/set_model_effort 端点把请求交给 dispatcher，在 bot 的事件循环上跑。"""
    handler = object.__new__(http_server._ControlRequestHandler)
    handler.client_address = ("127.0.0.1", 1)
    responses = []
    handler._respond = lambda code, payload: responses.append((code, payload))
    monkeypatch.setattr(http_server, "_bots", {"spx": bot})
    monkeypatch.setattr(http_server, "_bot_loop", asyncio.get_running_loop())
    monkeypatch.setattr(http_server, "_handlers", NS(set_model_effort=dispatcher.set_thread_model_effort))
    body = json.dumps(
        {
            "profile": "spx",
            "chat_id": CHAT,
            "thread_id": THREAD,
            "user_id": USER,
            "anchor_message_id": "om_user_msg",
            "effort": "max",
            "reason": "用户说用 max",
        }
    ).encode()

    # 端点是同步的（跑在 HTTP 线程里、把协程投回 bot 的事件循环），所以放到线程里调
    await asyncio.to_thread(handler._handle_set_model_effort, body)

    code, payload = responses[0]
    assert code == 200 and payload["ok"] and payload["changed"] and payload["continue_scheduled"]
    assert (await bot.store.get_current(USER, KEY)).effort == "max"
    await _drain()
    bot.execute.assert_awaited_once()


async def test_http_endpoint_reports_rejection_as_400(bot, monkeypatch):
    handler = object.__new__(http_server._ControlRequestHandler)
    handler.client_address = ("127.0.0.1", 1)
    responses = []
    handler._respond = lambda code, payload: responses.append((code, payload))
    monkeypatch.setattr(http_server, "_bots", {"spx": bot})
    monkeypatch.setattr(http_server, "_bot_loop", asyncio.get_running_loop())
    monkeypatch.setattr(http_server, "_handlers", NS(set_model_effort=dispatcher.set_thread_model_effort))
    body = json.dumps(
        {"profile": "spx", "chat_id": CHAT, "thread_id": THREAD, "user_id": USER, "effort": "ludicrous", "reason": "x"}
    ).encode()

    await asyncio.to_thread(handler._handle_set_model_effort, body)

    code, payload = responses[0]
    assert code == 400 and not payload["ok"]
