"""跑一轮任务的测试台：真的分发代码 + 真的会话存储，只换掉两头——Lark 接口和 agent 后端。

用户看到的每一步（发了哪张卡、改成什么、回了哪句话）、交给后端的参数、收尾留下的状态，
按先后记进 `rig.trace`，test_run_snapshots.py 拿它和快照比。

- 时间是假的，只有剧本里 `run.later(秒)` 才往前走，所以计时文字不随机器快慢变；长等待（重试
  冷却之类）当场返回，只在 trace 里记一笔。
- 没有固定时长的等待：发出一个事件，就等到对应的那一帧卡片真的推出来再往下走。
- 打桩都打在分发代码**之外**的模块上，分发代码内部怎么拆不影响这里。只有 `reset()` 要知道
  全局状态放在哪个模块。
"""

import asyncio
import collections
import json
import os
import time
from datetime import datetime
from types import SimpleNamespace as NS

import account_switcher
import agent_runner
import ask_user
import card_pusher
import codex_account_switcher
import dispatcher
import pending_start
import resume_store
import run_control
import scheduler
from bot_config import Profile
from bot_instance import BotInstance
from relay import batches, card_actions, interject, recovery, run_metrics, shared

USER, OWNER, SELF = "ou_user", "ou_admin", "ou_self"
GROUP, TOPIC = "oc_group", "omt_topic"
CHAT = f"{GROUP}:{TOPIC}"
MODELS = {"claude": "opus[1m]", "codex": "gpt-6.3-astra", "agy": "gemini-3.8-flash", "maka": "deepseek-v4-flash"}

_sleep = asyncio.sleep
# 本机 .env 里可能开着、会改变行为的开关：一律按代码默认值跑
LIVE_SETTINGS = (
    *("ACCOUNT_SWITCH_ON_AUTH_FAIL", "ACCOUNT_SWITCH_ON_LIMIT", "CODEX_ACCOUNT_SWITCH_ON_LIMIT"),
    *("CC_LARK_ASK_USER", "CC_LARK_ASK_TIMEOUT", "CC_LARK_RESUME_AFTER_RESTART", "CC_LARK_SAFEGUARDS_FALLBACK_MODEL"),
    *("CC_LARK_STALL_RETRY_MAX", "CC_LARK_WAKE_ON_LIMIT", "CC_LARK_WRITE_OP_MARKERS", "CLAUDE_EFFORT"),
    *("CODEX_MODEL_FALLBACK", "CODEX_REASONING_EFFORT", "AGY_EFFORT", "LARK_CARD_MODE", "QUOTA_NOTIFY_PROFILE"),
)


# 只为了别挂死，给得很宽；平时几毫秒就到
TIMEOUT = float(os.environ.get("RIG_TIMEOUT", "30"))


SAID_AT = 1_759_999_000


def said(mid, text, who="ou_other"):
    """话题里别人说过的一句。"""
    sender = NS(id=who, sender_type="user")
    body = NS(content=json.dumps({"text": text}))
    return NS(message_id=mid, msg_type="text", body=body, sender=sender, create_time=str(SAID_AT * 1000), mentions=None)


async def until(pred, what="条件"):
    """等到 pred() 为真。"""
    end = time.monotonic() + TIMEOUT
    while not (got := pred()):
        assert time.monotonic() < end, f"等不到：{what() if callable(what) else what}"
        await _sleep(0.002)
    return got


# ── 卡片 → 几行看得懂的字 ─────────────────────────────────────────────────


def flat(node) -> list[str]:
    """卡片里用户看得见的东西 + 按钮带的值。间距、字号这类样式不记（它们在 card_ui 里，有自己的测试）。"""
    if isinstance(node, list):
        return [line for x in node for line in flat(x)]
    if not isinstance(node, dict):
        return []
    tag = node.get("tag")
    if tag == "markdown":
        return [f"md| {node.get('content', '')}"]
    if tag == "button":
        value = node.get("value") or [b.get("value") for b in node.get("behaviors") or []]
        text = (node.get("text") or {}).get("content", "")
        return [f"[{text}] {json.dumps(value, ensure_ascii=False, sort_keys=True)}"]
    if tag == "collapsible_panel":
        title = ((node.get("header") or {}).get("title") or {}).get("content", "")
        state = "展开" if node.get("expanded") else "折叠"
        return [f"<{state}> {title}", *("  " + x for x in flat(node.get("elements")))]
    out = []
    if "header" in node and isinstance(node["header"], dict):
        h = node["header"]
        tags = "".join(f" #{t['text']['content']}" for t in h.get("text_tag_list") or [])
        out.append(f"== {h['title']['content']} ({h.get('template')}){tags}")
    summary = ((node.get("config") or {}).get("summary") or {}).get("content")
    if summary:
        out.append(f"摘要| {summary}")
    for key in ("body", "elements", "columns", "text"):
        out += flat(node.get(key))
    if tag in ("plain_text", "lark_md"):
        out.append(f"txt| {node.get('content', '')}")
    return out


