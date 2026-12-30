"""system prompt 在同一话题内必须逐轮字节一致（prompt cache 前缀命中）。

线上 7 天统计：216 次续轮只有 2 次首调命中缓存，其余每轮把整段历史（300k~750k
tokens）重写一遍——根因是 --append-system-prompt 里嵌了本轮消息 id。对照实验：
只改一个 id 就从全命中退回全重写。修复后本轮 id 走用户消息开头的【本轮】行 +
CC_LARK_MESSAGE_ID env，system prompt 里不再有任何每轮都变的字段。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bot_config import Profile
from lark_prompts import render_lark_prompt
from relay import run_text


def _profile(**kw):
    base = dict(
        name="spx",
        app_id="app",
        app_secret="secret",
        platform="lark",
        domain="https://open.larksuite.com",
        default_cwd="/tmp",
        lark_cli_profile="spx",
    )
    base.update(kw)
    return Profile(**base)


def _render(msg_id, asker, runner="claude", thread="omt_1"):
    return render_lark_prompt(
        profile=_profile(),
        raw_chat_id="oc_1",
        thread_id=thread,
        user_message_id=msg_id,
        is_group=True,
        asker_open_id=asker,
        runner=runner,
    )


def test_system_prompt_is_identical_across_turns_in_same_thread():
    a = _render("om_turn_A", "ou_alice")
    b = _render("om_turn_B", "ou_bob")
    assert a == b, "同一话题两轮的 system prompt 必须字节一致，否则 prompt cache 全失效"
    assert "om_turn_A" not in a and "ou_alice" not in a
    assert "$CC_LARK_MESSAGE_ID" in a, "回复锚点应改走 env 变量"
    assert "【本轮" in a, "应告诉 agent 本轮 id 在用户消息开头的【本轮】行"


def test_system_prompt_is_identical_across_threads_in_same_chat():
    """同一个群里两条不同的话题，system prompt 必须逐字节相同。

    线上 2026-12-27~30：话题 id 写在 system prompt 里时，新话题首调只读到 7.7k token
    的缓存；同一话题重开会话能读到 18.9k。每天 150~200 条新话题各多写 1.1 万 token。
    """
    for runner in ("claude", "codex", "agy", "pi"):
        a = _render("om_1", "ou_1", runner=runner, thread="omt_thread_A")
        b = _render("om_2", "ou_2", runner=runner, thread="omt_thread_B")
        assert a == b, f"{runner}: 话题 id 不能进 system prompt"
        assert "omt_thread_A" not in a
        assert "$CC_LARK_THREAD_ID" in a, "应告诉 agent 话题 id 在环境变量里"
        assert "话题群 / topic thread" in a, "仍要让 agent 知道自己在话题里"


def test_system_prompt_still_tells_thread_from_main_chat():
    in_thread = _render("om_1", "ou_1", thread="omt_1")
    main_chat = _render("om_1", "ou_1", thread="")
    assert "当前在话题里" in in_thread and "--reply-in-thread" in in_thread
    assert "当前在话题里" not in main_chat and "$CC_LARK_THREAD_ID" not in main_chat


def test_turn_header_carries_thread_id_for_lark_topics_only():
    h = run_text.turn_header("om_x", "ou_y", thread_id="omt_z")
    assert h.startswith("【本轮 · ") and "话题 thread_id: omt_z】" in h
    # Telegram 的会话键一个群只有一个，已经写在它自己的 system prompt 里
    assert "thread_id" not in run_text.turn_header("om_x", "ou_y", thread_id="c-100123")
    assert "thread_id" not in run_text.turn_header("om_x", "ou_y", thread_id="")
    assert "thread_id" not in run_text.turn_header("om_x", "ou_y", thread_id=None)
    # 没有消息 id / 提问者（比如进程内直投）时，话题 id 也要带上
    assert run_text.turn_header("", "", thread_id="omt_z") == "【本轮 · 话题 thread_id: omt_z】\n\n"


def test_run_gate_text_says_how_many_slots_automation_gets(monkeypatch):
    import lark_prompts
    import run_control

    monkeypatch.setattr(run_control, "MAX_CONCURRENT_RUNS", 15)
    monkeypatch.setattr(run_control, "HUMAN_RESERVED_RUNS", 3)
    text = lark_prompts._build_global_run_gate()
    assert "最多跑 15 个 run" in text and "自动任务合计最多占 12 个" in text

    # 没给人留位置时不多说这一句
    monkeypatch.setattr(run_control, "HUMAN_RESERVED_RUNS", 0)
    assert "自动任务" not in lark_prompts._build_global_run_gate()
    monkeypatch.setattr(run_control, "MAX_CONCURRENT_RUNS", 0)
    assert "未设上限" in lark_prompts._build_global_run_gate()


def test_system_prompt_also_stable_for_codex_and_private_chat():
    a = render_lark_prompt(
        profile=_profile(runner="codex"),
        raw_chat_id="ou_u",
        thread_id="",
        user_message_id="om_1",
        is_group=False,
        asker_open_id="ou_u",
        runner="codex",
    )
    b = render_lark_prompt(
        profile=_profile(runner="codex"),
        raw_chat_id="ou_u",
        thread_id="",
        user_message_id="om_2",
        is_group=False,
        asker_open_id="ou_u",
        runner="codex",
    )
    assert a == b
    assert "om_1" not in a


def test_create_doc_uses_current_lark_cli_flags():
    out = _render("om_1", "ou_1")
    assert "--doc-format markdown --content @" in out
    assert '--markdown "' not in out, "v1 的 --markdown 已被 lark-cli 下线，命令模板里不能再出现"


def test_timeout_rules_are_rendered_from_config(monkeypatch):
    monkeypatch.setenv("CLAUDE_WALL_CLOCK_LIMIT_SEC", "0")
    monkeypatch.delenv("SPX_CLAUDE_WALL_CLOCK_LIMIT_SEC", raising=False)
    out = _render("om_1", "ou_1")
    assert "未设单轮 wall-clock 上限" in out
    assert "60 分钟 wall-clock" not in out and "15/60min" not in out
    assert "1 小时" in out  # STUCK_CHILD_TIMEOUT=3600 渲染出来的

    monkeypatch.setenv("CLAUDE_WALL_CLOCK_LIMIT_SEC", "7200")
    out2 = _render("om_1", "ou_1")
    assert "单轮 2 小时 wall-clock → 强杀" in out2


def test_turn_header_carries_message_id_and_asker():
    h = run_text.turn_header("om_x", "ou_y")
    assert h.startswith("【本轮") and "om_x" in h and "ou_y" in h and h.endswith("\n\n")
    assert run_text.turn_header("", "") == ""
