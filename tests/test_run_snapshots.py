"""一轮任务从收到消息到收尾的全过程快照：用户看到什么、后端拿到什么、留下什么状态。

从收到消息到收尾卡的全过程；改动分发层时用来保证行为不变。测试台见 run_rig.py。

有意改了行为时重新生成（别带 -n，要单进程写文件），再看 diff 是不是只有想改的那处：

    UPDATE_SNAPSHOTS=1 python -m pytest tests/test_run_snapshots.py
"""

import asyncio
import difflib
import json
import os
import signal
import sys
from pathlib import Path

import pytest

import ask_user
import hot_restart
import resume_store
import run_control
import run_host
from auto_continue import IncompleteTaskError
from claude_runner import ClaudeConfigError
from feishu_client import FeishuClient
from relay import card_actions, restarting, shared, spawning, takeover, tasks
from tests.fake_lark_cards import FakeLark
from tests.fake_lark_cards import client as fake_client
from tests.run_rig import CHAT, OWNER, USER, Rig, lines, said, until

SNAPSHOT_FILE = Path(__file__).parent / "snapshots" / "runs.json"
UPDATE = os.environ.get("UPDATE_SNAPSHOTS") == "1"

CASES = {}


def case(fn=None, **rig_options):
    def add(f):
        CASES[f.__name__] = (f, rig_options)
        return f

    return add(fn) if fn else add


def error(text, **attrs):
    """后端抛的异常，附带的属性和真后端一样（cc_session_id / cc_retryable_resume / cc_account …）。"""
    exc = RuntimeError(text)
    for k, v in attrs.items():
        setattr(exc, k, v)
    return exc


async def answer(run):
    """最普通的一轮。"""
    run.start()
    await run.text("好了。")
    return "好了。"


def failing(exc, *, work=True):
    async def script(run):
        run.start()
        if work:
            await run.tool("Bash", command="make test")
            await run.text("跑到一半")
        raise exc

    return script


# ── 正常结束 ──────────────────────────────────────────────────────────────


@case
async def ok_tools_then_answer(rig):
    async def script(run):
        run.start()
        await run.text("我先看看代码。")
        await run.tool("Read", file_path="/repo/a.py")
        run.later(12)
        await run.tool("Bash", command="pytest -q")
        run.later(75)
        await run.text("\n\n修好了，**测试全过**。")
        run.usage(input_tokens=1200, output_tokens=300, cache_read_input_tokens=50_000, total_cost_usd=0.12)
        return "修好了，**测试全过**。"

    await rig.play(script)


@case
async def ok_plain_answer(rig):
    await rig.play(answer)


@case
async def ok_private_chat(rig):
    await rig.play(answer, private=True)


@case
async def ok_group_without_topic(rig):
    await rig.play(answer, topic="")


@case
async def ok_no_output(rig):
    async def script(run):
        return ""

    await rig.play(script)


@case
async def ok_long_process_is_cut(rig):
    async def script(run):
        await run.text("过程" * 2000)
        await run.tool("Bash", command="ls")
        await run.text("\n\n结论在这")
        return "结论在这"

    await rig.play(script)


@case
async def ok_answer_with_options(rig):
    text = "要哪个方案？\n1. 先修 bug\n2. 先重构"

    async def script(run):
        await run.text(text)
        return text

    await rig.play(script)


@case
async def ok_fake_footer_is_removed(rig):
    async def script(run):
        await run.text("好。\n\n— 📊 上下文 56.4k / 1M (5.6%)")
        return "好。\n\n— 📊 上下文 56.4k / 1M (5.6%)"

    await rig.play(script)


@case
async def ok_session_could_not_be_resumed(rig):
    async def script(run):
        await run.text("新会话的回答")
        return "新会话的回答", "sid-fresh", True

    await rig.play(script)


@case
async def ok_second_turn_resumes_the_session(rig):
    await rig.play(answer)
    await rig.play(answer, text="接着做")


@case(runner="codex")
async def ok_codex_tools_with_call_ids(rig):
    async def script(run):
        run.start()
        await run.tool("Bash", command="sleep 9", _cc_call_id="a")
        run.later(2)
        await run.tool("Bash", command="ls", _cc_call_id="b")
        run.later(3)
        await run.tool("Bash", command="sleep 9", _cc_call_id="a", _cc_call_end=True)
        await run.tool("Bash", command="ls", _cc_call_id="b", _cc_call_end=True)
        run.later(5)
        await run.beat()
        await run.text("都跑完了")
        return "都跑完了"

    await rig.play(script)


@case
async def ok_tool_name_first_then_arguments(rig):
    """有的后端先报工具名、参数后补：同一行改写，不多出一步。"""

    async def script(run):
        run.start()
        await run.tool("Bash")
        await run.tool("Bash", command="ls")
        await run.tool("EnterWorktree", name="wt", frame=False)
        await run.tool("ExitWorktree", frame=False)
        await run.tool("Bash", command="pwd")
        await run.beat()
        return "完"

    await rig.play(script)