def lines(text: str) -> str | list[str]:
    """多行文字拆成一行一项，快照的 diff 才看得清。"""
    return text.split("\n") if "\n" in text else text


# ── 假 Lark ───────────────────────────────────────────────────────────────


class FakeFeishu:
    """记下每次调用。`fail[方法名]` 放异常，按次序抛（None = 这次照常）。"""

    bot_username = "bot"

    def __init__(self, rig):
        self.rig = rig
        self.fail = collections.defaultdict(list)
        self.hook = {}  # 方法名 → 协程函数，调用落地前先跑它
        self.cards = {}  # 卡片 id → 现在显示的文字
        self.history = []  # 话题 / 群里已有的消息
        self._ids = collections.Counter()

    async def _call(self, name, *what):
        # 先过 hook 再抛错 / 记账：记下来的次序就是真正落地的次序
        if name in self.hook:
            await self.hook[name]()
        if self.fail[name] and (err := self.fail[name].pop(0)) is not None:
            self.rig.note(f"{name} ✗ {err}", *what)
            raise err
        self.rig.note(name, *what)

    def _id(self, kind):
        self._ids[kind] += 1
        return f"om_{kind}{self._ids[kind]}"

    async def reply_card(self, message_id, content="", loading=True):
        await self._call("reply_card", message_id, "（占位卡）" if loading else lines(content))
        return self._id("card")

    async def send_card_to_user(self, open_id, content="", loading=True):
        await self._call("send_card_to_user", open_id, "（占位卡）" if loading else lines(content))
        return self._id("card")

    async def update_card(self, message_id, content, *, card=None, retry=True):
        live = not retry  # 运行中的帧
        await self._call("帧" if live else "update_card", message_id, lines(content), flat(card))
        self.cards[message_id] = content
        if live:
            self.rig.frames += 1
            self.rig.beats = 0

    async def update_card_final(self, message_id, content, *, card=None):
        await self._call("update_card_final", message_id, lines(content), flat(card))
        self.cards[message_id] = content

    async def update_card_with_buttons(self, message_id, content, buttons, flow=False, **kw):
        parts = {k: flat(v) if isinstance(v, (dict, list)) else v for k, v in kw.items() if v}
        shown = [[b["text"], b["value"]] for b in buttons]
        await self._call("update_card_with_buttons", message_id, lines(content), shown, {"flow": flow, **parts})
        self.cards[message_id] = content

    async def reply_text(self, message_id, text):
        await self._call("reply_text", message_id, lines(text))
        return self._id("text")

    async def reply_post(self, message_id, title, body_text):
        await self._call("reply_post", message_id, title, lines(body_text))
        return self._id("text")

    async def send_text_to_user(self, open_id, text):
        await self._call("send_text_to_user", open_id, lines(text))
        return self._id("text")

    async def reply_rich_card(self, message_id, card, text):
        await self._call("reply_rich_card", message_id, lines(text), flat(card))
        return self._id("card")

    async def patch_card(self, message_id, card, text, *, retry=True):
        await self._call("patch_card", message_id, lines(text), flat(card))
        self.cards[message_id] = text

    async def send_rich_card_to_user(self, open_id, card, text):
        await self._call("send_rich_card_to_user", open_id, lines(text), flat(card))
        return self._id("card")

    async def send_post_to_chat(self, chat_id, title, body_text, mention_open_id=""):
        await self._call("send_post_to_chat", chat_id, title, lines(body_text), mention_open_id)
        return self._id("post")

    def save_outbox(self, content, *, kind="result", error="", meta=None):
        self.rig.note("save_outbox", lines(content), {"kind": kind, "error": error, "meta": meta})
        return "outbox.json"

    async def get_bot_open_id(self):
        return SELF

    async def get_message_thread_id(self, message_id):
        return message_id.replace("om_", "omt_")

    async def list_thread_messages(self, *_a, **_kw):
        if "list_thread_messages" in self.hook:
            await self.hook["list_thread_messages"]()
        if self.fail["list_thread_messages"]:
            raise self.fail["list_thread_messages"].pop(0)
        return self.history

    async def list_chat_messages(self, *_a, **_kw):
        return self.history

    async def batch_resolve_names(self, _ids):
        return {}

    async def get_message(self, _mid):
        return None

    def get_card_text(self, message_id):
        return self.cards.get(message_id, "")


