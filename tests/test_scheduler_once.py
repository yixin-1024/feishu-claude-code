"""只跑一次的定时任务（yaml 里 once: true）。

到点照常开话题跑；跑起来以后条目自己从 yaml 里删掉。bot 不在线错过的补跑，
话题没开出来就失败的重试，同一条任务最多真正开跑一次。
"""

import asyncio
import os
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from apscheduler.schedulers.background import BackgroundScheduler

os.environ.setdefault("FEISHU_APP_ID", "test_app_id")
os.environ.setdefault("FEISHU_APP_SECRET", "test_app_secret")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cron_store
import scheduler

TZ = ZoneInfo("Asia/Shanghai")


class _Feishu:
    def __init__(self, fail_posts: int = 0):
        self.posts: list[dict] = []
        self.replies: list[tuple[str, str]] = []
        self.fail_posts = fail_posts

    async def send_post_to_chat(self, *, chat_id, title, body_text, mention_open_id=""):
        if self.fail_posts:
            self.fail_posts -= 1
            raise RuntimeError("lark down")
        self.posts.append({"chat_id": chat_id, "title": title, "body": body_text})
        return f"om_anchor_{len(self.posts)}"

    async def reply_text(self, message_id, text):
        self.replies.append((message_id, text))
        return "om_reply"


class _Profile:
    name = "spx"
    runner = "claude"


class _Bot:
    def __init__(self, fail_posts: int = 0):
        self.feishu = _Feishu(fail_posts)
        self.profile = _Profile()


YAML_HEAD = "# 注释要留着\n"


def _entry(name: str, cron: str, once: bool = True, chat: str = "oc_test") -> str:
    return (
        f"- name: {name}\n"
        f"  profile: spx\n"
        f'  cron: "{cron}"\n'
        f"  timezone: Asia/Shanghai\n"
        f"  chat_id: {chat}\n"
        f"  user_id: ou_user\n"
        f"  topic_title: 复查 {name}\n" + ("  once: true\n" if once else "") + f"  prompt: 干活 {name}\n"
    )


@pytest.fixture
def env(tmp_path, monkeypatch):
    """一份临时 yaml + 一个不走时钟的 scheduler（paused），spawn 记到列表里。"""
    cfg = tmp_path / "scheduled_tasks.yaml"
    monkeypatch.setenv("CC_LARK_ONCE_STATE", str(tmp_path / "once_state.json"))
    monkeypatch.setattr(cron_store, "_removed_dir", lambda: str(tmp_path / "removed"))
    spawns: list[dict] = []

    async def spawn_fn(bot, **kw):
        spawns.append(kw)

    sched = BackgroundScheduler(timezone="Asia/Shanghai")
    sched.start(paused=True)
    bot = _Bot()
    loop = asyncio.new_event_loop()
    saved = dict(scheduler._STATE)
    scheduler._STATE.update(scheduler=sched, config_path=str(cfg), bots={"spx": bot}, bot_loop=loop, spawn_fn=spawn_fn)
    scheduler._TASK_REGISTRY.clear()
    scheduler._ONCE_NAMES.clear()

    class Env:
        pass

    e = Env()
    e.cfg, e.sched, e.bot, e.spawns, e.loop, e.tmp = cfg, sched, bot, spawns, loop, tmp_path
    e.spawn_fn = spawn_fn

    def write(*entries: str):
        cfg.write_text(YAML_HEAD + "".join(entries), encoding="utf-8")

    def fire(name: str, **kw):
        loop.run_until_complete(scheduler._TASK_REGISTRY[name](**kw))

    e.write, e.fire = write, fire
    yield e
    sched.shutdown(wait=False)
    loop.close()
    scheduler._STATE.update(saved)
    scheduler._TASK_REGISTRY.clear()
    scheduler._ONCE_NAMES.clear()


def test_from_dict_reads_once_flag():
    raw = {"name": "t", "profile": "spx", "cron": "0 10 27 12 *", "chat_id": "oc", "user_id": "ou", "prompt": "x"}
    assert scheduler.ScheduledTask.from_dict(raw, ".").once is False
    assert scheduler.ScheduledTask.from_dict({**raw, "once": True}, ".").once is True
    assert scheduler.ScheduledTask.from_dict({**raw, "once": "yes"}, ".").once is True