# ── 运行中的状态行 ────────────────────────────────────────────────────────


@case
async def live_idle_and_waiting(rig):
    async def script(run):
        run.start()
        run.later(29)
        await run.beat()
        run.later(1)
        await run.beat()
        await run.tool("Bash", command="make", status="completed")
        run.later(3)
        await run.beat()
        await run.tool("Bash", command="make deploy")
        run.later(3700)
        await run.beat()
        await run.text("完")
        return "完"

    await rig.play(script)


@case(runner="maka")
async def live_backend_that_does_not_stream(rig):
    async def script(run):
        run.start()
        run.later(40)
        await run.beat()
        return "整条出来"

    await rig.play(script)


@case
async def live_api_trouble_then_compaction(rig):
    async def script(run):
        run.start()
        await run.status("warn", "API 过载，重试中")
        run.later(8)
        await run.beat()
        await run.status("warn", "API 过载，重试中", frame=False)
        await run.status("compact", "📦 正在压缩上下文")
        run.later(95)
        await run.beat()
        await run.status("clear")
        await run.status("clear", frame=False)
        await run.text("继续")
        run.usage(input_tokens=10, output_tokens=5, _context_window=200_000)
        return "继续"

    await rig.play(script)


# ── 权限模式、旧格式提问 ──────────────────────────────────────────────────


@case
async def plan_mode_in_and_out(rig):
    async def script(run):
        await run.tool("EnterPlanMode", frame=False)
        await run.text("计划：……")
        return "计划：……"

    async def approve(run):
        await run.tool("ExitPlanMode", frame=False)
        return "可以动手了"

    await rig.play(script)
    await rig.play(approve, text="同意")


@case
async def question_shown_on_the_card(rig):
    """接不了提问卡时（没开 stream 输入），问题写在卡上、选项做成按钮。"""

    async def script(run):
        q = {"question": "发到哪个环境？", "options": [{"label": "测试"}, {"label": "正式"}]}
        await run.tool("AskUserQuestion", questions=[q])
        return "等你选"

    async def old_format(run):
        await run.tool("AskUserQuestion", question="继续吗？\n1. 继续\n2. 停")
        return "等你说"

    await rig.play(script)
    await rig.play(old_format, text="再来")


# ── 提问卡 ────────────────────────────────────────────────────────────────

QUESTION = {
    "questions": [{"question": "发到哪个环境？", "header": "环境", "options": [{"label": "测试"}, {"label": "正式"}]}]
}


async def _ask(run):
    run.start(interactive=True)
    got = await run.kw["on_ask_user"](QUESTION)
    run.rig.note("后端拿到回答", got)
    await run.text("收到")
    return "收到"


async def _asked(rig):
    rig.mp.setenv("CLAUDE_PRINT_STREAM_INPUT", "1")
    rig.scripts.append(_ask)
    rig.send("部署一下")
    before = rig.frames
    await until(lambda: rig.run_of() and rig.run_of().pending_ask and rig.frames > before, "提问卡")
    return rig.run_of().pending_ask


@case
async def ask_answered_on_the_card(rig):
    ask_id = await _asked(rig)
    rig.click({"action": "ask_answer", "ask_id": ask_id, "opt": 1}, "om_card2")
    await rig.settle()


@case
async def ask_answered_by_typing(rig):
    await _asked(rig)
    rig.send("正式，但先备份")
    await rig.settle()


@case
async def ask_nobody_answers(rig):
    rig.mp.setattr(ask_user, "ask_timeout", lambda: 0.01)
    rig.mp.setenv("CLAUDE_PRINT_STREAM_INPUT", "1")
    await rig.play(_ask)


@case
async def ask_in_a_private_chat(rig):
    rig.mp.setenv("CLAUDE_PRINT_STREAM_INPUT", "1")
    rig.scripts.append(_ask)
    rig.send("部署一下", private=True)
    await until(lambda: rig.run_of(chat=USER) and rig.run_of(chat=USER).pending_ask and rig.frames, "提问卡")
    rig.send("测试", private=True)
    await rig.settle()


@case
async def ask_card_cannot_be_sent(rig):
    rig.mp.setenv("CLAUDE_PRINT_STREAM_INPUT", "1")
    rig.lark.fail["reply_rich_card"] = [RuntimeError("卡片发不出去")]
    await rig.play(_ask)


@case
async def ask_and_the_task_is_stopped(rig):
    async def script(run):
        run.start(interactive=True)
        asking = asyncio.ensure_future(run.kw["on_ask_user"](QUESTION))
        await run.stopped()
        asking.cancel()  # 真后端也是这样：进程没了就不等回答了
        await asyncio.gather(asking, return_exceptions=True)
        raise error("exit code 1")

    rig.mp.setenv("CLAUDE_PRINT_STREAM_INPUT", "1")
    rig.scripts.append(script)
    rig.send("部署一下")
    await until(lambda: rig.run_of() and rig.run_of().pending_ask and rig.frames, "提问卡")
    rig.send("/stop")
    await rig.settle()


