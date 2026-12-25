"""上游中断自动续跑（run_entry.run_and_display 的 is_stall 分支）单测。

复现的线上症状（2026-07-31 spx 群 SGB 话题）：
    ❌ Agent 执行出错：Claude API 错误（success, HTTP None）：
       API Error: Connection closed mid-response.
上游把流掐断 → 整轮任务中断，要人手发「继续」。修复后应当自动 resume 同一 session
接着跑完，卡片只显示恢复出来的完整回复。
"""

import asyncio
import os
import sys
from unittest import mock

import pytest

os.environ.setdefault("FEISHU_APP_ID", "test-app-id")
os.environ.setdefault("FEISHU_APP_SECRET", "test-app-secret")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import agent_runner
import scheduler
from auto_continue import IncompleteTaskError
from bot_config import Profile
from bot_instance import BotInstance
from claude_runner import ClaudeConfigError
from relay import recovery, run_entry


@pytest.fixture(autouse=True)
def _no_cooldown(monkeypatch):
    """把递增冷却压成 0，别让单测真睡 10/30/60 秒。"""
    monkeypatch.setattr(recovery, "STALL_COOLDOWNS", (0, 0, 0))


def _bot() -> BotInstance:
    bot = BotInstance.__new__(BotInstance)
    bot.profile = Profile(
        name="test", app_id="cli_x", app_secret="s", platform="lark", domain="open.larksuite.com", default_cwd="/tmp"
    )
    bot.feishu = mock.AsyncMock()
    bot.feishu.reply_card = mock.AsyncMock(return_value="card_id_1")
    bot.active_runs = mock.MagicMock()
    active_run = mock.Mock(stop_requested=False)
    active_run.card_update_lock = asyncio.Lock()
    bot.active_runs.start_run.return_value = active_run
    bot.store = mock.MagicMock()
    bot.store.on_agent_response = mock.AsyncMock()
    return bot


def _session(session_id=None):
    return mock.Mock(
        session_id=session_id,
        model="claude-opus-5[1m]",
        effort=None,
        cwd="/tmp",
        permission_mode="bypassPermissions",
        runner="claude",
    )


def _stall_exc(session_id="sid_stall"):
    exc = RuntimeError(
        "Claude API 错误（stream_error）：API Error: Connection closed mid-response. "
        "The response above may be incomplete."
    )
    exc.cc_session_id = session_id
    exc.cc_retryable_resume = True
    return exc


async def _run(bot, session, fake_run_agent, text="帮我查一下余额", chat_id="c1"):
    with mock.patch.object(agent_runner, "run_agent", fake_run_agent):
        await run_entry.run_and_display(
            bot,
            user_id="u1",
            chat_id=chat_id,
            is_group=True,
            text=text,
            card_msg_id="card_id_1",
            session=session,
            notify_msg_id="msg_orig",
        )


async def test_stall_auto_resumes_same_session_and_recovers():
    bot = _bot()
    session = _session()
    calls = []

    async def fake_run_agent(**kwargs):
        calls.append((kwargs["message"], kwargs["session_id"]))
        if len(calls) == 1:
            raise _stall_exc("sid_stall")
        return "余额是 100 USD", "sid_stall", False

    await _run(bot, session, fake_run_agent)

    assert len(calls) == 2, "上游中断后没有自动续跑"
    # 第二轮必须 resume 崩溃前那个 session，并带「继续」提示
    assert calls[1][1] == "sid_stall"
    assert calls[1][0] == recovery.STALL_RESUME_NUDGE
    # 最终卡片是恢复出来的完整回复，不是 ❌
    final = bot.feishu.update_card_final.await_args
    assert final is not None
    body = final.args[1] if len(final.args) > 1 else final.kwargs.get("content", "")
    assert "余额是 100 USD" in body
    assert "❌" not in body


async def test_incomplete_task_never_reports_success_or_restarts_budget():
    bot = _bot()
    session = _session()
    session.runner = "agy"
    calls = []

    async def fake_run_agent(**kwargs):
        calls.append(kwargs)
        await kwargs["on_text_chunk"]("正在扫描海外信源与官方更新…")
        raise IncompleteTaskError("自动续跑已达到次数上限", "sid-partial")

    result = await _run(bot, session, fake_run_agent)
    assert result is None
    assert len(calls) == 1
    body = bot.feishu.update_card_final.await_args.args[1]
    assert "任务未完成" in body and "IncompleteTaskError" not in body
    assert "正在扫描" in body
    assert "配额恢复" not in body
    bot.store.on_agent_response.assert_awaited_once_with("u1", "c1", "sid-partial", "帮我查一下余额")
    assert all(call.args[1] != "✅" for call in bot.feishu.reply_text.await_args_list)
    assert "任务未完成" in bot.feishu.reply_text.await_args.args[1]
    assert "发『继续』即可接着上次进度跑" in body