def test_once_task_fires_then_removes_itself(env):
    env.write(_entry("keep_daily", "0 9 * * *", once=False), _entry("one_shot", "0 10 27 12 *"))
    scheduler.reload_tasks()
    assert {j["name"]: j["once"] for j in scheduler.list_crons("oc_test")["jobs"]} == {
        "keep_daily": False,
        "one_shot": True,
    }

    env.fire("one_shot")

    assert [p["title"] for p in env.bot.feishu.posts] == ["复查 one_shot"]
    assert [s["prompt"] for s in env.spawns] == ["干活 one_shot"]
    text = env.cfg.read_text(encoding="utf-8")
    assert "one_shot" not in text and "keep_daily" in text and text.startswith(YAML_HEAD)
    # 留档可找回；重载后 scheduler 里也没有它了
    assert len(os.listdir(env.tmp / "removed")) == 1
    assert "one_shot" not in scheduler._TASK_REGISTRY and "keep_daily" in scheduler._TASK_REGISTRY
    assert scheduler._once_load() == {}


def test_entry_is_removed_as_soon_as_the_topic_exists(env):
    """不等整轮跑完才删：长任务要跑一小时以上，中途重启的话收尾那段就不会执行了。"""
    seen: list[bool] = []

    async def long_run(bot, **kw):
        seen.append("one_shot" in env.cfg.read_text(encoding="utf-8"))

    env.write(_entry("one_shot", "0 10 27 12 *"))
    scheduler.reload_tasks()
    task = scheduler._load_tasks(str(env.cfg))[0]

    env.loop.run_until_complete(scheduler._make_async_fire(task, env.bot, long_run)())

    assert seen == [False]  # 会话开跑的时候条目已经不在了


def test_once_task_never_runs_twice(env):
    """同一条任务的两发（到点的那发 + 重载排的补跑）撞在一起，只跑一遍。"""
    env.write(_entry("one_shot", "0 10 27 12 *"))
    scheduler.reload_tasks()
    fire = scheduler._TASK_REGISTRY["one_shot"]
    assert scheduler._once_claim("one_shot") is True  # 另一发先认领了

    env.loop.run_until_complete(fire())

    assert env.bot.feishu.posts == [] and env.spawns == []
    assert "one_shot" in env.cfg.read_text(encoding="utf-8")  # 条目由认领的那一发收


def test_manual_trigger_does_not_use_up_the_run(env):
    env.write(_entry("one_shot", "0 10 27 12 *"))
    scheduler.reload_tasks()

    env.loop.run_until_complete(scheduler.fire_task_now("one_shot"))

    assert len(env.spawns) == 1
    assert "one_shot" in env.cfg.read_text(encoding="utf-8")
    assert not scheduler._once_load()["one_shot"].get("claimed")


def test_recurring_task_is_untouched(env):
    env.write(_entry("daily", "0 9 * * *", once=False))
    scheduler.reload_tasks()
    env.fire("daily")
    env.fire("daily")
    assert len(env.spawns) == 2
    assert "daily" in env.cfg.read_text(encoding="utf-8")
    assert scheduler._once_load() == {}


def test_failure_before_topic_exists_is_retried(env, monkeypatch):
    env.bot.feishu.fail_posts = 1
    env.write(_entry("one_shot", "0 10 27 12 *"))
    scheduler.reload_tasks()

    env.fire("one_shot")

    assert env.spawns == [] and "one_shot" in env.cfg.read_text(encoding="utf-8")
    rec = scheduler._once_load()["one_shot"]
    assert rec["attempts"] == 1 and not rec.get("claimed")
    job = env.sched.get_job("one_shot__once")
    assert job is not None
    delay = (job.trigger.run_date - datetime.now(TZ)).total_seconds()
    assert 100 < delay <= 120

    # 重试那一发成功 → 跑了、条目删了
    env.loop.run_until_complete(
        scheduler._make_async_fire(scheduler._load_tasks(str(env.cfg))[0], env.bot, env.spawn_fn)()
    )
    assert len(env.spawns) == 1 and "one_shot" not in env.cfg.read_text(encoding="utf-8")