# ── 报错 ──────────────────────────────────────────────────────────────────


@case
async def err_after_some_work(rig):
    await rig.play(failing(error("exit code 1: boom", cc_session_id="sid-crash")))


@case
async def err_before_any_output(rig):
    await rig.play(failing(error("起不来"), work=False), private=True)


@case
async def err_killed_after_long_silence(rig):
    """超时强杀：后端把没动静的进程杀了，抛出来的就是普通异常。"""

    async def script(run):
        run.start()
        await run.tool("Bash", command="tail -f x.log")
        run.later(3600)
        await run.beat()
        run.proc.kill()
        raise error("⏱ 超过 3600s 没有任何输出，已强制结束", cc_session_id="sid-idle")

    await rig.play(script)


@case
async def err_task_incomplete(rig):
    await rig.play(failing(IncompleteTaskError("自动续跑 3 轮后仍有未完成的步骤", "sid-incomplete")))


@case
async def err_claude_config_broken(rig):
    await rig.play(failing(ClaudeConfigError(), work=False))


@case
async def err_flagged_by_upstream(rig):
    await rig.play(failing(error("This content was flagged for possible cybersecurity risk.", cc_session_id="s")))


@case
async def err_lost_interjections_are_listed(rig):
    async def script(run):
        run.start(interactive=True)
        await run.text("在做")
        run.input.lost = ["顺便把 README 也改了"]
        raise error("进程没了")

    await rig.play(script)


# ── 自动重试 / 续跑 ───────────────────────────────────────────────────────

HUNG = "Claude 客户端疑似 hung：600s 无输出"


@case
async def retry_hung_then_ok(rig):
    await rig.play(answer)
    await rig.play(failing(error(HUNG)), answer, text="第二轮")


@case
async def retry_hung_twice(rig):
    await rig.play(failing(error(HUNG)), failing(error(HUNG)))


@case
async def retry_hung_in_a_write_operation(rig):
    rig.mp.setenv("CC_LARK_WRITE_OP_MARKERS", "开户")
    await rig.play(failing(error(HUNG)), text="给客户开户")


@case
async def retry_stream_cut_then_ok(rig):
    async def cut(run):
        run.start(interactive=True)
        await run.tool("Bash", command="make")
        await run.text("半截")
        run.input.lost = ["还要更新日志"]
        raise error("API Error: Connection closed", cc_retryable_resume=True, cc_session_id="sid-cut")

    await rig.play(cut, answer)


@case
async def retry_after_an_answered_interjection(rig):
    """前一个进程答过插话再断的：续跑从头画，不能把旧的回答拼进结论。"""

    async def cut(run):
        run.start(interactive=True)
        await run.text("第一件做完了")
        await run.input.on_turn_result("第一件做完了")
        raise error("API Error: Connection closed", cc_retryable_resume=True, cc_session_id="sid-cut")

    async def again(run):
        run.start(interactive=True)
        await run.text("都做完了")
        await run.input.on_turn_result("都做完了")
        return "都做完了"

    await rig.play(cut, again)


@case
async def retry_stream_cut_until_budget_is_gone(rig):
    cut = failing(error("API Error: 529 overloaded", cc_retryable_resume=True, cc_session_id="sid-cut"))
    await rig.play(cut, cut, cut, cut)


@case
async def retry_stream_cut_in_a_write_operation(rig):
    rig.mp.setenv("CC_LARK_WRITE_OP_MARKERS", "开户")
    cut = error("API Error: Connection closed", cc_retryable_resume=True, cc_session_id="sid-cut")
    await rig.play(failing(cut), answer, text="给客户开户")
    # 连会话都没建起来：原样重发会重复写，直接交回用户
    rig.trace.append("—— 没有会话可接 ——")
    await rig.play(failing(error("API Error: closed", cc_retryable_resume=True)), text="再开户一个", topic="omt_2")


@case
async def retry_stream_cut_without_a_session(rig):
    await rig.play(failing(error("API Error: closed", cc_retryable_resume=True), work=False), answer)


FLAGGED = "API Error: safeguards flagged this message. Try rephrasing or change your model."


@case(default_model="claude-fable-5")
async def model_switched_after_safeguards(rig):
    await rig.play(failing(error(FLAGGED, cc_session_id="sid-flag")), answer)


@case(default_model="claude-fable-5")
async def model_switched_and_flagged_again(rig):
    flagged = failing(error(FLAGGED, cc_session_id="sid-flag"))
    await rig.play(flagged, flagged)


WALL = "Claude Max 用量已达上限：You've hit your session limit · resets 6pm"


@case
async def account_switched_at_the_limit(rig):
    rig.switch_results += [{"switched": "b", "from": "a", "reason": "剩 80%"}]
    await rig.play(failing(error(WALL, cc_account="a", cc_session_id="sid-wall")), answer)