_CODEX_FLAGGED = (
    "Codex 中途报错：This content was flagged for possible cybersecurity risk. "
    "If this seems wrong, try rephrasing your request."
)


async def test_upstream_content_flag_points_to_new_session_not_continue():
    """2026-12-20 套利群：codex 被上游内容安全拦截，卡片照常写「发『继续』即可接着跑」；
    用户在同一话题接着问，resume 的还是那个会话，70 秒后又被拦。被拦的内容留在会话里，
    该提示开新会话 / 换说法 / 换 bot。"""
    bot = _bot()
    session = _session()
    session.runner = "codex"

    async def fake_run_agent(**kwargs):
        await kwargs["on_text_chunk"]("先看一下合约…")
        raise IncompleteTaskError(_CODEX_FLAGGED, "sid-flagged")

    await _run(bot, session, fake_run_agent)
    body = bot.feishu.update_card_final.await_args.args[1]
    assert "任务未完成" in body and "flagged for possible cybersecurity risk" in body
    assert "内容安全拦截" in body and "/new" in body
    assert "即可接着上次进度跑" not in body
    # 会话照旧存着（用户想硬试「继续」也行），只是不再这么提示
    bot.store.on_agent_response.assert_awaited_once_with("u1", "c1", "sid-flagged", "帮我查一下余额")


async def test_upstream_content_flag_without_partial_output_gets_the_same_hint():
    """一个字没出就被拦：codex 抛的是普通 RuntimeError（没有可续的会话），提示一样要给。"""
    bot = _bot()
    session = _session()
    session.runner = "codex"

    async def fake_run_agent(**kwargs):
        raise RuntimeError(_CODEX_FLAGGED.removeprefix("Codex 中途报错："))

    await _run(bot, session, fake_run_agent)
    body = bot.feishu.update_card_final.await_args.args[1]
    assert "Agent 执行出错" in body and "内容安全拦截" in body and "/new" in body


def test_upstream_content_flag_detection_is_narrow():
    flag = recovery.is_upstream_content_flag
    assert flag(RuntimeError(_CODEX_FLAGGED))
    assert flag(RuntimeError("This content was flagged for possible biosecurity risk."))
    assert not flag(None)
    assert not flag(RuntimeError("Codex 这一轮被中断了，没有跑完。回复「继续」可接着做。"))
    # Claude 的 safeguards 拦截走自动换模型那条路，不归这里
    assert not flag(RuntimeError("API Error: Fable 5's safeguards flagged this message. Try rephrasing the request"))
    assert not flag(RuntimeError("用量已达上限，3 小时后重置"))


async def test_stall_retries_up_to_budget_then_reports():
    """一直中断也不能无限续跑：跑满预算后报错，并保留『继续』提示。"""
    bot = _bot()
    session = _session()
    calls = []

    async def fake_run_agent(**kwargs):
        calls.append(kwargs["message"])
        raise _stall_exc("sid_stall")

    with mock.patch.dict(os.environ, {"CC_LARK_STALL_RETRY_MAX": "2"}):
        await _run(bot, session, fake_run_agent)

    assert len(calls) == 3, f"预算 2 次续跑 → 共 3 次调用，实际 {len(calls)}"
    final = bot.feishu.update_card_final.await_args
    body = final.args[1] if len(final.args) > 1 else final.kwargs.get("content", "")
    assert "自动重试 2 次后仍失败" in body
    assert "上下文已保留" in body
    assert "配额恢复" not in body


async def test_claude_config_error_keeps_original_session_and_requests_resend():
    bot = _bot()
    session = _session("sid_previous")
    run = mock.AsyncMock(side_effect=ClaudeConfigError())
    await _run(bot, session, run)

    run.assert_awaited_once()
    assert session.session_id == "sid_previous"
    bot.store.on_agent_response.assert_not_awaited()
    body = bot.feishu.update_card_final.await_args.args[1]
    assert "配置" in body and "重发原消息" in body
    assert "配额" not in body and "继续" not in body and "ClaudeConfigError" not in body
    assert "重发原消息" in bot.feishu.reply_text.await_args.args[1]


