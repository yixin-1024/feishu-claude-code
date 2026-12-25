"""CLI 压缩上下文时，卡片上要说一声，runs.jsonl 也要记下来。

线上 2026-12-20 ~ 22 三天：自动压缩 88 次（上下文到 37 万 token 左右触发），中位 89 秒、
最长 212 秒。压缩期间流里一个字都不出，卡片只有「⏳ 思考中...」加「⚠️ 无输出 2m」，
看着像卡死；排在开口之前时首响多出 1~3 分钟（12-23 00:41 那轮唤醒首响 68.5s 就是它），
runs.jsonl 里看不出原因。

事件格式以 claude-agent-sdk 的 SDKStatusMessage / SDKCompactBoundaryMessage 为准。
"""

import asyncio
import json
import os
import sys
import time
from unittest import mock

os.environ.setdefault("FEISHU_APP_ID", "test-app-id")
os.environ.setdefault("FEISHU_APP_SECRET", "test-app-secret")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import agent_runner
import dispatcher
from bot_config import Profile
from bot_instance import BotInstance
from claude_runner import COMPACTING_LABEL, run_claude
from relay import resume_records, run_entry, run_text

# ── runner：把 CLI 的事件翻成 on_status ─────────────────────────────


class _Stdin:
    def write(self, data: bytes):
        pass

    async def drain(self):
        return None

    def close(self):
        pass


class _Stdout:
    def __init__(self, lines):
        self._lines = list(lines)

    async def readline(self):
        return self._lines.pop(0) if self._lines else b""


class _Stderr:
    async def read(self):
        return b""


class _Proc:
    returncode = 0

    def __init__(self, events):
        self.stdin = _Stdin()
        self.stdout = _Stdout((json.dumps(e) + "\n").encode() for e in events)
        self.stderr = _Stderr()

    async def wait(self):
        return 0

    def kill(self):
        pass


_INIT = {"type": "system", "subtype": "init", "session_id": "sid_1"}
_REQUESTING = {"type": "system", "subtype": "status", "status": "requesting", "session_id": "sid_1"}
_COMPACTING = {"type": "system", "subtype": "status", "status": "compacting", "session_id": "sid_1"}
_BOUNDARY = {
    "type": "system",
    "subtype": "compact_boundary",
    "session_id": "sid_1",
    "compact_metadata": {"trigger": "auto", "pre_tokens": 367305, "post_tokens": 61000, "duration_ms": 89000},
}
_COMPACT_OK = {
    "type": "system",
    "subtype": "status",
    "status": None,
    "compact_result": "success",
    "session_id": "sid_1",
}
_RESULT = {"type": "result", "session_id": "sid_1", "result": "好了"}


def _text(chunk):
    return {
        "type": "stream_event",
        "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": chunk}},
    }


def _run_events(monkeypatch, events):
    """跑一遍 print 后端，返回 (按先后记下的回调, 最终文本)。"""
    monkeypatch.setenv("CLAUDE_RUNNER", "print")
    proc = _Proc(events)

    async def fake_exec(*_a, **_k):
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    seen = []

    async def on_status(level, label):
        seen.append(("status", level, label))

    async def on_text(chunk):
        seen.append(("text", chunk))

    async def on_tool(name, inp):
        seen.append(("tool", name))

    text, _sid, _ = asyncio.run(run_claude("hi", on_status=on_status, on_text_chunk=on_text, on_tool_use=on_tool))
    return seen, text


def _statuses(seen):
    return [x[1:] for x in seen if x[0] == "status"]


def test_compaction_is_reported_from_start_to_boundary(monkeypatch):
    seen, text = _run_events(
        monkeypatch, [_INIT, _COMPACTING, _BOUNDARY, _COMPACT_OK, _REQUESTING, _text("好了"), _RESULT]
    )
    assert seen == [("status", "compact", COMPACTING_LABEL), ("status", "clear", ""), ("text", "好了")]
    assert text == "好了"


def test_repeated_compacting_status_reports_once(monkeypatch):
    seen, _ = _run_events(
        monkeypatch, [_INIT, _COMPACTING, _COMPACTING, _COMPACTING, _BOUNDARY, _text("好了"), _RESULT]
    )
    assert _statuses(seen) == [("compact", COMPACTING_LABEL), ("clear", "")]