@case
async def account_already_switched_by_someone_else(rig):
    rig.switch_results += [{"switched": "b", "from": "a", "reason": "池里已是它", "kept": True, "tier": "fable"}]
    await rig.play(failing(error(WALL, cc_account="a", cc_tier="fable"), work=False), answer)


@case
async def account_limit_and_nothing_to_switch_to(rig):
    rig.switch_results += [{"switched": None, "reason": "都满了", "current_reset_epoch": rig.clock + 3600}]
    await rig.play(failing(error(WALL, cc_account="a", cc_session_id="sid-wall")))


@case
async def account_login_expired(rig):
    rig.switch_results += [{"switched": "b", "from": "a", "reason": "登录有效"}]
    bad = "Failed to authenticate: OAuth token revoked · Please run /login"
    await rig.play(failing(error(bad, cc_session_id="sid-auth")), failing(error(bad, cc_session_id="sid-auth")))


CODEX_WALL = "You've hit your usage limit. Upgrade to Pro or try again later."


@case(runner="codex")
async def codex_account_switched_at_the_limit(rig):
    rig.switch_results += [{"switched": "c2", "from": "c1", "reason": "剩 60%"}, {"switched": None, "reason": "都满了"}]
    midway = failing(error(CODEX_WALL, cc_account="c1", cc_session_id="thread-1"))
    await rig.play(midway, failing(error(CODEX_WALL, cc_account="c2"), work=False))


@case(runner="codex")
async def codex_model_rejected(rig):
    bad = "The 'gpt-6.3-astra' model is not supported when using Codex with a ChatGPT account."
    await rig.play(failing(error(bad), work=False), answer)


# ── agy：完整过程分页 ─────────────────────────────────────────────────────


@case(runner="agy")
async def agy_full_process_with_options(rig):
    async def script(run):
        await run.text("第一步看日志。\n\n")
        await run.tool("run_command", CommandLine="tail log")
        await run.text("选一个：\n1. 甲\n2. 乙")
        return "选一个：\n1. 甲\n2. 乙"

    await rig.play(script)


@case(runner="agy")
async def agy_error_keeps_the_whole_process(rig):
    await rig.play(failing(error("quota exceeded")))


# ── 点按钮回复 ────────────────────────────────────────────────────────────


@case
async def button_reply_runs_like_a_message(rig):
    """点了答案里的选项：在那张卡下面接着跑；前面有任务在跑就排队。"""
    first = card_actions.handle_button_reply(rig.bot, USER, CHAT, "先修 bug", "om_clicked")
    rig.scripts += [answer, answer, answer]
    await first
    await card_actions.handle_button_reply(rig.bot, USER, USER, "先重构", "om_clicked")
    async with rig.bot._ensure_chat_lock(CHAT):
        waiting = asyncio.ensure_future(card_actions.handle_button_reply(rig.bot, USER, CHAT, "再来", "om_clicked"))
        await until(lambda: any("排队中" in str(x) for x in rig.trace), "排队提示")
    await waiting


@case
async def button_reply_card_cannot_be_sent(rig):
    rig.lark.fail["reply_card"] = [RuntimeError("额度用完")]
    await card_actions.handle_button_reply(rig.bot, USER, CHAT, "先修 bug", "om_clicked")


# ── 停止 ──────────────────────────────────────────────────────────────────


def _until_stopped(*, output=True, interactive=False):
    async def script(run):
        run.start(interactive=interactive)
        if output:
            await run.tool("Bash", command="sleep 999")
            await run.text("做到一半")
        run.rig.ready = True
        await run.stopped()
        # 进程被停之后迟到的东西，不能再上卡
        await run.text("迟到的输出", frame=False)
        await run.tool("Read", file_path="/late", frame=False)
        await run.status("warn", "迟到的状态", frame=False)
        now = run.rig.run_of() or run.rig.run_of(chat=USER)
        await now.on_inject("迟到的插话", False)
        await now.on_note("迟到的说明")
        run.rig.note("停止后卡片内容没再变", lines(now.last_body))
        raise error("exit code -15")

    return script


async def _running(rig, script, **kw):
    rig.ready = False
    rig.scripts.append(script)
    rig.send("跑个长任务", **kw)
    await until(lambda: rig.ready, "开跑")


@case
async def stop_by_command(rig):
    await _running(rig, _until_stopped())
    rig.send("/stop 顺便看看别的")
    await rig.settle()


@case
async def stop_before_any_output(rig):
    await _running(rig, _until_stopped(output=False, interactive=True), private=True)
    rig.send("/stop", private=True)
    await rig.settle()


@case
async def stop_by_the_card_button(rig):
    await _running(rig, _until_stopped())
    rig.click({"action": "stop_run", "cid": CHAT}, "om_card_old")
    rig.click({"action": "stop_run", "cid": CHAT}, "om_card1")
    await rig.settle()
    rig.click({"action": "stop_run", "cid": CHAT}, "om_card1")