# ── 假 agent ──────────────────────────────────────────────────────────────


class FakeInput:
    """运行中进程的输入端，接口同 claude_runner.RunInput。"""

    def __init__(self, rig, proc):
        self.rig, self.proc = rig, proc
        self.open, self.accept = True, True
        self.lost = []
        self.on_turn_result = None

    async def _write(self, kind, body):
        self.rig.note(f"进程收到 {kind}", lines(body))
        return "uid-1" if self.accept else ""

    async def send(self, body, priority="next"):
        return await self._write(f"插话({priority})", body)

    async def steer(self, body):
        return await self._write("改道", body)

    async def cancel_queued(self, uid):
        self.rig.note("进程收到 撤回", uid)
        return self.accept

    def undelivered(self):
        return self.lost

    async def stop(self):
        self.rig.note("进程收到 软中断")
        self.open = False
        self.proc.exit(1)


class FakeProc:
    pid = None

    def __init__(self, rig):
        self.rig, self.returncode, self._gone = rig, None, asyncio.Event()

    def exit(self, code):
        if self.returncode is None:
            self.returncode = code
            self._gone.set()

    def terminate(self):
        self.rig.note("进程收到 SIGTERM")
        self.exit(-15)

    def kill(self):
        self.rig.note("进程收到 SIGKILL")
        self.exit(-9)

    async def wait(self):
        await self._gone.wait()
        return self.returncode


class FakeRun:
    """剧本手里的这次 agent 调用。发事件的方法都会等到卡片刷出对应的那一帧。"""

    def __init__(self, rig, backend, kw):
        self.rig, self.backend, self.kw = rig, backend, kw
        self.proc = FakeProc(rig)
        self.input = None

    def start(self, *, interactive=False, proc=None):
        """进程起来了。interactive = 能往里插话。"""
        self.proc = proc or self.proc
        self.kw["on_process_start"](self.proc)
        if interactive:
            self.input = FakeInput(self.rig, self.proc)
            self.kw["on_input_ready"](self.input)

    async def _and_frame(self, event, frame):
        before = self.rig.frames
        got = event()
        if asyncio.iscoroutine(got):
            await got
        if frame:
            await until(lambda: self.rig.frames > before, "卡片刷新")

    async def tool(self, name, /, frame=True, **inp):
        await self._and_frame(lambda: self.kw["on_tool_use"](name, inp), frame)

    async def text(self, chunk, frame=True):
        await self._and_frame(lambda: self.kw["on_text_chunk"](chunk), frame)

    async def status(self, level, label="", frame=True):
        await self._and_frame(lambda: self.kw["on_status"](level, label), frame)

    def usage(self, **usage):
        self.kw["on_usage"](usage)

    async def beat(self):
        """没有新内容，只走计时的那种帧。"""
        self.rig.beats = 1
        with self.rig.mp.context() as mp:  # 一帧都没推过的话，心跳要等过了首帧延迟才有
            mp.setattr(card_pusher, "FIRST_FRAME_DELAY", 0.0)
            await self._and_frame(self.rig.poke_pushers, True)

    def later(self, seconds):
        self.rig.clock += seconds

    async def stopped(self):
        """等到被停掉（进程退出）。"""
        await self.proc.wait()


async def _out_of_scripts(_rig):
    raise AssertionError("又起了一次 agent，但剧本已经用完")


# ── 测试台 ────────────────────────────────────────────────────────────────