def test_gives_up_after_three_failed_attempts(env):
    env.bot.feishu.fail_posts = 99
    env.write(_entry("one_shot", "0 10 27 12 *"))
    scheduler.reload_tasks()
    task = scheduler._load_tasks(str(env.cfg))[0]

    for _ in range(3):
        env.loop.run_until_complete(scheduler._make_async_fire(task, env.bot, env.spawn_fn)())

    assert env.spawns == []
    assert "one_shot" not in env.cfg.read_text(encoding="utf-8")
    assert len(os.listdir(env.tmp / "removed")) == 1


def test_spawn_failure_after_topic_exists_is_not_retried(env):
    """话题已经开出来了：再试就是第二条话题，所以收掉并在话题里说明。"""

    async def bad_spawn(bot, **kw):
        raise RuntimeError("spawn boom")

    env.write(_entry("one_shot", "0 10 27 12 *"))
    scheduler.reload_tasks()
    task = scheduler._load_tasks(str(env.cfg))[0]

    env.loop.run_until_complete(scheduler._make_async_fire(task, env.bot, bad_spawn)())

    assert len(env.bot.feishu.posts) == 1
    assert env.sched.get_job("one_shot__once") is None
    assert env.bot.feishu.replies and "没能跑起来" in env.bot.feishu.replies[0][1]
    assert "one_shot" not in env.cfg.read_text(encoding="utf-8")


def test_session_that_never_started_is_reported_not_logged_as_done(env, capsys):
    """spawn 不抛异常，没起来是返回 (False, 原因)。2026-12-30 09:15 普通群里那条就是这样：
    话题 id 拿不到被拒，这里照样打 done，条目已经删了，谁也不知道它没跑。"""

    async def refused(bot, **kw):
        return (False, "thread_id 转换失败：mget 返回空 thread_id")

    env.write(_entry("one_shot", "0 10 27 12 *"))
    scheduler.reload_tasks()
    task = scheduler._load_tasks(str(env.cfg))[0]

    env.loop.run_until_complete(scheduler._make_async_fire(task, env.bot, refused)())

    out = capsys.readouterr().out
    assert "没跑起来: thread_id 转换失败" in out and "] done" not in out
    (reply,) = env.bot.feishu.replies
    assert reply[0] == "om_anchor_1" and "没能跑起来" in reply[1] and "mget 返回空" in reply[1]


def test_run_that_started_and_then_failed_is_left_to_its_own_card(env, capsys):
    """跑起来以后失败或被人停了：话题里的卡片已经写明，不再补一句「没能跑起来」。"""

    async def stopped(bot, **kw):
        return (False, "agent 运行失败或被停止（详见子话题卡片）")

    env.write(_entry("one_shot", "0 10 27 12 *"))
    scheduler.reload_tasks()
    task = scheduler._load_tasks(str(env.cfg))[0]

    env.loop.run_until_complete(scheduler._make_async_fire(task, env.bot, stopped)())

    assert env.bot.feishu.replies == []
    assert "] done" in capsys.readouterr().out


def test_missed_while_offline_is_caught_up_with_a_note(env):
    env.write(_entry("one_shot", "0 10 27 12 *"))
    scheduler.reload_tasks()
    assert env.sched.get_job("one_shot__once") is None  # 还没到点：不补跑

    # 假装原定时刻已经过去（bot 当时不在线，条目还在、没人认领）
    state = scheduler._once_load()
    due = datetime.now(TZ) - timedelta(hours=3)
    state["one_shot"]["due"] = due.isoformat()
    scheduler._once_save(state)

    scheduler.reload_tasks()

    job = env.sched.get_job("one_shot__once")
    assert job is not None
    assert (job.trigger.run_date - datetime.now(TZ)).total_seconds() <= 5

    task = scheduler._load_tasks(str(env.cfg))[0]
    late = due.strftime("%m/%d %H:%M")
    env.loop.run_until_complete(scheduler._make_async_fire(task, env.bot, env.spawn_fn, late_from=late)())
    assert env.spawns[0]["prompt"].startswith("（补跑说明：这条一次性定时任务原定 " + late)
    assert env.spawns[0]["prompt"].endswith("干活 one_shot")
    assert "one_shot" not in env.cfg.read_text(encoding="utf-8")