@case
async def stop_while_waiting_to_retry(rig):
    async def stop():
        await rig.send("/stop")

    rig.on_sleep = stop
    await rig.play(failing(error("API Error: closed", cc_retryable_resume=True, cc_session_id="sid-cut")))


@case
async def stop_while_the_final_card_is_being_sent(rig):
    """答案已经在写卡片了：停止卡排在后面，不再报 ✅。"""

    async def slow():
        if rig.scripts or rig.lark.hook.pop("update_card_final", None) is None:
            return
        rig.send("/stop")
        await until(lambda: rig.run_of().stop_requested, "停止请求")

    rig.lark.hook["update_card_final"] = slow
    await rig.play(answer)


@case
async def stop_with_nothing_running(rig):
    await rig.play(text="/stop")


# ── 插话 / 改道 / 撤回 / 排队 ─────────────────────────────────────────────


@case
async def inject_steer_and_recall(rig):
    async def script(run):
        run.start(interactive=True)
        await run.text("做第一件事")
        run.rig.ready = True
        await until(lambda: getattr(run.rig, "all_sent", False), "插话都发完")
        await run.input.on_turn_result("第一件做完了")
        await run.text("\n\n改做第二件")
        await run.input.on_turn_result("第二件也做完了")
        return "第二件也做完了"

    await _running(rig, script)
    await rig.send("顺便改下文档", mid="om_said")
    await rig.recall("om_said")
    await rig.send("! 别改了，先发版")
    rig.all_sent = True
    await rig.settle()


@case
async def steer_when_the_process_takes_no_input(rig):
    """插不进去的后端：停掉当前任务，按新指令续跑。"""
    await _running(rig, _until_stopped())
    rig.scripts.append(answer)
    rig.send("！改成先发版")
    await rig.settle()


@case
async def message_waits_its_turn(rig):
    async def script(run):
        run.start()
        await run.text("第一条在跑")
        run.rig.ready = True
        await until(lambda: any("排队" in str(x) for x in run.rig.trace), "第二条说在排队")
        return "第一条好了"

    await _running(rig, script)
    rig.scripts.append(answer)
    rig.send("第二条")
    await rig.settle()


@case
async def queue_full_then_runs(rig):
    rig.gate.limit = 1
    await rig.gate.acquire()
    rig.scripts.append(answer)
    rig.send("排个队")
    await until(lambda: rig.gate.waiting, "排队")
    rig.gate.release()
    await rig.settle()


@case
async def queue_full_and_stopped(rig):
    rig.gate.limit = 1
    await rig.gate.acquire()
    rig.send("排个队")
    await until(lambda: rig.gate.waiting, "排队")
    rig.send("/stop")
    await rig.settle()
    rig.gate.release()


@case
async def queue_full_for_too_long(rig):
    rig.gate.limit, rig.gate.max_wait = 1, 0.01
    await rig.gate.acquire()
    await rig.play(text="排个队")
    rig.gate.release()


@case
async def queue_full_and_now_starts_it(rig):
    """排队中的那条：在它的话题里发 /now 就不等了，机器并发满着也照跑。"""
    rig.gate.limit, rig.gate.extra = 1, 1
    await rig.gate.acquire()
    rig.scripts.append(answer)
    rig.send("停几个任务")
    await until(lambda: rig.gate.waiting, "排队")
    await rig.send("/now")
    await rig.settle()
    rig.note("那一轮是在并发满着的时候跑完的", rig.gate.describe())
    rig.gate.release()


@case
async def now_runs_without_queueing(rig):
    """`/now <指令>`：并发满着，这条也不排队。"""
    rig.gate.limit, rig.gate.extra = 1, 1
    await rig.gate.acquire()
    await rig.play(answer, text="/now 停几个任务")
    assert not any("排队中" in str(x) for x in rig.trace)
    rig.gate.release()


@case
async def now_with_nothing_queued(rig):
    await rig.send("/now")
    await rig.settle()


@case
async def person_is_not_stuck_behind_subtasks(rig):
    """机器自己起的任务把它那一份占满了：再派的排队，人发的消息照常马上跑。"""
    rig.gate.limit, rig.gate.reserved = 2, 1
    await rig.gate.acquire()  # 一个正在跑的子任务
    sub = asyncio.ensure_future(
        spawning.handle_spawn(
            rig.bot,
            user_id=USER,
            chat_id_raw="oc_group",
            thread_id="omt_sub",
            anchor_message_id="om_sub",
            prompt="再派一个子任务",
        )
    )
    rig.tasks.append(sub)
    await until(lambda: rig.gate.waiting, "子任务排队")
    rig.scripts.append(answer)
    await rig.send("人发的")
    rig.note("人发的跑完了，子任务还在排", rig.gate.describe())
    rig.scripts.append(answer)
    rig.gate.release()
    await rig.settle()


# ── 占位卡 ────────────────────────────────────────────────────────────────


@case
async def placeholder_cannot_be_sent(rig):
    rig.lark.fail["reply_card"] = [RuntimeError("额度用完")]
    await rig.play()