def test_requesting_during_compaction_does_not_end_it(monkeypatch):
    """压缩本身也要发请求：中途来一条 requesting 不能把提示收掉。"""
    seen, _ = _run_events(
        monkeypatch, [_INIT, _COMPACTING, _REQUESTING, _REQUESTING, _BOUNDARY, _text("好了"), _RESULT]
    )
    assert seen == [("status", "compact", COMPACTING_LABEL), ("status", "clear", ""), ("text", "好了")]


def test_status_with_compact_result_ends_it_without_a_boundary(monkeypatch):
    failed = {
        "type": "system",
        "subtype": "status",
        "status": "requesting",
        "compact_result": "failed",
        "compact_error": "boom",
        "session_id": "sid_1",
    }
    seen, _ = _run_events(monkeypatch, [_INIT, _COMPACTING, failed, _text("好了"), _RESULT])
    assert _statuses(seen) == [("compact", COMPACTING_LABEL), ("clear", "")]
    assert seen.index(("status", "clear", "")) < seen.index(("text", "好了"))


def test_first_output_ends_it_when_closing_events_never_come(monkeypatch):
    seen, _ = _run_events(monkeypatch, [_INIT, _COMPACTING, _REQUESTING, _text("好了"), _RESULT])
    assert seen == [("status", "compact", COMPACTING_LABEL), ("status", "clear", ""), ("text", "好了")]


def test_tool_call_ends_it_when_closing_events_never_come(monkeypatch):
    tool_start = {
        "type": "stream_event",
        "event": {"type": "content_block_start", "content_block": {"type": "tool_use", "name": "Bash"}},
    }
    seen, _ = _run_events(monkeypatch, [_INIT, _COMPACTING, tool_start, _RESULT])
    assert seen[:3] == [("status", "compact", COMPACTING_LABEL), ("status", "clear", ""), ("tool", "Bash")]


def test_result_ends_it_when_nothing_else_does(monkeypatch):
    """/compact 这种整轮只做压缩的：没有正文，result 来了也要收掉。"""
    seen, _ = _run_events(monkeypatch, [_INIT, _COMPACTING, _RESULT])
    assert _statuses(seen) == [("compact", COMPACTING_LABEL), ("clear", "")]


def test_ordinary_turn_reports_no_status(monkeypatch):
    seen, _ = _run_events(monkeypatch, [_INIT, _REQUESTING, _text("你"), _REQUESTING, _text("好"), _RESULT])
    assert _statuses(seen) == []


def test_runner_without_status_callback_still_runs(monkeypatch):
    monkeypatch.setenv("CLAUDE_RUNNER", "print")
    proc = _Proc([_INIT, _COMPACTING, _BOUNDARY, _text("好了"), _RESULT])

    async def fake_exec(*_a, **_k):
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    text, sid, _ = asyncio.run(run_claude("hi"))
    assert (text, sid) == ("好了", "sid_1")


# ── 热重启接管的任务 ───────────────────────────────────────────────
# 12-23 20:23 热重启后接管的 13 个任务里有 8 次压缩（会话记录里的 compact_boundary），
# 日志里一条「开始压缩」都没有：run_claude 的接管分支没把 on_status 传下去。接管的又都是
# 跑了一两个小时的长任务，正是压缩最勤的那批。

# 真实流里压缩期间每 30 秒再来一条 compacting，带已经写出的摘要字数
_COMPACTING_30S = {
    "type": "system",
    "subtype": "status",
    "status": "compacting",
    "compact_output_chars": 4161,
    "session_id": "sid_1",
}


class _SpoolStdout:
    """托管进程的输出：和 run_host 的读取器一样，每交出一行就推进 offset。"""

    def __init__(self, lines):
        self._lines = list(lines)
        self.offset = 0

    async def readline(self):
        if not self._lines:
            return b""
        line = self._lines.pop(0)
        self.offset += len(line)
        return line


