"""父批次落盘：重启（热 / 冷）之后，子任务跑完照样向父话题交差、齐了唤醒父 agent。

12-20 复盘（GPT）：热重启能接管子任务进程，但「属于哪一批、还差几个、叫醒谁」只在
旧进程内存里；一条子任务结果停在 running 15 小时，父 agent 等不到汇总。
"""

import asyncio
import json
import os
import sys
from unittest import mock

os.environ.setdefault("FEISHU_APP_ID", "test-app-id")
os.environ.setdefault("FEISHU_APP_SECRET", "test-app-secret")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

import dispatcher
import task_results
from relay import shared


@pytest.fixture
def env(monkeypatch, tmp_path):
    bot = mock.Mock()
    bot.profile.name = "main"
    bot.feishu = mock.AsyncMock()
    monkeypatch.setattr(shared, "bots", {"main": bot})
    monkeypatch.setattr(dispatcher, "WAVE_DEBOUNCE_SEC", 0)
    monkeypatch.setattr(shared, "restart_committed", False)
    woke = []

    async def fake_wake(grp):
        woke.append(grp)

    monkeypatch.setattr(dispatcher, "_dispatch_wake_parent", fake_wake)
    dispatcher._DISPATCH_PARENTS.clear()
    dispatcher._RESTORED_CHILDREN.clear()
    yield bot, woke, tmp_path
    dispatcher._DISPATCH_PARENTS.clear()
    dispatcher._RESTORED_CHILDREN.clear()


def _snapshot(path, children: dict, pending: int, results=()):
    snap = {
        "omt_parent": {
            "profile": "main",
            "thread": "omt_parent",
            "anchor": "om_anchor",
            "chat": "oc_p",
            "user": "ou_u",
            "pending": pending,
            "results": list(results),
            "t0": {},
            "children": children,
            "created_at": __import__("time").time(),
        }
    }
    with open(os.environ["CC_LARK_DISPATCH_PARENTS"], "w") as f:
        json.dump(snap, f)


async def test_adopted_child_finishing_after_restart_wakes_parent(env):
    bot, woke, _ = env
    task_results.begin(thread_id="omt_a", profile="main", user_id="ou_u", title="A", chat_id="oc_c")
    task_results.begin(thread_id="omt_b", profile="main", user_id="ou_u", title="B", chat_id="oc_c")
    task_results.finish("omt_a", ok=True, text="A 的结论")  # 重启前就跑完了一个
    _snapshot(None, {"omt_a": {"title": "A", "chat": "oc_c"}, "omt_b": {"title": "B", "chat": "oc_c"}}, pending=2)

    assert dispatcher.restore_dispatch_parents() == 1
    assert set(dispatcher._RESTORED_CHILDREN) == {"oc_c:omt_b"}  # A 已有结果，直接记上
    grp = dispatcher._DISPATCH_PARENTS["omt_parent"]
    assert grp["pending"] == 1 and grp["bot"] is bot

    # 接管的 B 在新进程里跑完（_run_and_display 返回最终文本）
    dispatcher._finish_restored_child("oc_c:omt_b", "B 的结论：检查通过，但还没上线")
    await asyncio.sleep(0.05)
    assert len(woke) == 1
    texts = {r[0]: r[2] for r in woke[0]["results"]}
    assert texts == {"A": "A 的结论", "B": "B 的结论：检查通过，但还没上线"}
    assert task_results.get("omt_b", profile="main", user_id="ou_u")["status"] == "completed"
    # 交完差：落盘里这一批没了
    assert json.load(open(os.environ["CC_LARK_DISPATCH_PARENTS"])) == {}


async def test_child_stopped_by_restart_is_left_for_next_process(env, monkeypatch):
    bot, _woke, _ = env
    dispatcher._DISPATCH_PARENTS["omt_parent"] = {
        "bot": bot,
        "thread": "omt_parent",
        "anchor": "om_anchor",
        "chat": "oc_p",
        "user": "ou_u",
        "pending": 1,
        "results": [],
        "created_at": 0,
        "children": {"omt_b": {"title": "B", "chat": "oc_c"}},
    }
    # 再次重启中：这一轮因重启停掉 → 不交差，留给下一个进程
    monkeypatch.setattr(shared, "restart_committed", True)
    dispatcher._RESTORED_CHILDREN["oc_c:omt_b"] = {"ptid": "omt_parent", "title": "B", "thread": "omt_b"}
    dispatcher._finish_restored_child("oc_c:omt_b", None)
    assert "oc_c:omt_b" in dispatcher._RESTORED_CHILDREN
    assert dispatcher._DISPATCH_PARENTS["omt_parent"]["pending"] == 1
    bot.feishu.reply_text.assert_not_awaited()


async def test_duplicate_completion_does_not_double_count(env):
    bot, woke, _ = env
    dispatcher._DISPATCH_PARENTS["omt_parent"] = {
        "bot": bot,
        "thread": "omt_parent",
        "anchor": "om_anchor",
        "chat": "oc_p",
        "user": "ou_u",
        "pending": 2,
        "results": [],
        "created_at": 0,
        "children": {"omt_a": {"title": "A", "chat": "oc_c"}, "omt_b": {"title": "B", "chat": "oc_c"}},
    }
    for _ in range(2):
        dispatcher._dispatch_child_complete(
            "omt_parent",
            title="A",
            thread="omt_a",
            ok=True,
            result_text="x",
            fail_reason="",
            record_result=False,
            notify=False,
        )
    await asyncio.sleep(0.05)
    assert dispatcher._DISPATCH_PARENTS["omt_parent"]["pending"] == 1 and not woke


def test_stale_snapshot_is_ignored(env):
    _snapshot(None, {"omt_b": {"title": "B", "chat": "oc_c"}}, pending=1)
    snap = json.load(open(os.environ["CC_LARK_DISPATCH_PARENTS"]))
    snap["omt_parent"]["created_at"] = 1.0  # 两天以前的
    json.dump(snap, open(os.environ["CC_LARK_DISPATCH_PARENTS"], "w"))
    assert dispatcher.restore_dispatch_parents() == 0
    assert not dispatcher._RESTORED_CHILDREN