async def test_stall_in_write_op_context_resumes_with_verify_nudge(monkeypatch):
    """写操作场景（开户等）也续跑，但提示换成「先核实上一步是否已生效」。"""
    monkeypatch.setenv("CC_LARK_WRITE_OP_MARKERS", "spxpay-sgb-va-onboarding")
    bot = _bot()
    session = _session()
    calls = []

    async def fake_run_agent(**kwargs):
        calls.append(kwargs["message"])
        if len(calls) == 1:
            raise _stall_exc("sid_sgb")
        return "已开户", "sid_sgb", False

    await _run(bot, session, fake_run_agent, text="用 spxpay-sgb-va-onboarding 给客户开户")

    assert len(calls) == 2
    assert calls[1] == recovery.STALL_RESUME_NUDGE_WRITE


async def test_stall_without_session_in_write_op_context_does_not_retry(monkeypatch):
    """无 session 可 resume + 写操作：只能原样重发，有 double-write 风险，不自动重试。"""
    monkeypatch.setenv("CC_LARK_WRITE_OP_MARKERS", "spxpay-sgb-va-onboarding")
    bot = _bot()
    session = _session()
    calls = []

    async def fake_run_agent(**kwargs):
        calls.append(kwargs["message"])
        exc = RuntimeError("claude exited with code 1: fetch failed")
        exc.cc_retryable_resume = True  # 瞬时错误但拿不到 session id
        raise exc

    await _run(bot, session, fake_run_agent, text="用 spxpay-sgb-va-onboarding 给客户开户")

    assert len(calls) == 1


async def test_stall_without_session_read_only_retries_original_text():
    """无 session 但只读场景：原样重发用户诉求（fresh 重试）。"""
    bot = _bot()
    session = _session()
    calls = []

    async def fake_run_agent(**kwargs):
        calls.append(kwargs["message"])
        if len(calls) == 1:
            exc = RuntimeError("claude exited with code 1: fetch failed")
            exc.cc_retryable_resume = True
            raise exc
        return "查完了", "sid_new", False

    await _run(bot, session, fake_run_agent, text="帮我查一下余额")

    assert len(calls) == 2
    assert calls[1] == "帮我查一下余额"


async def test_stall_budget_zero_disables_auto_resume(monkeypatch):
    monkeypatch.setenv("CC_LARK_STALL_RETRY_MAX", "0")
    bot = _bot()
    session = _session()
    calls = []

    async def fake_run_agent(**kwargs):
        calls.append(kwargs["message"])
        raise _stall_exc("sid_stall")

    await _run(bot, session, fake_run_agent)

    assert len(calls) == 1


# ── 自动唤醒那一轮没跑成：隔几分钟自动补跑（scheduler.schedule_wake_retry）──────────
# 2026-12-25 20:41 ~/.claude.json 坏了 4 分钟，SGB 值班巡检的唤醒轮正好撞上：那一轮报错，
# 下一次唤醒没人排，靠自己接力的巡检停了两小时才被发现。

_WAKE_PROMPT = scheduler._build_wake_prompt({"minutes": 30, "note": "【值班巡检】跑 patrol.sh，跑完再排下一轮"})
_THREAD_CHAT = "oc_c1:omt_t1"


def _retry_ok():
    return mock.Mock(return_value={"ok": True, "fire_at_local": "12/25 20:48", "attempt": 1, "minutes": 5})


async def test_failed_wake_turn_schedules_a_retry_and_says_so_on_the_card():
    bot = _bot()
    session = _session("sid_previous")
    retry = _retry_ok()
    with mock.patch.object(scheduler, "schedule_wake_retry", retry):
        await _run(bot, session, mock.AsyncMock(side_effect=ClaudeConfigError()), _WAKE_PROMPT, _THREAD_CHAT)

    retry.assert_called_once()
    kw = retry.call_args.kwargs
    assert kw["prompt"] == _WAKE_PROMPT and kw["profile"] == "test"
    assert (kw["chat_id"], kw["thread_id"], kw["anchor_message_id"], kw["user_id"]) == (
        "oc_c1",
        "omt_t1",
        "msg_orig",
        "u1",
    )
    assert "配置" in kw["why"]
    body = bot.feishu.update_card_final.await_args.args[1]
    assert "已排定 12/25 20:48 自动补跑这次唤醒（第 1 次）" in body