def _adopt_events(monkeypatch, before, after):
    """旧进程已经读过 before，热重启后新进程接管、从头重放。返回接管后收到的回调。"""
    import run_host

    monkeypatch.setenv("CLAUDE_RUNNER", "print")
    lines = [(json.dumps(e) + "\n").encode() for e in list(before) + list(after)]
    offset = sum(len(x) for x in lines[: len(before)])
    proc = _Proc([])
    proc.stdout = _SpoolStdout(lines)

    async def fake_attach(run_dir, kind):
        return proc

    monkeypatch.setattr(run_host, "attach", fake_attach)
    seen = []

    async def on_status(level, label):
        seen.append(("status", level, label))

    async def on_text(chunk):
        seen.append(("text", chunk))

    adopt = {
        "kind": "claude",
        "host_dir": "/nonexistent/claude-x",
        "offset": offset,
        "session_id": "sid_1",
        "stream_input": False,
        "elapsed": 3600.0,
        "deadline_in": 600.0,
    }
    asyncio.run(run_claude("hi", on_status=on_status, on_text_chunk=on_text, adopt=adopt))
    return seen


def test_adopted_run_reports_a_compaction_that_starts_after_the_restart(monkeypatch):
    seen = _adopt_events(
        monkeypatch,
        before=[_INIT, _text("旧进程已经显示过的")],
        after=[_COMPACTING, _COMPACTING_30S, _COMPACT_OK, _BOUNDARY, _text("好了"), _RESULT],
    )
    assert seen == [("status", "compact", COMPACTING_LABEL), ("status", "clear", ""), ("text", "好了")]


def test_restart_in_the_middle_of_a_compaction_keeps_the_notice(monkeypatch):
    """热重启正好落在压缩中途：重放不回调，接管完要补报一次，压完照常收掉。"""
    seen = _adopt_events(
        monkeypatch,
        before=[_INIT, _text("旧进程已经显示过的"), _COMPACTING],
        after=[_COMPACTING_30S, _COMPACT_OK, _BOUNDARY, _text("好了"), _RESULT],
    )
    assert seen == [("status", "compact", COMPACTING_LABEL), ("status", "clear", ""), ("text", "好了")]


def test_compaction_finished_before_the_restart_is_not_reported_again(monkeypatch):
    seen = _adopt_events(
        monkeypatch,
        before=[_INIT, _COMPACTING, _COMPACTING_30S, _COMPACT_OK, _BOUNDARY, _text("旧的")],
        after=[_text("好了"), _RESULT],
    )
    assert seen == [("text", "好了")]


# ── dispatcher：卡片 footer + runs.jsonl ────────────────────────────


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
    active_run.pending_ask = ""
    bot.active_runs.start_run.return_value = active_run
    bot.store = mock.MagicMock()
    bot.store.on_agent_response = mock.AsyncMock()
    return bot


def _session():
    return mock.Mock(
        session_id=None,
        model="claude-opus-5[1m]",
        effort=None,
        cwd="/tmp",
        permission_mode="bypassPermissions",
        runner="claude",
    )


async def _run(bot, fake_run_agent):
    with mock.patch.object(agent_runner, "run_agent", fake_run_agent):
        await run_entry.run_and_display(
            bot,
            user_id="u1",
            chat_id="c1",
            is_group=True,
            text="接着干",
            card_msg_id="card_id_1",
            session=_session(),
            notify_msg_id="msg_orig",
        )


def _frames(bot):
    """运行中推上去的每一帧的文字版。"""
    return [c.args[1] for c in bot.feishu.update_card.await_args_list if len(c.args) > 1]


def _runs_rows():
    with open(os.environ["CC_LARK_RUNS_LOG"], encoding="utf-8") as f:
        return [json.loads(x) for x in f.read().strip().splitlines()]