@case
async def placeholder_becomes_a_hint_when_there_is_nothing_to_do(rig):
    await rig.play(text="")
    rig.lark.fail["list_thread_messages"] = [RuntimeError("99991672 no permission")]
    await rig.play(text="")


@case
async def history_unreadable_but_still_runs(rig):
    rig.lark.fail["list_thread_messages"] = [RuntimeError("timeout")]
    await rig.play(answer)


@case
async def history_is_put_in_front_of_the_message(rig):
    """话题里没读过的消息拼在前面；只 @ 没正文时，就靠它们判断要做什么。"""
    rig.lark.history = [said("om_h1", "昨天的构建又红了")]
    await rig.play(answer)
    rig.lark.history = [*rig.lark.history, said("om_user1", "帮我看看"), said("om_h2", "日志在群文件里")]
    await rig.play(answer, text="")


@case
async def history_of_a_plain_group(rig):
    rig.lark.history = [said("om_h1", "谁来看下这个报错")]
    await rig.play(answer, text="", topic="")


# ── 一条消息又切换又执行 ──────────────────────────────────────────────────


@case
async def shortcut_switches_then_runs(rig):
    await rig.play(answer, text="/sonnet 帮我看看")
    await rig.play(answer, text="/high 再仔细看看")


@case
async def shortcut_not_available_here(rig):
    """切不了就明说，不按错的模型跑。"""
    await rig.play(text="/flash 帮我看看")
    await rig.play(text="/flash 帮我看看", private=True)

    async def broken(*_a, **_kw):
        raise RuntimeError("会话文件写不进")

    rig.mp.setattr(rig.bot.store, "set_effort", broken)
    await rig.play(text="/high 帮我看看")


# ── 终态卡写不上 ──────────────────────────────────────────────────────────


@case
async def final_card_fails_then_plain_text(rig):
    rig.lark.fail["update_card_final"] = [RuntimeError("卡片太大")]
    await rig.play(answer)


@case
async def final_card_and_text_both_fail(rig):
    rig.lark.fail["update_card_final"] = [RuntimeError("卡片太大")]
    rig.lark.fail["reply_text"] = [RuntimeError("额度用完")]
    await rig.play(answer)


@case
async def card_withdrawn_while_running(rig):
    gone = RuntimeError("The message was withdrawn.")
    gone.code = 230011
    rig.lark.fail["update_card_final"] = [gone]
    await rig.play(answer)


# ── 重启 ──────────────────────────────────────────────────────────────────


class Execd(BaseException):
    """替身 execve：真的不返回，这里抛出去让测试接住。"""


@case
async def restart_cold_interrupts_the_run(rig):
    import command_handlers.supervisor as sup

    rig.mp.setattr(sup, "restart_strategy", lambda: "systemd")
    rig.mp.setattr(sup, "trigger_restart", lambda: rig.note("触发重启", _resume_records()))
    await _running(rig, _until_stopped())
    await rig.send("/restart cold", user=OWNER)
    await rig.settle()


@case
async def restart_cold_with_one_still_queued(rig):
    """在跑的和排队的一起被重启打断：都留下续跑记录，排队的那条标明从头执行。"""
    import command_handlers.supervisor as sup

    rig.mp.setattr(sup, "restart_strategy", lambda: "systemd")
    rig.mp.setattr(sup, "trigger_restart", lambda: rig.note("触发重启", _resume_records()))
    rig.gate.limit = 1
    await _running(rig, _until_stopped())
    rig.send("排队的任务", topic="omt_2")
    await until(lambda: rig.gate.waiting, "排队")
    await rig.send("/restart cold", user=OWNER)
    await rig.settle()


def _resume_records():
    return [{k: v for k, v in sorted(r.items()) if k != "key"} for r in resume_store.load_all()]