def test_plan_tracks_due_time_claims_and_edits(env):
    now = datetime(2026, 12, 25, 12, 0, tzinfo=TZ)
    tasks = lambda cron: [
        scheduler.ScheduledTask(
            name="one_shot",
            profile="spx",
            cron=cron,
            timezone="Asia/Shanghai",
            chat_id="oc_test",
            user_id="ou",
            topic_title="t",
            topic_body="b",
            prompt="p",
            once=True,
        )
    ]

    assert scheduler._once_plan(tasks("0 10 27 12 *"), now) == ({}, set())
    assert scheduler._once_load()["one_shot"]["due"] == "2026-12-27T10:00:00+08:00"

    # 过了点、没认领 → 错过
    after = datetime(2026, 12, 27, 10, 30, tzinfo=TZ)
    assert scheduler._once_plan(tasks("0 10 27 12 *"), after) == ({"one_shot": "12/27 10:00"}, set())

    # 刚认领（正在跑）→ 两边都不算；认领很久条目还在 → 该收掉
    assert scheduler._once_claim("one_shot") is True
    assert scheduler._once_plan(tasks("0 10 27 12 *"), datetime.now(TZ)) == ({}, set())
    later = datetime.now(TZ) + timedelta(seconds=scheduler._ONCE_CLAIM_STALE_SEC + 5)
    assert scheduler._once_plan(tasks("0 10 27 12 *"), later) == ({}, {"one_shot"})

    # 改了 cron = 重新排：从现在起算，不算错过也不算跑过
    assert scheduler._once_plan(tasks("0 9 30 12 *"), after) == ({}, set())
    assert scheduler._once_load()["one_shot"]["due"] == "2026-12-30T09:00:00+08:00"

    # 任务没了（被人 cancel_cron）→ 状态清掉，排着的重试认领不到
    assert scheduler._once_plan([], after) == ({}, set())
    assert scheduler._once_load() == {} and scheduler._once_claim("one_shot") is False


def test_stale_claim_is_cleaned_up_not_rerun(env):
    """上个进程认领后没收尾（中途没了）：不再跑，只把条目收掉。"""
    env.write(_entry("one_shot", "0 10 27 12 *"))
    scheduler.reload_tasks()
    state = scheduler._once_load()
    state["one_shot"]["claimed"] = datetime.now(TZ).timestamp() - scheduler._ONCE_CLAIM_STALE_SEC - 60
    scheduler._once_save(state)

    scheduler.reload_tasks()

    assert "one_shot" not in scheduler._TASK_REGISTRY
    gc = env.sched.get_job("one_shot__once_gc")
    assert gc is not None
    gc.func()
    assert "one_shot" not in env.cfg.read_text(encoding="utf-8")
    assert env.spawns == []


def test_schedule_cron_once_writes_flag_and_reports_it(env, monkeypatch):
    monkeypatch.chdir(env.tmp)
    env.write(_entry("daily", "0 9 * * *", once=False))
    scheduler.reload_tasks()

    res = scheduler.schedule_cron(
        profile="spx",
        chat_id="oc_test",
        user_id="ou_user",
        cron="0 10 27 12 *",
        prompt="到点复查",
        title="复查",
        once=True,
    )
    assert res["ok"] and res["once"] is True
    task = next(t for t in scheduler._load_tasks(str(env.cfg)) if t.name == res["name"])
    assert task.once is True and "跑完自动删除" in task.topic_body
    assert res["name"] in scheduler._ONCE_NAMES
    assert (
        cron_store.field_value(
            next(
                b
                for b in cron_store.split_entries(env.cfg.read_text(encoding="utf-8"))[1]
                if cron_store.field_value(b, "name") == res["name"]
            ),
            "once",
        )
        == "true"
    )

    res2 = scheduler.schedule_cron(
        profile="spx", chat_id="oc_test", user_id="ou_user", cron="0 9 * * *", prompt="每天", title="日报"
    )
    assert res2["ok"] and res2["once"] is False
    assert next(t for t in scheduler._load_tasks(str(env.cfg)) if t.name == res2["name"]).once is False


# ── 重复任务：错过的那一轮回来后补跑 ─────────────────────────────


def _set_due(name: str, when: datetime) -> str:
    state = scheduler._due_load()
    state[name]["due"] = when.isoformat()
    scheduler._due_save(state)
    return state[name]["due"]


def _daily(env):
    env.write(_entry("daily", "0 9 * * *", once=False))
    scheduler.reload_tasks()
    return scheduler._load_tasks(str(env.cfg))[0]