class Rig:
    def __init__(self, mp, tmp_path, runner="claude", name="main", **profile):
        self.mp, self.tmp, self.dispatcher = mp, tmp_path, dispatcher
        self.trace: list = []
        self.scripts: list = []
        self.frames = self.beats = 0
        self.clock = 1_760_000_000.0
        # 每次 / 每台机器不同的字样 → 快照里的写法
        self.names = {str(tmp_path): "<tmp>", f"{datetime.fromtimestamp(SAID_AT):%m-%d %H:%M}": "<说话时间>"}
        self.on_sleep = None  # 长等待开始时跑一次的协程函数（在冷却期间发 /stop 之类）
        self.tasks: list[asyncio.Task] = []
        self.broken: list[AssertionError] = []
        self._mid = 0
        self._pushers: list = []
        profile = {"default_model": MODELS[runner], "allowed_open_ids": {USER, OWNER}, **profile}
        self.bot = BotInstance(
            Profile(
                name=name,
                app_id="cli_x",
                app_secret="secret",
                platform="lark",
                domain="https://open.larksuite.com",
                default_cwd=str(tmp_path),
                runner=runner,
                admin_open_ids={OWNER},
                allowed_group_chat_ids={"*"},
                **profile,
            )
        )
        self.lark = self.bot.feishu = FakeFeishu(self)
        self._stub()
        self.reset()

    def note(self, *what):
        self.trace.append(list(what) if len(what) > 1 else what[0])

    # ── 打桩 ──

    def _stub(self):
        mp = self.mp
        mp.setattr(time, "time", lambda: self.clock)
        mp.setattr(asyncio, "sleep", self._fake_sleep)
        mp.setattr(card_pusher, "MIN_INTERVAL", 0.0)
        mp.setattr(card_pusher, "FIRST_FRAME_DELAY", 3600.0)
        mp.setattr(card_pusher, "heartbeat_interval", lambda _idle: 0.0 if self.beats else 3600.0)
        real_start = card_pusher.CardPusher.start

        def start(pusher):
            self._pushers.append(pusher)
            real_start(pusher)

        mp.setattr(card_pusher.CardPusher, "start", start)
        mp.setattr(run_control, "_ABORT_POLL_INTERVAL_SECONDS", 0.005)
        for backend in ("claude", "codex", "agy", "maka"):
            mp.setattr(agent_runner, f"run_{backend}", self._backend(backend))
        mp.setattr(account_switcher, "emergency_switch_on_limit", self._switch("claude"))
        mp.setattr(codex_account_switcher, "emergency_switch_on_limit", self._switch("codex"))
        self.switch_results: list[dict] = []
        mp.setattr(scheduler, "schedule_wake", self._schedule_wake)
        real_create = ask_user.create

        def create(*a, **kw):
            ask = real_create(*a, **kw)
            self.names[ask.ask_id] = "<提问 id>"
            return ask

        mp.setattr(ask_user, "create", create)
        for key in LIVE_SETTINGS:
            mp.delenv(key, raising=False)
        mp.setenv("QUOTA_NOTIFY_OPEN_ID", OWNER)
        mp.setenv("CALLBACK_PORT", "9981")
        mp.setenv("CC_LARK_CONTROL_PORT", "9982")
        mp.setenv("CC_LARK_CONTROL_TOKEN", "token")
        mp.setenv("CLAUDE_RUNNER", "print")
        mp.setenv("LARK_CARD_HEADER", "1")

    def reset(self):
        """进程级的全局状态归零。"""
        self.mp.setattr(shared, "restart_in_progress", False)
        self.mp.setattr(shared, "restart_committed", False)
        for table in (
            dispatcher._seen_messages,
            interject._INJECTED_BY_MSG,
            recovery._SWITCH_NOTIFY_SENT,
            batches.DISPATCH_PARENTS,
            run_metrics.RUN_CRON,
        ):
            table.clear()
        self.mp.setattr(batches, "WAVE_DEBOUNCE_SEC", 6)
        self.gate = run_control.RunGate(4)
        self.mp.setattr(run_control, "RUN_GATE", self.gate)
        pending_start._ENTRIES.clear()
        dispatcher.configure(bot_loop=asyncio.get_running_loop(), bots={self.bot.profile.name: self.bot})

    async def _fake_sleep(self, delay, result=None):
        if delay < 3:
            return await _sleep(delay, result)
        self.note(f"等 {delay:g} 秒")
        hook, self.on_sleep = self.on_sleep, None
        if hook is not None:
            await hook()
        self.clock += delay
        return await _sleep(0, result)

    def poke_pushers(self):
        for p in self._pushers:
            p._wake.set()

    def _backend(self, name):
        async def run(**kw):
            asked = {k: kw.get(k) for k in ("session_id", "model", "permission_mode")}
            asked["effort"] = kw.get("effort") or kw.get("reasoning_effort")
            asked["ask_user"] = kw.get("on_ask_user") is not None
            asked["system_prompt"] = bool(kw.get("append_system_prompt"))
            asked["env"] = {k: v for k, v in sorted((kw.get("extra_env") or {}).items()) if k.startswith("CC_LARK_")}
            if kw.get("adopt"):
                asked["adopt"] = kw["adopt"]
            self.note(f"起 {name}", lines(kw["message"]), asked)
            script = self.scripts.pop(0) if self.scripts else _out_of_scripts
            one = FakeRun(self, name, kw)
            try:
                got = await script(one)
            except AssertionError as e:  # 剧本自己没走通，不能当成 agent 报错录进快照
                self.broken.append(e)
                raise
            finally:
                if isinstance(one.proc, FakeProc):
                    one.proc.exit(0)
            text, sid, fresh = got if isinstance(got, tuple) else (got, "sid-new", False)
            return text, sid, fresh

        return run

    def _switch(self, name):
        def switch(**kw):
            self.note(f"找能切的 {name} 号", {k: kw[k] for k in sorted(kw)})
            return self.switch_results.pop(0) if self.switch_results else {"switched": None, "reason": "没有别的号"}

        return switch

    def _schedule_wake(self, **kw):
        self.note("schedule_wake", kw)
        return {"ok": True, "fire_at_local": "10-09 18:00"}

    # ── 用户动作 ──

    def event(self, text, *, private=False, topic=TOPIC, user=USER, mid=""):
        self._mid += 1
        mentions = None if private else [NS(key="@_user_1", name="bot", id=NS(open_id=SELF))]
        msg = NS(
            message_id=mid or f"om_user{self._mid}",
            message_type="text",
            content=json.dumps({"text": text if private else f"@_user_1 {text}"}),
            chat_id="oc_private" if private else GROUP,
            chat_type="p2p" if private else "group",
            thread_id="" if private else topic,
            parent_id=None,
            root_id=None,
            mentions=mentions,
            create_time="1760000000000",
        )
        return NS(event=NS(message=msg, sender=NS(sender_id=NS(open_id=user))))

    def send(self, text, **kw) -> asyncio.Task:
        """用户发一条消息；和线上一样每条消息一个协程，不等它跑完。"""
        self.note("👤", lines(text))
        task = asyncio.ensure_future(dispatcher.handle_message_async(self.bot, self.event(text, **kw)))
        self.tasks.append(task)
        return task

    async def recall(self, mid):
        """用户在飞书里撤回一条消息。"""
        self.note("👤 撤回", mid)
        await interject.handle_recall_async(self.bot, NS(event=NS(message_id=mid)))

    def click(self, value, card, user=USER, chat=CHAT):
        self.note("👆", value)
        toast = card_actions.card_action_ext(
            self.bot, value["action"], value, user_id=user, chat_id=chat, clicked_msg_id=card
        )
        self.note("toast", list(toast))

    async def play(self, *scripts, text="帮我看看", **kw):
        """发一条消息，按剧本跑完（每个剧本对应一次 agent 调用）。"""
        self.scripts += scripts
        await self.send(text, **kw)
        await self.settle()

    async def settle(self):
        """所有消息都处理完、后台那些小任务也做完。"""
        done, stuck = await asyncio.wait(self.tasks, timeout=TIMEOUT) if self.tasks else ((), ())
        assert not stuck, f"卡住了，最后几步：{self.trace[-4:]}"
        for task in done:
            task.result()
        me = asyncio.current_task()
        await until(
            lambda: not [t for t in asyncio.all_tasks() if t is not me and _ours(t)],
            lambda: [str(t) for t in asyncio.all_tasks() if t is not me and _ours(t)],
        )

    def run_of(self, user=USER, chat=CHAT):
        return self.bot.active_runs.get_run(user, chat)

    # ── 结果 ──

    async def outcome(self, user=USER, chat=CHAT) -> dict:
        """收尾之后该留下什么、不该留下什么。"""
        cur = await self.bot.store.get_current_raw(user, chat)
        keep = ("session_id", "model_override", "permission_mode", "last_usage", "last_seen_message_id")
        if self.broken:
            raise self.broken[0]
        lock = self.bot.chat_locks.get(chat)
        try:
            metrics = [json.loads(x) for x in (self.tmp / "runs.jsonl").read_text(encoding="utf-8").splitlines()]
        except FileNotFoundError:
            metrics = []
        return {
            "trace": self.trace,
            "session": {k: cur.get(k) for k in keep},
            "runs.jsonl": [{k: v for k, v in m.items() if k != "ts"} for m in metrics],
            "left": {
                "active_run": self.run_of(user, chat) is not None,
                "gate": [self.gate.running, self.gate.waiting],
                "lock": bool(lock and lock.locked()),
                "pending_start": len(pending_start._ENTRIES),
                "resume": [{k: r.get(k) for k in ("reason", "prompt", "progress")} for r in resume_store.load_all()],
                "asks": len(ask_user._PENDING),
            },
        }


def _ours(task) -> bool:
    """仓库里起的协程（pytest 自己的不算）；会话整份写盘那个是定时器，不等。"""
    code = getattr(task.get_coro(), "cr_code", None)
    return bool(code) and "site-packages" not in code.co_filename and "/tests/" not in code.co_filename