@case
async def restart_hot_hands_over_and_takes_back(rig):
    """交接包是新旧两份代码之间的约定：格式不能变，变了回滚就接不住。"""
    rig.mp.setenv("CC_LARK_HOT_RESTART", "1")
    handoffs = []

    def exec_self(path, _flush):
        handoffs.append(path)
        packed = json.loads(Path(path).read_text(encoding="utf-8"))
        assert packed.pop("pid") == os.getpid()
        rig.note("交接包", packed)
        raise Execd

    rig.mp.setattr(hot_restart, "exec_self", exec_self)

    async def before(run):
        proc = run_host.HostedProcess.__new__(run_host.HostedProcess)
        proc._returncode = None
        proc.hot_snapshot = lambda: {"kind": "claude", "host_dir": "/host/1", "offset": 42}
        run.start(interactive=True, proc=proc)
        await run.tool("Read", file_path="/repo/a.py", status="completed")
        await run.tool("Bash", command="make", _cc_call_id="c1")
        await run.text("做到一半")
        await run.status("compact", "📦 正在压缩上下文")
        run.usage(input_tokens=7)
        run.later(20)
        run.rig.ready = True
        await asyncio.Event().wait()

    await _running(rig, before)
    with pytest.raises(Execd):
        await rig.send("/restart", user=OWNER)

    # 旧进程到此为止：不跑任何收尾
    old = rig.tasks[0]
    kept = Path(os.environ["CC_LARK_RESUME_STORE"]).read_text(encoding="utf-8")
    mark = len(rig.trace)
    old.cancel()
    await asyncio.gather(old, return_exceptions=True)
    del rig.trace[mark:]
    Path(os.environ["CC_LARK_RUNS_LOG"]).unlink()
    Path(os.environ["CC_LARK_RESUME_STORE"]).write_text(kept, encoding="utf-8")

    rig.note("—— 新进程 ——")
    rig.tasks.clear()
    rig.bot.active_runs._runs.clear()
    rig.bot.chat_locks.clear()
    rig.reset()
    rig.mp.setattr(run_host, "inspect", lambda _d: "running")
    rig.mp.setattr(run_host, "sweep", lambda keep: [])

    async def after(run):
        run.start(interactive=True)
        await run.tool("Bash", command="make", _cc_call_id="c1", _cc_call_end=True)
        await run.text("，接着做完了")
        return "做到一半，接着做完了", "sid-1", False

    rig.scripts.append(after)
    rig.note("接回来的", len(await takeover.adopt_handoff(handoffs[0])))
    await rig.settle()


@case
async def restart_hot_takes_back_every_part_of_the_card(rig):
    """交接包里每一样展示状态都要接得回来（字段是手写的，等于钉死旧版本交来的格式）。"""
    await rig.bot.store.set_permission_mode(USER, CHAT, "plan")
    display = {
        "accumulated": "先问一句",
        "tool_history": ["🔧 **执行命令：** `make`"],
        "tool_full": ["🔧 **执行命令：** `make all`"],
        "tool_idents": [["bash", "make all"]],
        "ask_options": [["甲方案", "甲"], ["乙方案", "乙"]],
        "plan_exited": True,
        "final_usage": {"input_tokens": 30_000},
        "turn_results": ["第一轮的回答"],
        "run_t0": rig.clock - 100,
        "start_ts": rig.clock - 50,
        "first_output_ts": rig.clock - 90,
        "current_tool": ["Bash", "make all", rig.clock - 40],
        "compact_s": 12.0,
        "compact_n": 1,
    }
    record = {
        "profile": "main",
        "user_id": USER,
        "chat_id": CHAT,
        "is_group": True,
        "thread_id": "omt_topic",
        "anchor": "om_a",
        "card_msg_id": "om_kept",
        "prompt": "干活",
        "resume_key": "rk",
        "runner": {"kind": "claude", "host_dir": "/host/1", "offset": 1},
        "display": display,
    }
    rig.mp.setattr(run_host, "inspect", lambda _d: "running")
    rig.mp.setattr(run_host, "sweep", lambda keep: [])

    async def after(run):
        run.start(interactive=True)
        await run.beat()
        await run.tool("Bash", command="make all", _cc_call_id="c9", _cc_call_end=True)
        await run.input.on_turn_result("第二轮的回答")
        return "第二轮的回答"

    rig.scripts.append(after)
    await takeover.adopt_handoff(hot_restart.write_handoff([record]))
    await rig.settle()


@case
async def restart_gate_when_auto_resume_is_off(rig):
    rig.mp.setenv("CC_LARK_RESUME_AFTER_RESTART", "0")
    rig.mp.setattr(shared, "restart_in_progress", True)
    await rig.play(text="赶上重启的消息")


@case
async def restart_keeps_what_has_not_started(rig):
    """收到了、还没开跑（卡在重启闸门前）：落盘的那条就是重启后接着跑的依据。"""
    rig.mp.setattr(shared, "restart_in_progress", True)
    rig.scripts.append(answer)
    rig.send("赶上重启的消息")
    await until(lambda: any("几秒后自动开始" in str(x) for x in rig.trace), "提示")
    keys = restarting._save_pending_starts()
    rig.note("落盘", _resume_records())
    restarting._forget_pending_starts(keys)
    rig.mp.setattr(shared, "restart_in_progress", False)
    await rig.settle()


# ── 派活、回报、唤醒续接 ──────────────────────────────────────────────────


@case
async def dispatch_reports_back_and_wakes_the_parent(rig):
    """父话题派两个子任务：各自开话题跑，一好一坏，齐了之后父话题带着结果续上原来的会话。"""

    async def parent(run):
        for title in ("查日志", "跑压测"):
            got = await tasks.dispatch_task(
                rig.bot,
                user_id=USER,
                group_chat_id="oc_group",
                title=title,
                prompt=f"{title}，写个结论",
                parent_thread="omt_topic",
                parent_anchor="om_user1",
                effort="high",
                cap=7,
            )
            rig.note("dispatch_task 返回", got)
        await run.text("派出去了")
        return "派出去了", "sid-parent", False

    async def child(run):
        if "压测" in run.kw["message"]:
            raise error("机器连不上")
        await run.text("日志没问题")
        return "日志没问题", "sid-child", False

    async def wrap_up(run):
        await run.text("汇总：一好一坏")
        return "汇总：一好一坏", "sid-parent", False

    # 子任务一个一个跑，记录的先后才稳定
    rig.gate.limit = 1
    await rig.play(parent, child, child, wrap_up)