def test_new_recurring_task_is_never_caught_up_on_first_load(env):
    _daily(env)
    assert env.sched.get_job("daily__late") is None
    assert datetime.fromisoformat(scheduler._due_load()["daily"]["due"]) > datetime.now(TZ)


def test_recurring_round_missed_during_restart_is_caught_up(env):
    task = _daily(env)
    due = _set_due("daily", datetime.now(TZ).replace(microsecond=0) - timedelta(minutes=10))

    scheduler.reload_tasks()  # 相当于 bot 重启回来

    job = env.sched.get_job("daily__late")
    assert job is not None and (job.trigger.run_date - datetime.now(TZ)).total_seconds() <= 5
    label = datetime.fromisoformat(due).strftime("%m/%d %H:%M")
    env.loop.run_until_complete(
        scheduler._make_async_fire(task, env.bot, env.spawn_fn, late_from=label, late_due=due)()
    )

    assert len(env.spawns) == 1
    assert env.spawns[0]["prompt"].startswith(f"（补跑说明：这一轮定时任务原定 {label} 触发")
    assert env.spawns[0]["prompt"].endswith("干活 daily")
    assert "daily" in env.cfg.read_text(encoding="utf-8")  # 重复任务不删
    assert datetime.fromisoformat(scheduler._due_load()["daily"]["due"]) > datetime.now(TZ)


def test_round_missed_too_long_ago_is_not_caught_up(env):
    _daily(env)
    _set_due("daily", datetime.now(TZ) - timedelta(hours=2))

    scheduler.reload_tasks()

    assert env.sched.get_job("daily__late") is None
    assert datetime.fromisoformat(scheduler._due_load()["daily"]["due"]) > datetime.now(TZ)


def test_catch_up_is_dropped_when_the_round_ran_after_all(env):
    """重载正好落在触发的那一秒：到点的那发和补跑都在路上，只跑一遍。"""
    task = _daily(env)
    due = _set_due("daily", datetime.now(TZ) - timedelta(seconds=1))
    scheduler.reload_tasks()
    assert env.sched.get_job("daily__late") is not None

    env.fire("daily")  # 到点的那一发先跑了
    env.loop.run_until_complete(scheduler._make_async_fire(task, env.bot, env.spawn_fn, late_from="x", late_due=due)())

    assert len(env.spawns) == 1


def test_a_normal_run_leaves_nothing_to_catch_up(env):
    _daily(env)
    env.fire("daily")
    scheduler.reload_tasks()
    assert env.sched.get_job("daily__late") is None and len(env.spawns) == 1


def test_grace_zero_turns_catch_up_off(env, monkeypatch):
    monkeypatch.setenv("CC_LARK_CRON_MISSED_GRACE_MIN", "0")
    _daily(env)
    _set_due("daily", datetime.now(TZ) - timedelta(minutes=2))

    scheduler.reload_tasks()

    assert env.sched.get_job("daily__late") is None


def test_manual_trigger_leaves_the_schedule_alone(env):
    _daily(env)
    before = scheduler._due_load()["daily"]["due"]
    env.loop.run_until_complete(scheduler.fire_task_now("daily"))
    assert len(env.spawns) == 1 and scheduler._due_load()["daily"]["due"] == before


def test_next_due_is_strictly_after_the_given_moment(env):
    """now 正好踩在触发时刻上：下一次不能还是这一次，否则跑完又会被当成错过。"""
    task = _daily(env)
    on_the_dot = datetime(2026, 12, 26, 9, 0, 0, tzinfo=TZ)
    assert scheduler._next_due(task, on_the_dot) == "2026-12-27T09:00:00+08:00"
    assert scheduler._next_due(task, on_the_dot - timedelta(seconds=30)) == "2026-12-26T09:00:00+08:00"


def test_edited_or_removed_task_starts_over(env):
    _daily(env)
    _set_due("daily", datetime.now(TZ) - timedelta(minutes=5))
    env.write(_entry("daily", "30 9 * * *", once=False))  # 改了时间 = 重新排
    scheduler.reload_tasks()
    assert env.sched.get_job("daily__late") is None

    env.write()  # 任务删了，状态跟着清
    scheduler.reload_tasks()
    assert scheduler._due_load() == {}


def test_fire_tells_the_run_which_task_it_belongs_to(env):
    _daily(env)
    env.fire("daily")
    assert env.spawns[0]["cron"] == "daily"