async def test_card_says_compacting_instead_of_no_output(monkeypatch, next_frame):
    bot = _bot()
    marks = {}
    real_time = time.time
    skew = [0.0]
    monkeypatch.setattr(time, "time", lambda: real_time() + skew[0])

    async def fake_run_agent(**kwargs):
        await kwargs["on_status"]("compact", COMPACTING_LABEL)
        await next_frame()
        marks["start"] = len(_frames(bot))
        skew[0] += 95  # 压了一分半，期间一个字没出
        await kwargs["on_status"]("compact", COMPACTING_LABEL)  # 重复上报不重置计时
        await kwargs["on_tool_use"]("Bash", {"command": "true", "status": "completed"})  # 借它推一帧
        await next_frame()
        marks["mid"] = len(_frames(bot))
        await kwargs["on_status"]("clear", "")
        await next_frame()
        marks["end"] = len(_frames(bot))
        await kwargs["on_text_chunk"]("好了")
        return "好了", "sid_1", False

    await _run(bot, fake_run_agent)

    frames = _frames(bot)
    assert COMPACTING_LABEL in frames[marks["start"] - 1], frames[marks["start"] - 1]
    during = frames[marks["mid"] - 1]
    assert COMPACTING_LABEL in during, during
    assert "🚦" not in during, "压缩不是异常，不挂限流 / 过载那个图标"
    assert "1m35s" in during, "重复上报同一个状态不该把计时清零"
    after = frames[marks["end"] - 1]  # 压完推的那一帧：提示收掉
    assert COMPACTING_LABEL not in after, after

    row = _runs_rows()[-1]
    assert 94 <= row["compact_s"] <= 97, row
    assert row["ok"] is True


async def test_idle_warning_is_hidden_while_compacting(monkeypatch, next_frame):
    """压缩超过 30 秒：footer 只留压缩计时，不再叠一条「⚠️ 无输出」。"""
    bot = _bot()
    real_time = time.time
    skew = [0.0]
    monkeypatch.setattr(time, "time", lambda: real_time() + skew[0])
    marks = {}

    async def fake_run_agent(**kwargs):
        skew[0] += 40
        await kwargs["on_status"]("warn", "API 过载")  # 对照：别的状态照旧报无输出
        await next_frame()
        marks["warn"] = len(_frames(bot))
        await kwargs["on_status"]("clear", "")
        await kwargs["on_status"]("compact", COMPACTING_LABEL)
        await next_frame()
        skew[0] += 40
        await kwargs["on_status"]("clear", "")
        return "好了", "sid_1", False

    async def fake_update_card(card_id, content, **_k):
        if COMPACTING_LABEL in content:
            marks.setdefault("compact_frames", []).append(content)

    bot.feishu.update_card = mock.AsyncMock(side_effect=fake_update_card)

    await _run(bot, fake_run_agent)

    warn_frame = [c.args[1] for c in bot.feishu.update_card.await_args_list][marks["warn"] - 1]
    assert "🚦 API 过载" in warn_frame and "⚠️ 无输出" in warn_frame, warn_frame
    assert marks.get("compact_frames"), "压缩开始时应推一帧"
    for frame in marks["compact_frames"]:
        assert "⚠️ 无输出" not in frame and "等待模型回复" not in frame, frame


async def test_runs_log_has_zero_compact_seconds_for_ordinary_turn():
    bot = _bot()

    async def plain(**kwargs):
        await kwargs["on_text_chunk"]("好了")
        return "好了", "sid_2", False

    await _run(bot, plain)
    assert _runs_rows()[-1]["compact_s"] == 0.0


async def test_unfinished_compaction_still_counts_when_run_fails(monkeypatch):
    """压到一半进程没了：已经花掉的时间照样记。"""
    bot = _bot()
    real_time = time.time
    skew = [0.0]
    monkeypatch.setattr(time, "time", lambda: real_time() + skew[0])

    async def dies(**kwargs):
        await kwargs["on_status"]("compact", COMPACTING_LABEL)
        skew[0] += 50
        raise RuntimeError("boom")

    monkeypatch.setattr(dispatcher, "_AUTO_RETRY_MAX", 0, raising=False)
    await _run(bot, dies)
    row = _runs_rows()[-1]
    assert row["ok"] is False
    assert 49 <= row["compact_s"] <= 52, row


# ── 跑完之后：压了几次、花了多久要留痕 ──────────────────────────────
# 2026-12-23 夜 research（压缩线 100k）一轮 30 分钟压了 7 次、22 分钟在压缩：压完上下文
# 已有 7~9 万，离线只剩一两次工具调用。压缩期间卡片有提示，跑完的卡片上却一点痕迹没有。


