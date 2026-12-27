"""runs.jsonl 要记这一轮一共用了多少 token，不能只记最后一次调用。

2026-12-27 拿 runs.jsonl 算定时任务成本：34 轮「套利复盘」的 output_tokens 加起来 3.4 万，去会话
记录里逐条数是 130 万。原因是往上传的 usage 取的是 result 事件里 iterations 的最后一项（卡片上
的「上下文」要的就是它），整轮的合计没带上；total_cost_usd 在 result 事件的顶层，也没带上。

字段含义以 claude-agent-sdk 的 SDKResultSuccess 为准：顶层 usage 是这一轮主循环的合计（不含子
agent，插话多出来的每一轮各算各的）；total_cost_usd 是这个会话到现在的累计（resume 接着加）。
"""

import asyncio

from claude_runner import run_claude
from relay.run_text import format_usage_footer, usage_context_tokens
from tests.test_compact_status import _INIT, _bot, _Proc, _run, _runs_rows, _text


def _result(usage, **extra):
    return {"type": "result", "session_id": "sid_1", "result": "好了", "usage": usage, **extra}


_LAST_CALL = {
    "input_tokens": 2,
    "cache_read_input_tokens": 90_000,
    "cache_creation_input_tokens": 1_400,
    "output_tokens": 900,
}
_TURN = {
    "input_tokens": 60,
    "cache_read_input_tokens": 2_500_000,
    "cache_creation_input_tokens": 80_000,
    "output_tokens": 38_000,
    "iterations": [{"input_tokens": 3, "cache_read_input_tokens": 70_000, "output_tokens": 500}, _LAST_CALL],
}


def _play(monkeypatch, events):
    monkeypatch.setenv("CLAUDE_RUNNER", "print")
    proc = _Proc(events)

    async def fake_exec(*_a, **_k):
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    got = []

    async def on_usage(usage):
        got.append(dict(usage))

    asyncio.run(run_claude("hi", on_usage=on_usage))
    return got


def test_the_whole_turn_is_reported_next_to_the_last_call(monkeypatch):
    got = _play(monkeypatch, [_INIT, _text("好了"), _result(_TURN, total_cost_usd=12.5)])
    usage = got[-1]
    assert usage["_run_output_tokens"] == 38_000 and usage["_run_input_tokens"] == 60
    assert usage["_run_cache_read_tokens"] == 2_500_000 and usage["_run_cache_write_tokens"] == 80_000
    assert usage["_session_cost_usd"] == 12.5
    # 卡片上的「上下文」照旧只看最后一次调用，也不多出花费
    assert usage["output_tokens"] == 900 and usage_context_tokens(usage) == 92_302
    assert format_usage_footer(usage, "opus[1m]") == "— 📊 上下文 92.3k / 1M (9.2%)"


def test_turns_added_by_interjections_are_summed(monkeypatch):
    second = {"input_tokens": 5, "cache_read_input_tokens": 100_000, "output_tokens": 2_000}
    got = _play(
        monkeypatch,
        [
            _INIT,
            _text("好了"),
            _result(_TURN, total_cost_usd=12.5),
            _text("再补一句"),
            _result(second, total_cost_usd=13.0),
        ],
    )
    usage = got[-1]
    assert usage["_run_output_tokens"] == 40_000 and usage["_run_cache_read_tokens"] == 2_600_000
    assert usage["_run_cache_write_tokens"] == 80_000  # 第二轮没报这一项，不清掉前面的
    assert usage["_session_cost_usd"] == 13.0  # 累计值：取最新的，不相加
    assert usage["output_tokens"] == 2_000


def test_a_result_without_cost_or_totals_adds_nothing(monkeypatch):
    got = _play(monkeypatch, [_INIT, _text("好了"), _result({"output_tokens": 7}, total_cost_usd=0)])
    assert got[-1] == {"output_tokens": 7, "_run_output_tokens": 7}


async def test_runs_log_has_the_turn_totals():
    bot = _bot()

    async def claude(**kwargs):
        kwargs["on_usage"](
            {
                "input_tokens": 2,
                "output_tokens": 900,
                "cache_read_input_tokens": 90_000,
                "_run_input_tokens": 60,
                "_run_output_tokens": 38_000,
                "_run_cache_read_tokens": 2_500_000,
                "_run_cache_write_tokens": 80_000,
                "_session_cost_usd": 12.5,
            }
        )
        return "好了", "sid_1", False

    await _run(bot, claude)
    row = _runs_rows()[-1]
    assert row["output_tokens"] == 900 and row["context_tokens"] == 90_902
    assert row["run_output_tokens"] == 38_000 and row["run_input_tokens"] == 60
    assert row["run_cache_read_tokens"] == 2_500_000 and row["run_cache_write_tokens"] == 80_000
    assert row["session_cost_usd"] == 12.5 and row["cost_usd"] is None


async def test_runs_log_takes_the_cost_a_runner_worked_out_itself():
    bot = _bot()

    async def pi(**kwargs):
        kwargs["on_usage"]({"input_tokens": 100, "output_tokens": 20, "_turn_cost_usd": 0.0304})
        return "好了", "sid_1", False

    await _run(bot, pi)
    row = _runs_rows()[-1]
    assert row["cost_usd"] == 0.0304
    assert row["run_output_tokens"] is None and row["session_cost_usd"] is None