# ── 比快照 ────────────────────────────────────────────────────────────────


@pytest.fixture
def _env(monkeypatch, tmp_path):
    monkeypatch.setattr(run_control, "THREAD_SHARED_SESSION", True)
    return monkeypatch, tmp_path


SNAPSHOTS = {} if UPDATE else json.loads(SNAPSHOT_FILE.read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", CASES)
async def test_run(name, _env):
    fn, options = CASES[name]
    rig = Rig(*_env, **options)
    await fn(rig)
    assert not rig.scripts, "剧本没用完"
    text = json.dumps(await rig.outcome(), ensure_ascii=False, indent=1, sort_keys=True, default=str)
    for raw, shown in rig.names.items():
        text = text.replace(raw, shown)
    got = json.loads(text)
    if UPDATE:
        SNAPSHOTS[name] = got
        ordered = {k: SNAPSHOTS[k] for k in CASES if k in SNAPSHOTS}
        SNAPSHOT_FILE.write_text(json.dumps(ordered, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        return
    if got != SNAPSHOTS[name]:
        was, now = (
            json.dumps(x, ensure_ascii=False, indent=1, sort_keys=True).split("\n") for x in (SNAPSHOTS[name], got)
        )
        pytest.fail("和快照不一样：\n" + "\n".join(difflib.unified_diff(was, now, "快照", "现在", lineterm="", n=2)))


def test_every_snapshot_has_a_case():
    assert set(SNAPSHOTS) == set(CASES)


# ── 接上真的 FeishuClient / 真的进程，再走一遍 ────────────────────────────


@pytest.fixture
def lark_(monkeypatch):
    monkeypatch.delenv("LARK_CARD_MODE", raising=False)
    monkeypatch.setattr(FeishuClient._retry_with_backoff, "__defaults__", (3, 0.0))
    return FakeLark()


def _use_real_client(rig, lark_, **kw):
    """卡片更新走真的 FeishuClient（下面是假 Lark），其余照旧。"""
    client = fake_client(lark_, **kw)

    async def update_card(mid, content, *, card=None, retry=True):
        await client.update_card(mid, content, card=card, retry=retry)
        if not retry:
            rig.frames, rig.beats = rig.frames + 1, 0

    rig.lark.update_card = update_card
    rig.lark.update_card_final = client.update_card_final
    return client


async def test_run_falls_back_from_cardkit_to_patch(_env, lark_, monkeypatch):
    """CardKit 用不了（没权限）：这一轮改用 PATCH，运行中的帧和终态卡都照样上。"""
    monkeypatch.setenv("LARK_CARDKIT", "main")
    lark_.fail["convert"] = [(99991672, "no permission")] * 9
    rig = Rig(*_env)
    _use_real_client(rig, lark_)
    await rig.play(answer)
    assert "put" not in lark_.calls and lark_.calls.count("patch") >= 2
    assert "已完成" in lark_.shown and "好了。" in lark_.shown


async def test_final_card_is_confirmed_when_an_old_frame_lands_late(_env, lark_, monkeypatch):
    """收尾后旧帧才落地，把 ✅ 盖回「运行中」：确认写再盖回来。"""
    monkeypatch.setenv("LARK_CARDKIT", "off")
    rig = Rig(*_env)
    _use_real_client(rig, lark_, confirm=5.0)
    running = []

    async def old_frame_lands():  # 确认写等着的那几秒里
        assert "已完成" in lark_.shown
        lark_.shown = running[0]

    rig.on_sleep = old_frame_lands

    async def script(run):
        await run.text("好了。")
        running.append(lark_.shown)
        return "好了。"

    await rig.play(script)
    assert "运行中" in running[0] and "已完成" in lark_.shown


async def test_stop_kills_a_process_that_ignores_sigterm(_env, monkeypatch):
    """停不下来的进程要强杀，停止卡照样写上。"""
    rig = Rig(*_env)
    code = (
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ok', flush=True); time.sleep(600)"
    )
    procs = []

    async def script(run):
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", code, stdout=asyncio.subprocess.PIPE, start_new_session=True
        )
        procs.append(proc)
        assert await proc.stdout.readline() == b"ok\n"
        run.start(proc=proc)
        rig.ready = True
        await proc.wait()
        raise error("exit code -9")

    await _running(rig, script)
    rig.send("/stop")
    await rig.settle()
    assert procs[0].returncode == -signal.SIGKILL
    assert rig.lark.cards["om_card1"] == "⏹ 已停止当前任务（尚无输出）"