def _final_text(bot) -> str:
    return bot.feishu.update_card_final.await_args.args[1]


def _skewed_clock(monkeypatch):
    real_time = time.time
    skew = [0.0]
    monkeypatch.setattr(time, "time", lambda: real_time() + skew[0])
    return skew


async def test_finished_card_says_how_much_of_the_turn_went_to_compacting(monkeypatch):
    bot = _bot()
    skew = _skewed_clock(monkeypatch)

    async def thrashing(**kwargs):
        for took in (152, 170, 201):
            await kwargs["on_status"]("compact", COMPACTING_LABEL)
            skew[0] += took
            await kwargs["on_status"]("compact", COMPACTING_LABEL)  # 30 秒一条的重复上报不算新的一次
            await kwargs["on_status"]("clear", "")
            skew[0] += 40
        kwargs["on_usage"](
            {
                "input_tokens": 2,
                "cache_read_input_tokens": 80_000,
                "cache_creation_input_tokens": 2_000,
                "output_tokens": 944,
                "_context_window": 100_000,
            }
        )
        await kwargs["on_text_chunk"]("好了")
        return "好了", "sid_1", False

    await _run(bot, thrashing)

    final = _final_text(bot)
    assert "— 📊 上下文 82.9k / 100k (82.9%) · 🗜 压缩 3 次 8m43s" in final, final
    row = _runs_rows()[-1]
    assert row["compact_n"] == 3, row
    assert 522 <= row["compact_s"] <= 525, row
    assert row["context_tokens"] == 82_946 and row["context_limit"] == 100_000, row


async def test_one_compaction_in_a_long_turn_is_not_worth_a_line(monkeypatch):
    bot = _bot()
    skew = _skewed_clock(monkeypatch)

    async def long_turn(**kwargs):
        skew[0] += 1800
        await kwargs["on_status"]("compact", COMPACTING_LABEL)
        skew[0] += 75
        await kwargs["on_status"]("clear", "")
        skew[0] += 1800
        kwargs["on_usage"]({"input_tokens": 2, "cache_read_input_tokens": 90_000, "output_tokens": 10})
        await kwargs["on_text_chunk"]("好了")
        return "好了", "sid_1", False

    await _run(bot, long_turn)

    assert "🗜" not in _final_text(bot), _final_text(bot)
    assert _runs_rows()[-1]["compact_n"] == 1  # 卡片上不写，记录里照记


async def test_one_compaction_that_ate_most_of_a_short_turn_is_mentioned(monkeypatch):
    bot = _bot()
    skew = _skewed_clock(monkeypatch)

    async def short_turn(**kwargs):
        await kwargs["on_status"]("compact", COMPACTING_LABEL)
        skew[0] += 95
        await kwargs["on_status"]("clear", "")
        skew[0] += 20
        kwargs["on_usage"]({"input_tokens": 2, "cache_read_input_tokens": 90_000, "output_tokens": 10})
        await kwargs["on_text_chunk"]("好了")
        return "好了", "sid_1", False

    await _run(bot, short_turn)

    assert "· 🗜 压缩 1 次 1m35s" in _final_text(bot), _final_text(bot)


async def test_ordinary_turn_has_no_compaction_note_and_zero_count():
    bot = _bot()

    async def plain(**kwargs):
        kwargs["on_usage"]({"input_tokens": 2, "cache_read_input_tokens": 90_000, "output_tokens": 10})
        await kwargs["on_text_chunk"]("好了")
        return "好了", "sid_2", False

    await _run(bot, plain)
    assert "🗜" not in _final_text(bot)
    row = _runs_rows()[-1]
    assert row["compact_n"] == 0 and row["context_tokens"] == 90_012, row
    assert row["context_limit"] is None, "runner 没报分母就留空，别拿模型窗口充数"


def test_compaction_note_rule():
    note = run_text.compact_footer_note
    assert note(0, 0.0, 600) == ""
    assert note(1, 75, 3600) == ""  # 长任务里顺带压一次
    assert note(1, 75, 300) == "🗜 压缩 1 次 1m15s"  # 占了四分之一
    assert note(2, 100, 36000) == "🗜 压缩 2 次 1m40s"  # 两次起步就写
    assert note(7, 1306.5, 1815.2) == "🗜 压缩 7 次 21m46s"  # 12-23 夜 research 那一轮
    assert note(1, 0.4, 1) == ""  # 刚亮就灭的不算