async def test_failed_turn_that_is_not_a_wake_schedules_nothing():
    bot = _bot()
    retry = _retry_ok()
    with mock.patch.object(scheduler, "schedule_wake_retry", retry):
        await _run(bot, _session("sid"), mock.AsyncMock(side_effect=RuntimeError("boom")), chat_id=_THREAD_CHAT)
        # 私聊 / 非话题里的唤醒 prompt 也不排：唤醒只在话题里有
        await _run(bot, _session("sid"), mock.AsyncMock(side_effect=RuntimeError("boom")), _WAKE_PROMPT)

    retry.assert_not_called()
    assert "自动补跑" not in bot.feishu.update_card_final.await_args.args[1]


async def test_wake_turn_blocked_for_content_is_not_retried():
    """内容被拦截的，原样再来一遍还是被拦。"""
    bot = _bot()
    session = _session()
    session.runner = "codex"
    retry = _retry_ok()
    with mock.patch.object(scheduler, "schedule_wake_retry", retry):
        await _run(
            bot,
            session,
            mock.AsyncMock(side_effect=IncompleteTaskError(_CODEX_FLAGGED, "sid-flagged")),
            _WAKE_PROMPT,
            _THREAD_CHAT,
        )

    retry.assert_not_called()


async def test_wake_turn_with_write_op_and_no_session_is_not_retried(monkeypatch):
    """没有会话可接的写操作：补跑等于从头重做，可能重复写。有会话可接就照常补跑。"""
    monkeypatch.setenv("CC_LARK_WRITE_OP_MARKERS", "patrol.sh")
    retry = _retry_ok()
    with mock.patch.object(scheduler, "schedule_wake_retry", retry):
        await _run(_bot(), _session(), mock.AsyncMock(side_effect=RuntimeError("boom")), _WAKE_PROMPT, _THREAD_CHAT)
        retry.assert_not_called()
        await _run(
            _bot(),
            _session("sid_previous"),
            mock.AsyncMock(side_effect=RuntimeError("boom")),
            _WAKE_PROMPT,
            _THREAD_CHAT,
        )
        retry.assert_called_once()


async def test_wake_retry_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("CC_LARK_WAKE_RETRY", "0")
    retry = _retry_ok()
    with mock.patch.object(scheduler, "schedule_wake_retry", retry):
        await _run(
            _bot(), _session("sid"), mock.AsyncMock(side_effect=RuntimeError("boom")), _WAKE_PROMPT, _THREAD_CHAT
        )

    retry.assert_not_called()


async def test_wake_retry_exhausted_tells_the_owner_once():
    bot = _bot()
    retry = mock.Mock(return_value={"ok": False, "error": "已自动补跑 3 次", "gave_up": True})
    notify = mock.AsyncMock(return_value=True)
    with (
        mock.patch.object(scheduler, "schedule_wake_retry", retry),
        mock.patch.object(recovery, "notify_owner_account_switch", notify),
    ):
        await _run(bot, _session("sid"), mock.AsyncMock(side_effect=RuntimeError("boom")), _WAKE_PROMPT, _THREAD_CHAT)

    body = bot.feishu.update_card_final.await_args.args[1]
    assert "已自动补跑 3 次仍没跑成，不再自动重排" in body
    notify.assert_awaited_once()
    key, text = notify.await_args.args[1:3]
    assert key == "wake-gave-up:oc_c1:omt_t1"
    assert "接力已中断" in text and "值班巡检" in text and "boom" in text


async def test_wake_retry_not_scheduled_when_one_is_already_pending():
    """那一轮出错前已经自己排好了下一次：不排、卡片上也不提。"""
    bot = _bot()
    retry = mock.Mock(return_value={"ok": False, "error": "本话题已有待触发的唤醒"})
    notify = mock.AsyncMock()
    with (
        mock.patch.object(scheduler, "schedule_wake_retry", retry),
        mock.patch.object(recovery, "notify_owner_account_switch", notify),
    ):
        await _run(bot, _session("sid"), mock.AsyncMock(side_effect=RuntimeError("boom")), _WAKE_PROMPT, _THREAD_CHAT)

    retry.assert_called_once()
    notify.assert_not_awaited()
    assert "唤醒" not in bot.feishu.update_card_final.await_args.args[1]