def test_context_tokens_match_the_card_footer():
    """runs.jsonl 的 context_tokens 和卡片上的「上下文 X」是同一个数。"""
    ctx = run_text.usage_context_tokens
    assert ctx(None) == 0 and ctx({}) == 0
    assert (
        ctx(
            {
                "input_tokens": 2,
                "cache_read_input_tokens": 495_180,
                "cache_creation_input_tokens": 760,
                "output_tokens": 168,
            }
        )
        == 496_110
    )
    assert ctx({"_context_tokens": 138_800, "_context_ratio": 0.694}) == 138_800  # qoder 只有估算值
    usage = {"input_tokens": 1000, "output_tokens": 500}
    assert run_text.format_usage_footer(usage, "opus").startswith("— 📊 上下文 1.5k / ")


# ── 热重启：重启前压过的不能清零 ────────────────────────────────────


async def test_hot_restart_snapshot_carries_compactions_so_far(monkeypatch):
    bot = _bot()
    skew = _skewed_clock(monkeypatch)
    run = bot.active_runs.start_run.return_value
    snaps = {}

    async def fake_run_agent(**kwargs):
        await kwargs["on_status"]("compact", COMPACTING_LABEL)
        skew[0] += 80
        await kwargs["on_status"]("clear", "")
        snaps["between"] = run.hot_display()
        await kwargs["on_status"]("compact", COMPACTING_LABEL)
        skew[0] += 30
        snaps["mid"] = run.hot_display()  # 重启正好落在第二次压缩中途
        await kwargs["on_status"]("clear", "")
        return "好了", "sid_1", False

    await _run(bot, fake_run_agent)

    assert snaps["between"]["compact_n"] == 1 and 79 <= snaps["between"]["compact_s"] <= 82
    # 没压完的那次：时间算到交接这一刻，次数留给接管后补报的那一下
    assert snaps["mid"]["compact_n"] == 1, snaps["mid"]
    assert 109 <= snaps["mid"]["compact_s"] <= 112, snaps["mid"]
    json.dumps(snaps["mid"])  # 交接包要能落盘


async def test_adopted_run_continues_the_compaction_count(monkeypatch):
    """接上面：旧进程压完 1 次、第 2 次压到 30 秒时重启；接管后 runner 补报，再压 60 秒。"""
    bot = _bot()
    skew = _skewed_clock(monkeypatch)
    monkeypatch.setattr(resume_records, "record_resume", lambda *a, **k: None)
    rec = {
        "runner": {"kind": "claude", "host_dir": "/x", "offset": 1},
        "resume_key": "rk_hot",
        "display": {
            "accumulated": "旧进程写的",
            "run_t0": time.time() - 300,
            "start_ts": time.time() - 300,
            "compact_s": 110.0,
            "compact_n": 1,
        },
    }

    async def fake_run_agent(**kwargs):
        await kwargs["on_status"]("compact", COMPACTING_LABEL)  # 接管完补报的那一下
        skew[0] += 60
        await kwargs["on_status"]("clear", "")
        kwargs["on_usage"]({"input_tokens": 2, "cache_read_input_tokens": 70_000, "output_tokens": 10})
        await kwargs["on_text_chunk"]("好了")
        return "好了", "sid_1", False

    with mock.patch.object(agent_runner, "run_agent", fake_run_agent):
        await run_entry.run_and_display(
            bot,
            user_id="u1",
            chat_id="c1",
            is_group=True,
            text="接着干",
            card_msg_id="card_id_1",
            session=_session(),
            notify_msg_id="msg_orig",
            adopt=rec,
            active_run=bot.active_runs.start_run.return_value,
        )

    row = _runs_rows()[-1]
    assert row["adopted"] is True and row["compact_n"] == 2, row
    assert 169 <= row["compact_s"] <= 172, row
    assert "🗜 压缩 2 次 2m50s" in _final_text(bot), _final_text(bot)
