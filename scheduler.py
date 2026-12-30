"""
定时任务调度：cron → 在指定话题群创建新话题 → /spawn 起独立 session 处理。

每条任务在 scheduled_tasks.yaml 里定义：
    - name: my_daily_report
      profile: default
      cron: "50 17 * * *"          # 五段 cron（分 时 日 月 周），timezone 见下
      timezone: "Asia/Shanghai"     # 可选，默认 Asia/Shanghai
      chat_id: oc_xxx               # 在哪个话题群发顶楼消息（必须支持 thread）
      user_id: ou_xxx               # 任务归属人；顶楼消息会 @ 这个人拉订阅
      topic_title: "📅 每日报"
      topic_body: "🧵 接管：整理今天日报"
      # prompt 二选一：内联 prompt（短的） 或 prompt_file（长的，相对 yaml 同目录）
      prompt_file: prompts/my_daily_report.md
      # 或：
      # prompt: |
      #   多行 prompt，承接 session 的全部上下文都靠这段。

调度跑在独立的 BackgroundScheduler 线程里，不依赖 bot_loop 的 asyncio timer。
job 触发时同步 wrapper 用 run_coroutine_threadsafe 把 _fire() 投回 bot_loop 跑实际业务。

为什么不用 AsyncIOScheduler：macOS 上 asyncio 的 timer 走 time.monotonic()，
系统睡眠期间不推进，长跑进程跨睡眠周期会错过 cron。BackgroundScheduler 本身
也基于 monotonic，但配合 misfire_grace_time=None + 每 60s 的 wake-nudger，
唤醒后会立即补跑 + 重算 next_run_time。
"""

from __future__ import annotations

import asyncio
import glob
import json
import os
import re
import threading
import time
import traceback
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import yaml
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

# model / effort 的别名解析 + 校验挪去了 bot_config（dispatch_task 也要用同一套口径）。
# 这里保留私有别名，调用点不变。
import pending_start
from bot_config import _EFFORT_LEVELS  # noqa: F401  （沿用旧名，测试/调试可见）
from bot_config import normalize_effort as _normalize_effort
from bot_config import normalize_model as _normalize_model


# ── 后台 lock reaper：兜底清 stale lock，让链能自愈 ───────────
# 背景：每个定时 task prompt STEP 0 里都有 `mkdir $LOCK` 的并发互斥。正常路径下
# session 跑完会 rmdir，链就续上下一轮；但 PTY runner 早退 / Claude CLI 启动卡死 /
# session crash 等异常路径下，lock 留在那直到下次 cron fire 才被新 session 自检清掉
# （每个 prompt STEP 0 里都有 AGE > 3600 即过期的逻辑）。问题是：如果没新 fire 来
# （比如 reflection 是日级 cron，错过 04:00 就要等明天），链彻底断在那。
# reaper 解决"没新 session 来时也定期清"的兜底问题。
def _lock_globs() -> list[str]:
    """要兜底扫描的 stale-lock glob 列表。部署相关的绝对路径放 env
    CC_LARK_LOCK_GLOBS（冒号分隔），不进代码库；未设置则只兜底扫本仓目录。"""
    env = os.environ.get("CC_LARK_LOCK_GLOBS", "").strip()
    if env:
        return [g.strip() for g in env.split(os.pathsep) if g.strip()]
    return [os.path.join(os.path.dirname(os.path.abspath(__file__)), ".*.lock")]


REAPER_STALE_MINUTES = 60  # 跟 prompt STEP 0 的 3600s 阈值对齐 — 任何 task 都不该跑超过 60min
REAPER_INTERVAL_SECONDS = 300  # 每 5 分钟扫一次


def _reap_stale_locks(stale_minutes: int = REAPER_STALE_MINUTES) -> int:
    """扫已知 lock 目录，rmdir mtime 超过 stale_minutes 的 lock。返回清掉的数量。"""
    now = time.time()
    cleaned = 0
    for pattern in _lock_globs():
        for lock_path in glob.glob(pattern):
            if not os.path.isdir(lock_path):
                continue
            try:
                mtime = os.path.getmtime(lock_path)
            except FileNotFoundError:
                continue  # race: 已被其他人清
            age_min = (now - mtime) / 60
            if age_min <= stale_minutes:
                continue
            try:
                os.rmdir(lock_path)
                cleaned += 1
                print(f"[reaper] cleaned stale lock {lock_path} (age {age_min:.1f}min)", flush=True)
            except FileNotFoundError:
                pass  # race
            except OSError as e:
                # 非空 dir（lock 协议升级后里面写了 pid/start_ts）或权限错 — log 不 crash
                print(f"[reaper] failed to clean {lock_path}: {e}", flush=True)
    return cleaned


def _reap_loop() -> None:
    """每 REAPER_INTERVAL_SECONDS 跑一次 reaper。daemon thread，跟 scheduler 同生命周期。"""
    while True:
        time.sleep(REAPER_INTERVAL_SECONDS)
        try:
            _reap_stale_locks()
        except Exception as e:
            print(f"[reaper] loop error: {e}", flush=True)


# ── 类型契约：main.py 注入的派单入口 ─────────────────────────
# (bot, user_id, chat_id_raw, thread_id, anchor_message_id, prompt) -> coroutine
SpawnFn = Callable[..., Awaitable[None]]


def _as_bool(raw, default: bool) -> bool:
    """yaml / env 的布尔归一：认 true/false/1/0/yes/no/on/off；缺省或看不懂 → default。"""
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    s = str(raw).strip().lower()
    if s in ("1", "true", "yes", "y", "on"):
        return True
    if s in ("0", "false", "no", "n", "off"):
        return False
    return default


def _mention_owner_default() -> bool:
    """顶楼 post 是否 @ 归属人的全局默认。SCHED_MENTION_OWNER=0 全局关掉。

    每条任务可用 yaml 里的 `mention: true/false` 单独覆盖。
    """
    return _as_bool(os.environ.get("SCHED_MENTION_OWNER"), True)


@dataclass
class ScheduledTask:
    name: str
    profile: str
    cron: str
    timezone: str
    chat_id: str
    user_id: str
    topic_title: str
    topic_body: str
    prompt: str
    # 每轮 fire 起的是全新 session（新话题），拿不到任何 /model /effort 历史设置，
    # 所以模型和推理强度只能在任务里声明。空 = 跟随 profile / CLI 默认。
    model: str = ""
    effort: str = ""
    # 顶楼 post 要不要 @ 归属人。@ 的真正作用是把人拉进这条话题的订阅（之后话题内
    # 的回复才会推送到他）；不想被每轮 cron 戳一下就写 mention: false —— 代价是话题
    # 后续消息不再主动推给你，得自己点进群里的话题看。默认跟随
    # SCHED_MENTION_OWNER（未设 = 开）。
    mention: bool = True
    # 只跑一次：到点照常开话题跑，跑起来以后条目自动删掉（留档在 data/agent_crons/removed/）。
    # 给「12 月 27 号 10 点回来复查」这种定点任务用——以前只能写一条按年循环的 cron，
    # 再在 prompt 里叮嘱 agent 跑完自己 cancel_cron（忘了或者那轮崩了，明年同一天还会再跑）。
    once: bool = False

    @staticmethod
    def _primary_user(raw_user_id: str, name: str) -> str:
        """user_id 归一成单个 open_id。

        yaml 里常直接引 ${SPX_ALLOWED_OPEN_IDS} 这类 env，而它是逗号分隔的白名单串。
        顶楼 post 的 at tag 只认单个 open_id：塞逗号串进去 Lark 不报错，但解析不出
        mention，渲染成一个光秃秃的「@」，归属人收不到任何通知（实测 message.mentions 为空）。
        取第一个 id 当归属人。"""
        parts = [p.strip() for p in str(raw_user_id).split(",") if p.strip()]
        if len(parts) > 1:
            print(
                f"[scheduler] task {name!r}: user_id 给了 {len(parts)} 个 open_id，"
                f"取第一个 {parts[0]} 作归属人（@ 只能 at 单人）",
                flush=True,
            )
        return parts[0] if parts else ""

    @classmethod
    def from_dict(cls, raw: dict, base_dir: str) -> ScheduledTask:
        # prompt 与 prompt_file 二选一
        prompt_inline = raw.get("prompt")
        prompt_file = raw.get("prompt_file")
        if prompt_inline and prompt_file:
            raise ValueError(f"task {raw.get('name')!r}: prompt 和 prompt_file 只能写一个")
        if not prompt_inline and not prompt_file:
            raise ValueError(f"task {raw.get('name')!r}: 缺少 prompt 或 prompt_file")

        if prompt_file:
            # 相对路径以 yaml 同目录为根
            path = prompt_file if os.path.isabs(prompt_file) else os.path.join(base_dir, prompt_file)
            if not os.path.exists(path):
                raise FileNotFoundError(f"task {raw.get('name')!r}: prompt_file 不存在 {path!r}")
            with open(path, encoding="utf-8") as f:
                prompt_text = f.read()
        else:
            prompt_text = str(prompt_inline)

        missing = [k for k in ("name", "profile", "cron", "chat_id", "user_id") if not raw.get(k)]
        if missing:
            raise ValueError(f"task 缺少字段: {', '.join(missing)} (raw={raw!r})")
        return cls(
            name=str(raw["name"]),
            profile=str(raw["profile"]),
            cron=str(raw["cron"]),
            timezone=str(raw.get("timezone") or "Asia/Shanghai"),
            chat_id=str(raw["chat_id"]),
            user_id=cls._primary_user(raw["user_id"], str(raw["name"])),
            topic_title=str(raw.get("topic_title") or raw["name"]),
            topic_body=str(raw.get("topic_body") or "🧵 定时任务"),
            prompt=prompt_text,
            model=_normalize_model(str(raw.get("model") or "")),
            effort=_normalize_effort(str(raw.get("effort") or ""), f"task {raw.get('name')!r}"),
            mention=_as_bool(raw.get("mention"), _mention_owner_default()),
            once=_as_bool(raw.get("once"), False),
        )


def _load_tasks(path: str) -> list[ScheduledTask]:
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        text = f.read()
    # 支持在 yaml 里写 ${SPX_DISPATCH_CHAT_ID} 这类引用，避免把 chat_id 直接落到代码库
    text = os.path.expandvars(text)
    raw = yaml.safe_load(text) or []
    if not isinstance(raw, list):
        raise ValueError(f"{path} 顶层必须是 list")
    base_dir = os.path.dirname(os.path.abspath(path))
    return [ScheduledTask.from_dict(item, base_dir) for item in raw]


# name -> async _fire；供 fire_task_now（HTTP /trigger 路径）await
_TASK_REGISTRY: dict[str, Callable[[], Awaitable[None]]] = {}
# job_id -> chat_id：list_crons 按 chat 过滤的作用域表。
# wake job 在 schedule_wake 里登记；yaml 任务（含 agent cron）在注册 job 时登记。
_JOB_CHAT_SCOPE: dict[str, str] = {}
# 全局：start_scheduler 把构造好的 scheduler 和加载状态放这里，/reload 复用
_STATE: dict = {"scheduler": None, "config_path": None, "bots": None, "bot_loop": None, "spawn_fn": None}


@dataclass(frozen=True)
class ThreadDelivery:
    """到点之后怎么把活送进话题。实现都在 dispatcher（在本模块上层），由 main 启动时注入。"""

    # 定时唤醒：bot 自己贴一行公告 + 进程内直投；送不成返回 False
    wake_thread_announced: Callable[..., Awaitable[bool]]
    # 退路：借用户身份 @bot
    wake_thread_as_user: Callable[..., Awaitable[bool]]
    # 重启续跑：把续跑指令直投进原话题
    resume_run_internal: Callable[..., Awaitable[bool]]
    # 重启时收到了还没开跑的消息，原样重放
    replay_pending_start: Callable[..., Awaitable[None]]
    # 告诉用户「这条没有自动续跑」和原因
    notify_resume_skipped: Callable[..., Awaitable[None]]
    # 上个进程硬死时留在「运行中」的旧卡片，补成「被中断」
    close_orphaned_card: Callable[..., Awaitable[None]]
    # 消息去重表：查一次就等于占上，之后平台重推同一条会被忽略
    is_duplicate_event: Callable[[str, str], bool]


_delivery: ThreadDelivery | None = None


def configure_delivery(delivery: ThreadDelivery) -> None:
    global _delivery
    _delivery = delivery


def _thread_delivery() -> ThreadDelivery:
    if _delivery is None:
        raise RuntimeError("scheduler 还没注入 ThreadDelivery（main 启动时该调 configure_delivery）")
    return _delivery


# ── 只跑一次的定时任务（yaml 里 once: true）─────────────────────
# 每条 once 任务第一次被加载时，把「该在哪一刻跑」记到 data/agent_crons/once_state.json。
# 靠这份记录做三件事：
#   · 跑之前先认领（claimed）：同一条任务最多真正开跑一次，重载 / 重启撞上也不会跑两遍；
#   · 条目还在、时刻已过、又没被认领 = bot 当时不在线错过了 → 重载 / 启动时补跑，
#     并在 prompt 里告诉 agent 原定时刻；
#   · 话题还没开出来就失败的（Lark 一时发不出去）按 _ONCE_RETRY_DELAYS 重试，
#     话题已经开出来的不重试（免得同一件事开出两条话题）。
_ONCE_LOCK = threading.Lock()
_RELOAD_LOCK = threading.RLock()  # reload_tasks 会被 HTTP 线程和 once 收尾线程同时调
_YAML_LOCK = threading.Lock()  # 本进程内改 scheduled_tasks.yaml 的两处互斥
_ONCE_NAMES: set[str] = set()  # 当前已注册的 once 任务名（list_crons 标注用）
_ONCE_MAX_ATTEMPTS = 3
_ONCE_RETRY_DELAYS = (120, 600)  # 第 1、2 次失败后隔多少秒再试
_ONCE_CLAIM_STALE_SEC = 600  # 认领了这么久条目还在 = 那次没收尾（进程中途没了）


def _once_state_path() -> str:
    override = (os.environ.get("CC_LARK_ONCE_STATE") or "").strip()
    if override:
        return override
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "agent_crons", "once_state.json")


def _once_load() -> dict[str, dict]:
    try:
        with open(_once_state_path(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as e:
        print(f"[scheduler/once] ⚠️ 读取状态失败: {type(e).__name__}: {e}", flush=True)
        return {}


def _once_save(data: dict[str, dict]) -> None:
    path = _once_state_path()
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except Exception as e:
        print(f"[scheduler/once] ⚠️ 保存状态失败: {type(e).__name__}: {e}", flush=True)


def _once_plan(tasks: list[ScheduledTask], now: datetime | None = None) -> tuple[dict[str, str], set[str]]:
    """对齐 once 任务的落盘状态。返回 (错过的: 任务名 -> 原定时刻, 认领过却没收尾的任务名)。

    状态里没有的任务（新建的）和 cron 被改过的任务，从现在起算下一次；yaml 里已经
    没有的任务，状态一并清掉。"""
    now = now or datetime.now(ZoneInfo("Asia/Shanghai"))
    missed: dict[str, str] = {}
    spent: set[str] = set()
    with _ONCE_LOCK:
        state = _once_load()
        keep: dict[str, dict] = {}
        for t in tasks:
            if not t.once:
                continue
            rec = state.get(t.name)
            if not isinstance(rec, dict) or rec.get("cron") != t.cron or rec.get("tz") != t.timezone:
                try:
                    due = CronTrigger.from_crontab(t.cron, timezone=t.timezone).get_next_fire_time(None, now)
                except Exception:
                    continue
                rec = {"cron": t.cron, "tz": t.timezone, "due": due.isoformat() if due else "", "attempts": 0}
            keep[t.name] = rec
            if rec.get("claimed"):
                if now.timestamp() - float(rec["claimed"]) > _ONCE_CLAIM_STALE_SEC:
                    spent.add(t.name)
                continue
            try:
                due_dt = datetime.fromisoformat(rec.get("due") or "")
            except ValueError:
                continue
            if due_dt <= now:
                missed[t.name] = due_dt.astimezone(ZoneInfo(t.timezone)).strftime("%m/%d %H:%M")
        if keep != state:
            _once_save(keep)
    return missed, spent


def _once_claim(name: str) -> bool:
    """认领这一次运行。已经被认领过（跑过 / 正在跑）或任务已不在 → False。"""
    with _ONCE_LOCK:
        state = _once_load()
        rec = state.get(name)
        if not isinstance(rec, dict) or rec.get("claimed"):
            return False
        rec["claimed"] = time.time()
        rec["attempts"] = int(rec.get("attempts") or 0) + 1
        _once_save(state)
        return True


def _once_release(name: str) -> int:
    """这一次没跑成、话题也没开出来：放开认领，留给重试 / 补跑。返回已经试过几次。"""
    with _ONCE_LOCK:
        state = _once_load()
        rec = state.get(name)
        if not isinstance(rec, dict):
            return _ONCE_MAX_ATTEMPTS
        rec.pop("claimed", None)
        _once_save(state)
        return int(rec.get("attempts") or 0)


def _once_attempts(name: str) -> int:
    with _ONCE_LOCK:
        rec = _once_load().get(name)
    return int(rec.get("attempts") or 0) if isinstance(rec, dict) else _ONCE_MAX_ATTEMPTS


def _once_remove(task: ScheduledTask, why: str) -> bool:
    """把跑过的一次性任务从 yaml 里删掉（走 cron_store.cancel：留档 + 重载）。"""
    import cron_store

    try:
        with _YAML_LOCK:
            res = cron_store.cancel(
                task.name, chat_id=task.chat_id, reload_fn=reload_tasks, path=_STATE.get("config_path") or None
            )
    except Exception as e:
        res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    if res.get("ok"):
        print(
            f"[scheduler/once] 🧹 {task.name}「{task.topic_title}」{why}，条目已删（留档 {res.get('stash')}）",
            flush=True,
        )
        return True
    # 删不掉也不会再跑：认领标记还在，下次触发会被 _once_claim 挡住。
    print(
        f"[scheduler/once] ⚠️ {task.name}「{task.topic_title}」{why}，但条目没删掉: "
        f"{res.get('error')}（已记为跑过，不会再触发）",
        flush=True,
    )
    return False


def _arm_once_job(task: ScheduledTask, bot, run_date: datetime, *, late_from: str = "", late_due: str = "") -> None:
    """排一发补跑 / 重试（DateTrigger）。同一条任务只留最新的一发。

    一次性任务的补跑和重试、重复任务错过那一轮的补跑（带 late_due）都走这里。"""
    sched, bot_loop, spawn_fn = _STATE["scheduler"], _STATE["bot_loop"], _STATE["spawn_fn"]
    if sched is None:
        return
    fire = _make_async_fire(task, bot, spawn_fn, late_from=late_from, late_due=late_due)
    job_id = f"{task.name}__once" if task.once else f"{task.name}__late"
    sched.add_job(
        _make_sync_fire(task.name, fire, bot_loop),
        trigger=DateTrigger(run_date=run_date),
        id=job_id,
        name=job_id,
        replace_existing=True,
        misfire_grace_time=None,
        coalesce=True,
        max_instances=1,
    )


def _once_after_load(tasks: list[ScheduledTask], bots: dict, missed: dict[str, str], spent: set[str]) -> None:
    """任务注册完之后：错过的排补跑，认领过却没收尾的把条目收掉。"""
    sched = _STATE["scheduler"]
    if sched is None or not (missed or spent):
        return
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    for task in tasks:
        bot = bots.get(task.profile)
        if bot is None:
            continue
        if task.name in missed:
            print(
                f"[scheduler/once] ⏰ {task.name}「{task.topic_title}」原定 {missed[task.name]} "
                f"没跑成（bot 当时在重启或不在线），5 秒后补跑",
                flush=True,
            )
            _arm_once_job(task, bot, now + timedelta(seconds=5), late_from=missed[task.name])
        elif task.name in spent:
            # 不在重载里直接改 yaml（改完又要重载）：隔 1 秒另起一发
            sched.add_job(
                lambda t=task: _once_remove(t, "上次触发后没收尾"),
                trigger=DateTrigger(run_date=now + timedelta(seconds=1)),
                id=f"{task.name}__once_gc",
                name=f"{task.name}__once_gc",
                replace_existing=True,
                misfire_grace_time=None,
            )


def _spawn_never_started(result) -> str:
    """spawn_fn 的返回值里「会话根本没起来」的原因，起来过（跑完 / 跑到一半出错 / 被人停了）返回空串。

    spawn_fn（relay.spawning.handle_spawn）不抛异常，失败是返回 (False, 原因)。以前这里不看返回值，
    话题 id 拿不到、占位卡发不出去都照样打一行 done：2026-12-30 09:15 一条一次性任务就这样没了，
    条目删了、会话没起、也没人被告知。跑起来之后才失败的，话题里的卡片已经写明，这里不再多说。
    """
    if not (isinstance(result, tuple) and len(result) == 2 and result[0] is False):
        return ""
    reason = str(result[1] or "没有给出原因")
    return "" if reason.startswith(_SPAWN_RAN_PREFIX) else reason[:200]


# handle_spawn 在「会话起来过、但跑失败或被停了」时返回的原因以这几个字开头（两边一起改）
_SPAWN_RAN_PREFIX = "agent 运行失败"


async def _once_failed(task: ScheduledTask, bot, *, anchor: str, err: str) -> None:
    """一次性任务这一发没成之后怎么办：话题没开出来就重试，开出来了就在话题里说明。

    话题开出来的那一刻条目已经删了（见 _make_async_fire），这里不用再删。"""
    if anchor:
        # 话题已经在了：再跑一遍就是第二条话题，所以不重试，只说明
        try:
            await bot.feishu.reply_text(
                anchor,
                f"⚠️ 这条一次性定时任务没能跑起来或中途出错（{err}）。任务已收掉，不会再自动跑；"
                "需要的话让 AI 重新排一次。",
            )
        except Exception as e:
            print(f"[scheduler/once] ⚠️ {task.name} 失败说明没发出去: {type(e).__name__}: {e}", flush=True)
        return
    attempts = _once_attempts(task.name)
    if attempts < _ONCE_MAX_ATTEMPTS:
        delay = _ONCE_RETRY_DELAYS[min(attempts, len(_ONCE_RETRY_DELAYS)) - 1]
        _once_release(task.name)
        print(
            f"[scheduler/once] 🔁 {task.name}「{task.topic_title}」第 {attempts} 次没跑成（{err}），{delay} 秒后重试",
            flush=True,
        )
        _arm_once_job(task, bot, datetime.now(ZoneInfo("Asia/Shanghai")) + timedelta(seconds=delay))
        return
    await asyncio.to_thread(_once_remove, task, f"话题一直开不出来（试了 {attempts} 次：{err}）")


# ── 重复任务：错过的那一轮回来后补跑 ─────────────────────────────
# 每条重复任务记着「下一次该跑的时刻」（data/agent_crons/due_state.json），到点开跑时
# 往后推一格。重载 / 启动时发现那个时刻已经过了却没被推过 = 那一轮没跑：bot 正在重启，
# 或者 reload_tasks 全删全加正好落在触发的那一秒把它吞了。还在补跑窗口内就补一轮，
# 并在 prompt 开头告诉 agent 原定时刻。以前这种情况静默跳过，日报 / 巡检就少一份。
# 窗口默认 30 分钟，CC_LARK_CRON_MISSED_GRACE_MIN 可改，设 0 = 不补。
_DUE_LOCK = threading.Lock()
_DUE_GRACE_DEFAULT_MIN = 30.0


def _due_state_path() -> str:
    override = (os.environ.get("CC_LARK_DUE_STATE") or "").strip()
    if override:
        return override
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "agent_crons", "due_state.json")


def _due_grace_sec() -> float:
    raw = (os.environ.get("CC_LARK_CRON_MISSED_GRACE_MIN") or "").strip()
    try:
        minutes = float(raw) if raw else _DUE_GRACE_DEFAULT_MIN
    except ValueError:
        minutes = _DUE_GRACE_DEFAULT_MIN
    return max(0.0, minutes * 60)


def _due_load() -> dict[str, dict]:
    try:
        with open(_due_state_path(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as e:
        print(f"[scheduler/late] ⚠️ 读取状态失败: {type(e).__name__}: {e}", flush=True)
        return {}


def _due_save(data: dict[str, dict]) -> None:
    path = _due_state_path()
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except Exception as e:
        print(f"[scheduler/late] ⚠️ 保存状态失败: {type(e).__name__}: {e}", flush=True)


def _next_due(task: ScheduledTask, after: datetime) -> str:
    """after 之后（不含 after 那一刻）下一次该跑的时刻；cron 非法或再也不跑 → 空串。"""
    try:
        trig = CronTrigger.from_crontab(task.cron, timezone=task.timezone)
        # 往后挪一秒：now 正好踩在触发时刻上时，「下一次」不能还是这一次
        nxt = trig.get_next_fire_time(None, after + timedelta(seconds=1))
    except Exception:
        return ""
    return nxt.isoformat() if nxt else ""


def _due_plan(tasks: list[ScheduledTask], now: datetime | None = None) -> dict[str, tuple[str, str]]:
    """对齐重复任务的「下一次该跑的时刻」。

    返回 错过且还在补跑窗口内的：任务名 -> (状态里记的那个时刻, 给人看的原定时刻)。
    新任务、改过 cron 的任务从现在起算；错过太久的不补，直接排下一次。"""
    now = now or datetime.now(ZoneInfo("Asia/Shanghai"))
    grace = _due_grace_sec()
    missed: dict[str, tuple[str, str]] = {}
    with _DUE_LOCK:
        state = _due_load()
        keep: dict[str, dict] = {}
        for t in tasks:
            if t.once:
                continue
            rec = state.get(t.name)
            fresh = {"cron": t.cron, "tz": t.timezone, "due": _next_due(t, now)}
            if not isinstance(rec, dict) or rec.get("cron") != t.cron or rec.get("tz") != t.timezone:
                keep[t.name] = fresh
                continue
            try:
                due_dt = datetime.fromisoformat(rec.get("due") or "")
            except ValueError:
                keep[t.name] = fresh
                continue
            if due_dt > now:
                keep[t.name] = rec
                continue
            late_sec = (now - due_dt).total_seconds()
            if grace and late_sec <= grace:
                keep[t.name] = rec  # 留着原来的时刻：补跑那一发凭它认领
                missed[t.name] = (rec["due"], due_dt.astimezone(ZoneInfo(t.timezone)).strftime("%m/%d %H:%M"))
            else:
                if grace:
                    print(
                        f"[scheduler/late] ⏭ {t.name}「{t.topic_title}」原定 "
                        f"{due_dt.strftime('%m/%d %H:%M')} 那一轮没跑，已过 {late_sec / 60:.0f} 分钟，"
                        "超出补跑窗口，不补",
                        flush=True,
                    )
                keep[t.name] = fresh
        if keep != state:
            _due_save(keep)
    return missed


def _due_claim(task: ScheduledTask, expect: str = "", now: datetime | None = None) -> bool:
    """这一轮开跑前，把「下一次该跑的时刻」往后推一格。

    expect 为空：到点的正常触发，总能跑。
    expect 非空：补跑那一发，只有那一轮还没人跑过（状态里的时刻没被推过）才跑。"""
    now = now or datetime.now(ZoneInfo("Asia/Shanghai"))
    with _DUE_LOCK:
        state = _due_load()
        rec = state.get(task.name)
        if expect and (not isinstance(rec, dict) or rec.get("due") != expect):
            return False
        state[task.name] = {"cron": task.cron, "tz": task.timezone, "due": _next_due(task, now)}
        _due_save(state)
    return True


def _due_after_load(tasks: list[ScheduledTask], bots: dict, missed: dict[str, tuple[str, str]]) -> None:
    """任务注册完之后，给错过的那一轮排补跑。"""
    if _STATE["scheduler"] is None or not missed:
        return
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    for task in tasks:
        if task.name not in missed or bots.get(task.profile) is None:
            continue
        due, label = missed[task.name]
        print(
            f"[scheduler/late] ⏰ {task.name}「{task.topic_title}」原定 {label} 那一轮没跑"
            "（bot 当时在重启或不在线），5 秒后补跑",
            flush=True,
        )
        _arm_once_job(task, bots[task.profile], now + timedelta(seconds=5), late_from=label, late_due=due)


def list_tasks() -> list[str]:
    """返回所有已注册的任务名（手动触发查表用）。"""
    return sorted(_TASK_REGISTRY.keys())


async def fire_task_now(name: str) -> None:
    """手动触发一条任务（绕过 cron）。任务必须已通过 start_scheduler 注册。

    跑在 bot_loop 里（由 http_server 的 _submit 投入），可以直接 await async _fire。
    """
    fn = _TASK_REGISTRY.get(name)
    if fn is None:
        raise KeyError(f"task {name!r} 不存在；已注册: {list_tasks()}")
    # 手动触发是「现在试跑一遍」：一次性任务不因此算跑过，到点仍会自己跑、跑完才删。
    await fn(manual=True)


# ── wake_me_in 落盘 ────────────────────────────────────────
# 一次性唤醒以前只活在内存 BackgroundScheduler 里：/restart 一次，所有排队中的
# wake 静默蒸发（等 CI 的那条话题永远醒不来，也没人通知）。这里把每条 pending
# wake 写进 data/pending_wakes.json，启动时重装；重启期间错过时间的立即补跑。

_WAKE_STORE_LOCK = threading.Lock()


def _wake_store_path() -> str:
    override = (os.environ.get("CC_LARK_WAKE_STORE") or "").strip()
    if override:
        return override
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "pending_wakes.json")


def _load_pending_wakes() -> dict[str, dict]:
    path = _wake_store_path()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as e:
        print(f"[scheduler/wake] ⚠️ 读取 {path} 失败: {type(e).__name__}: {e}", flush=True)
        return {}


def _save_pending_wakes(data: dict[str, dict]) -> None:
    path = _wake_store_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _persist_wake(rec: dict) -> None:
    with _WAKE_STORE_LOCK:
        data = _load_pending_wakes()
        data[rec["job_id"]] = rec
        try:
            _save_pending_wakes(data)
        except Exception as e:
            print(f"[scheduler/wake] ⚠️ 落盘 {rec['job_id']} 失败: {type(e).__name__}: {e}", flush=True)


def _unpersist_wake(job_id: str) -> None:
    with _WAKE_STORE_LOCK:
        data = _load_pending_wakes()
        if job_id in data:
            data.pop(job_id, None)
            try:
                _save_pending_wakes(data)
            except Exception as e:
                print(f"[scheduler/wake] ⚠️ 清理落盘 {job_id} 失败: {type(e).__name__}: {e}", flush=True)


def list_pending_wakes() -> list[dict]:
    """当前落盘的待触发唤醒（调试 / /status 用）。"""
    with _WAKE_STORE_LOCK:
        return sorted(_load_pending_wakes().values(), key=lambda r: r.get("fire_at", ""))


def get_pending_wakes_for_thread(thread_id: str, chat_id: str | None = None) -> list[dict]:
    """查询指定 thread_id（及可选 chat_id）下所有未触发的 wake 记录。"""
    if not thread_id:
        return []
    with _WAKE_STORE_LOCK:
        data = _load_pending_wakes()
        matched = []
        for r in data.values():
            if r.get("thread_id") == thread_id:
                if chat_id and r.get("chat_id") != chat_id:
                    continue
                matched.append(dict(r))
        return sorted(matched, key=lambda x: x.get("fire_at", ""))


def cancel_wake(*, job_id: str | None = None, thread_id: str | None = None, chat_id: str | None = None) -> dict:
    """取消排定的待触发唤醒任务。

    可按 job_id 精确取消，或按 thread_id 批量取消本话题下的所有待唤醒。
    提供 chat_id 时做群组作用域校验（防止跨群操作）。
    """
    job_id = (job_id or "").strip() or None
    thread_id = (thread_id or "").strip() or None
    chat_id = (chat_id or "").strip() or None

    if not job_id and not thread_id:
        return {
            "ok": False,
            "error": "Either `job_id` or `thread_id` must be provided to cancel a wake.",
            "cancelled": [],
            "count": 0,
        }

    sched = _STATE.get("scheduler")
    cancelled = []

    with _WAKE_STORE_LOCK:
        data = _load_pending_wakes()
        to_cancel_ids = []
        for jid, rec in data.items():
            if job_id and jid != job_id:
                continue
            if thread_id and rec.get("thread_id") != thread_id:
                continue
            if chat_id and rec.get("chat_id") != chat_id:
                continue
            to_cancel_ids.append(jid)

        for jid in to_cancel_ids:
            rec = data.pop(jid)
            cancelled.append(
                {
                    "job_id": jid,
                    "thread_id": rec.get("thread_id"),
                    "chat_id": rec.get("chat_id"),
                    "fire_at": rec.get("fire_at"),
                    "minutes": rec.get("minutes"),
                    "note": rec.get("note"),
                }
            )
            _JOB_CHAT_SCOPE.pop(jid, None)

            # 从 APScheduler 内存中删除 job
            if sched is not None and hasattr(sched, "remove_job"):
                try:
                    sched.remove_job(jid)
                except Exception:
                    pass

        if to_cancel_ids:
            try:
                _save_pending_wakes(data)
            except Exception as e:
                print(f"[scheduler/wake] ⚠️ 落盘保存 cancel 结果失败: {type(e).__name__}: {e}", flush=True)

    for c in cancelled:
        print(f"[scheduler/wake] 🛑 已取消 {c['job_id']} (thread={c['thread_id']}, note={c['note']!r})", flush=True)

    return {"ok": True, "count": len(cancelled), "cancelled": cancelled}


_WAKE_NOTE_HEAD = "你当时留下的待办 / 要检查的事：\n"
_WAKE_NOTE_TAIL = "\n\n请据此继续；需要更多上下文可读本话题历史或相关文件。处理完按正常方式回复即可。"
_WAKE_RETRY_RE = re.compile(r"这是第 (\d+) 次自动补跑")
# 唤醒那一轮没跑成时隔多久补跑（分钟）；补到头还不成就不再排，由失败卡交回给人。
WAKE_RETRY_DELAYS_MIN = (5, 15, 30)


def _build_wake_prompt(rec: dict) -> str:
    minutes = rec.get("minutes")
    note = (rec.get("note") or "").strip()
    late = ""
    if rec.get("late_from"):
        late = f"（⚠️ bot 在原定时间 {rec['late_from']} 前重启过，这次唤醒是重启后的补跑，实际比原计划晚了一些）"
    if rec.get("retry_n"):
        late += (
            f"（⚠️ 上一次唤醒那一轮没跑成：{rec.get('retry_why') or '出错了'}。"
            f"这是第 {rec['retry_n']} 次自动补跑，比原计划晚了；"
            "先看本话题最近的卡片，上一轮已经生效的写操作不要重复）"
        )
    return (
        f"[⏰ 自动唤醒] 你在大约 {minutes} 分钟前给自己排了这次唤醒。{late}\n{_WAKE_NOTE_HEAD}{note}{_WAKE_NOTE_TAIL}"
    )


def parse_wake_prompt(prompt: str) -> dict | None:
    """_build_wake_prompt 的逆运算：取回 note 和已经补跑过几次；不是唤醒 prompt 返回 None。"""
    head, sep, rest = (prompt or "").partition(_WAKE_NOTE_HEAD)
    # 标记必须在开头（前面最多一个 @bot）：拼了话题历史的全文里也可能夹着上一次唤醒的原文
    if not sep or "[⏰ 自动唤醒]" not in head[:40]:
        return None
    # note 里可能恰好有同样的结束语，取最后一处
    note = rest.rpartition(_WAKE_NOTE_TAIL)[0] if _WAKE_NOTE_TAIL in rest else rest
    # 报错原文排在次数前面，取最后一处
    n = _WAKE_RETRY_RE.findall(head)
    return {"note": note.strip(), "retry_n": int(n[-1]) if n else 0}


def _build_wake_announce(rec: dict) -> str:
    """群里可见的那一行人话公告——只说"我自己醒了、要干啥"，长 prompt 不铺屏（只进 session）。"""
    note = " ".join((rec.get("note") or "").strip().split())
    if len(note) > 180:
        note = note[:180] + "…"
    late = "（bot 重启后的补跑）" if rec.get("late_from") else ""
    if rec.get("retry_n"):
        return f"⏰ 自动唤醒{late}：上一次唤醒那一轮没跑成，这是第 {rec['retry_n']} 次自动补跑，我接着干 —— {note}"
    return f"⏰ 自动唤醒{late}：{rec.get('minutes')} 分钟前排的这次唤醒到点了，我接着干 —— {note}"


def _arm_wake(bot, rec: dict, run_date: datetime, *, persist: bool = True) -> None:
    """把一条 wake 记录挂到 scheduler（DateTrigger）。persist=True 时同时落盘。

    fire 时走 ThreadDelivery.wake_thread_announced：bot 先以**自己的身份**在话题里贴一行
    「这次唤醒要干啥」的公告，再把完整 prompt 进程内直投给自己（等 per-chat 锁排队不丢、
    resume 本话题 session）。不再借 owner 身份 @bot——那条看着像用户自己说的话，还把整段
    prompt 铺在群里刷屏。直投失败退 send-as-user（仅 spx 有 user 身份），再失败退 spawn_fn(handle_spawn)。
    """
    sched = _STATE["scheduler"]
    bot_loop = _STATE["bot_loop"]
    spawn_fn = _STATE["spawn_fn"]
    job_id = rec["job_id"]
    chat_id, thread_id, anchor, user = rec["chat_id"], rec["thread_id"], rec["anchor"], rec["user_id"]
    wake_prompt = _build_wake_prompt(rec)
    wake_announce = _build_wake_announce(rec)
    _JOB_CHAT_SCOPE[job_id] = chat_id  # list_crons 按 chat 过滤用

    def _fire():
        # 若已被取消（不再处于落盘记录中），直接跳过
        with _WAKE_STORE_LOCK:
            if job_id not in _load_pending_wakes():
                print(f"[scheduler/wake] ℹ️ {job_id} 已在触发前被取消，跳过执行", flush=True)
                _JOB_CHAT_SCOPE.pop(job_id, None)
                return

        async def _do():
            # 轮到它真正执行了才从落盘里清掉（以前投出去就清，投完还没执行就重启会丢）。
            # 往下到 wake_thread_announced 登记（pending_start）为止没有 await，中间断不开。
            _unpersist_wake(job_id)
            try:
                delivery = _thread_delivery()
                # 公告（bot 身份、一行人话）+ 进程内直投（完整 prompt 只进 session）。
                if await delivery.wake_thread_announced(
                    bot,
                    user_id=user,
                    chat_id_raw=chat_id,
                    thread_id=thread_id,
                    anchor_msg_id=anchor,
                    prompt=wake_prompt,
                    announce=wake_announce,
                ):
                    return
                # 直投没成才退回老的 send-as-user @bot（只有 spx profile 的 lark-cli 有 user 身份）。
                print(f"[scheduler/wake] ⚠️ {job_id} 进程内直投未成功，回退 send-as-user", flush=True)
                if await delivery.wake_thread_as_user(bot, anchor, wake_prompt):
                    return
                print(f"[scheduler/wake] ⚠️ {job_id} send-as-user 未成功，回退 handle_spawn", flush=True)
            except Exception as e:
                print(f"[scheduler/wake] ⚠️ {job_id} 唤醒异常 {type(e).__name__}: {e}，回退 handle_spawn", flush=True)
            try:
                await spawn_fn(
                    bot,
                    user_id=user,
                    chat_id_raw=chat_id,
                    thread_id=thread_id,
                    anchor_message_id=anchor,
                    prompt=wake_prompt,
                )
            except Exception as e:
                print(f"[scheduler/wake] ❌ {job_id} 回退 spawn 也失败: {type(e).__name__}: {e}", flush=True)

        try:
            asyncio.run_coroutine_threadsafe(_do(), bot_loop)
            print(f"[scheduler/wake] 🔔 fire {job_id} → chat={chat_id[:12]}... thread={thread_id[:12]}...", flush=True)
        except Exception as e:
            print(f"[scheduler/wake] ❌ {job_id} submit 失败: {type(e).__name__}: {e}", flush=True)
        finally:
            _JOB_CHAT_SCOPE.pop(job_id, None)  # 一次性 job 跑完即出作用域表

    sched.add_job(
        _fire,
        trigger=DateTrigger(run_date=run_date),
        id=job_id,
        name=job_id,
        # 系统睡眠跨过 fire 时间也补跑（醒来后 wake-nudger 会拉起）；一次性，跑完自删。
        misfire_grace_time=None,
        coalesce=True,
        max_instances=1,
    )
    if persist:
        _persist_wake(rec)


def restore_pending_wakes() -> tuple[int, int]:
    """启动时把落盘的 pending wake 重新挂上。返回 (恢复数, 其中已过期立即补跑数)。

    过期的（重启期间错过 fire 时间）改到 5s 后补跑，并在 prompt 里注明是补跑。
    profile 已不存在的记录直接丢弃。
    """
    bots = _STATE["bots"] or {}
    tz = ZoneInfo("Asia/Shanghai")
    now = datetime.now(tz)
    with _WAKE_STORE_LOCK:
        data = _load_pending_wakes()
    if not data:
        return (0, 0)
    restored = late = 0
    dropped: list[str] = []
    for job_id, rec in sorted(data.items(), key=lambda kv: kv[1].get("fire_at", "")):
        bot = bots.get(rec.get("profile") or "")
        if bot is None or not (rec.get("chat_id") and rec.get("thread_id")):
            dropped.append(job_id)
            continue
        try:
            run_date = datetime.fromisoformat(rec.get("fire_at") or "")
            if run_date.tzinfo is None:
                run_date = run_date.replace(tzinfo=tz)
        except ValueError:
            dropped.append(job_id)
            continue
        if run_date <= now + timedelta(seconds=5):
            rec["late_from"] = run_date.astimezone(tz).strftime("%m/%d %H:%M")
            run_date = now + timedelta(seconds=5)
            late += 1
        try:
            _arm_wake(bot, rec, run_date, persist=bool(rec.get("late_from")))
            restored += 1
        except Exception as e:
            print(f"[scheduler/wake] ⚠️ 恢复 {job_id} 失败: {type(e).__name__}: {e}", flush=True)
            dropped.append(job_id)
    if dropped:
        with _WAKE_STORE_LOCK:
            data = _load_pending_wakes()
            for job_id in dropped:
                data.pop(job_id, None)
            try:
                _save_pending_wakes(data)
            except Exception:
                pass
    print(
        f"[scheduler/wake] 重启恢复 {restored} 个待触发唤醒（{late} 个已过期，5s 后补跑；丢弃 {len(dropped)} 个无效记录）",
        flush=True,
    )
    return (restored, late)


# ── 重启后自动续跑（resume_store 的兑现端）──────────────────
# 磁盘上残留的 resume 记录 == 上个进程没跑完就没了（/restart、崩溃、机器重启）。
# 启动时按记录把任务投回原话题续跑：投递走 ThreadDelivery.resume_run_internal（进程内
# 直投，不依赖 WS 已连、resume 原 session 保上下文），失败才回退 handle_spawn。


def restore_pending_resumes() -> tuple[int, int]:
    """启动时重投上个进程没跑完的 run。返回 (已排续跑数, 跳过数)。"""
    import resume_store

    if not resume_store.enabled():
        print("[scheduler/resume] 自动续跑已关（CC_LARK_RESUME_AFTER_RESTART=0）", flush=True)
        return (0, 0)

    sched = _STATE["scheduler"]
    bots = _STATE["bots"] or {}
    bot_loop = _STATE["bot_loop"]
    if sched is None or bot_loop is None:
        return (0, 0)

    try:
        recs = resume_store.load_all()
    except Exception as e:
        print(f"[scheduler/resume] ⚠️ 读取续跑记录失败: {type(e).__name__}: {e}", flush=True)
        return (0, 0)
    if not recs:
        return (0, 0)

    tz = ZoneInfo("Asia/Shanghai")
    now = datetime.now(tz)
    delay = resume_store.delay_seconds()
    stagger = resume_store.stagger_seconds()
    max_attempts = resume_store.max_attempts()
    max_age = resume_store.max_age_minutes()

    armed = skipped = 0
    for rec in recs:
        bot = bots.get(rec.get("profile") or "")
        key = rec.get("key") or ""
        if resume_store.is_adopted(key):
            # 热重启接管回来、正在接着跑的任务：记录留着，不重投
            continue
        if bot is None or not key:
            resume_store.drop(key)
            skipped += 1
            continue
        age = resume_store.age_minutes(rec)
        attempt = int(rec.get("attempt") or 0)
        why = ""
        if attempt >= max_attempts:
            why = f"这条任务已经连续被中断 {attempt} 次（上限 {max_attempts}），不再自动重投"
        elif age > max_age:
            why = f"距离中断已经过去 {age / 60:.1f} 小时（上限 {max_age / 60:.1f} 小时），重投可能已经没意义"
        if not rec.get("reason"):
            # 没被 /restart 打过标 = 硬死，那张卡没人收过尾
            _submit_close_card(bot, bot_loop, rec, resuming=not why)
        if why:
            print(f"[scheduler/resume] ⏭ 跳过 {key[:40]}：{why}", flush=True)
            resume_store.drop(key)
            skipped += 1
            _submit_resume_notice(bot, bot_loop, rec, why)
            continue

        # 一行都没跑过的（刚收到就赶上重启）不用等环境稳定，也没有断点要核实，尽快接上
        pending = rec.get("reason") == "pending"
        run_date = now + timedelta(seconds=(min(delay, 3) if pending else delay) + armed * stagger)
        if pending and (rec.get("raw") or {}).get("message_id"):
            # Lark 断线重连可能把同一条消息再推一次：先占上去重表，别跑两遍
            _thread_delivery().is_duplicate_event(rec["raw"]["message_id"], rec.get("profile") or "")
        job_id = f"resume-{uuid.uuid4().hex[:8]}"
        _JOB_CHAT_SCOPE[job_id] = rec.get("chat_id", "").partition(":")[0]
        try:
            sched.add_job(
                _make_resume_fire(bot, bot_loop, rec, job_id),
                trigger=DateTrigger(run_date=run_date),
                id=job_id,
                name=job_id,
                misfire_grace_time=None,
                coalesce=True,
                max_instances=1,
            )
        except Exception as e:
            print(f"[scheduler/resume] ⚠️ 排 {key[:40]} 失败: {type(e).__name__}: {e}", flush=True)
            skipped += 1
            continue
        armed += 1
        print(
            f"[scheduler/resume] ♻️ {run_date.strftime('%H:%M:%S')} 自动续跑 "
            f"profile={rec.get('profile')} chat={(rec.get('chat_id') or '')[:24]} "
            f"reason={rec.get('reason') or '-'} attempt={attempt}",
            flush=True,
        )

    print(f"[scheduler/resume] 重启续跑：{armed} 条已排，{skipped} 条跳过", flush=True)
    return (armed, skipped)


def _submit_close_card(bot, bot_loop, rec: dict, *, resuming: bool) -> None:
    """把「给旧卡片收尾」投到 bot_loop（best-effort，不耽误续跑）。"""
    try:
        asyncio.run_coroutine_threadsafe(_thread_delivery().close_orphaned_card(bot, rec, resuming=resuming), bot_loop)
    except Exception as e:
        print(f"[scheduler/resume] ⚠️ 旧卡片收尾没投出去: {type(e).__name__}: {e}", flush=True)


def _submit_resume_notice(bot, bot_loop, rec: dict, why: str) -> None:
    """把"这条没自动续跑"的提示投到 bot_loop 发出去（best-effort）。"""
    try:
        asyncio.run_coroutine_threadsafe(_thread_delivery().notify_resume_skipped(bot, rec, why), bot_loop)
    except Exception as e:
        print(f"[scheduler/resume] ⚠️ 跳过提示发送失败: {type(e).__name__}: {e}", flush=True)


def _make_resume_fire(bot, bot_loop, rec: dict, job_id: str):
    """构造一次性续跑 job 的同步 wrapper（scheduler 线程 → bot_loop）。"""
    import resume_store

    prompt = resume_store.build_resume_prompt(rec)
    spawn_fn = _STATE["spawn_fn"]
    chat_id = rec.get("chat_id") or ""
    raw_chat_id = chat_id.partition(":")[0]
    thread_id = rec.get("thread_id") or ""
    anchor = rec.get("anchor") or ""
    user_id = rec.get("user_id") or ""
    is_group = bool(rec.get("is_group"))

    def _fire():
        async def _do():
            if rec.get("reason") == "pending":
                await _thread_delivery().replay_pending_start(bot, rec)
                return
            # attempt 先加：续跑过程中再被打断时，新 run 落盘的记录会带上累加后的
            # 次数，达到上限就不再自动重投（防"续跑→崩→续跑"死循环）。
            # 同时登记**原始指令**，让下一次续跑还是包它，而不是包这一版续跑指令。
            resume_store.bump_attempt(rec.get("key") or "", rec.get("prompt") or "")
            try:
                ok = await _thread_delivery().resume_run_internal(
                    bot,
                    user_id=user_id,
                    chat_id=chat_id,
                    is_group=is_group,
                    thread_id=thread_id,
                    anchor_msg_id=anchor,
                    prompt=prompt,
                )
                if ok:
                    return
            except Exception as e:
                print(f"[scheduler/resume] ⚠️ {job_id} 直投异常 {type(e).__name__}: {e}", flush=True)
            if not (is_group and spawn_fn):
                print(f"[scheduler/resume] ❌ {job_id} 续跑未成功且无法回退 spawn", flush=True)
                return
            print(f"[scheduler/resume] ⚠️ {job_id} 直投未成功，回退 handle_spawn", flush=True)
            try:
                await spawn_fn(
                    bot,
                    user_id=user_id,
                    chat_id_raw=raw_chat_id,
                    thread_id=thread_id,
                    anchor_message_id=anchor,
                    prompt=prompt,
                )
            except Exception as e:
                print(f"[scheduler/resume] ❌ {job_id} 回退 spawn 也失败: {type(e).__name__}: {e}", flush=True)

        try:
            asyncio.run_coroutine_threadsafe(_do(), bot_loop)
            print(f"[scheduler/resume] 🔔 fire {job_id} → chat={chat_id[:24]}", flush=True)
        except Exception as e:
            print(f"[scheduler/resume] ❌ {job_id} submit 失败: {type(e).__name__}: {e}", flush=True)
        finally:
            _JOB_CHAT_SCOPE.pop(job_id, None)

    return _fire


def schedule_wake(
    *,
    profile: str,
    chat_id: str,
    thread_id: str,
    anchor_message_id: str,
    user_id: str,
    minutes: int,
    note: str,
    retry_n: int = 0,
    retry_why: str = "",
) -> dict:
    """安排 N 分钟后在 (chat_id:thread_id) 这条话题里自动开一个新 turn 续上 note。

    这是 cc_mcp_server 的 wake_me_in 工具的持久兑现端：MCP 那层只是把请求 POST
    到 bot 的 /wake，真正"过 N 分钟再唤醒"由这里挂到常驻 BackgroundScheduler 上
    （一次性 DateTrigger）。fire 时复用 spawn_fn(=handle_spawn) 在该话题强开新 session。

    依赖 start_scheduler 已经把 scheduler/bots/bot_loop/spawn_fn 放进 _STATE。
    返回 {"ok": True, "fire_at_local": "...", "job_id": "..."} 或 {"ok": False, "error": ...}。
    """
    sched = _STATE["scheduler"]
    bots = _STATE["bots"]
    bot_loop = _STATE["bot_loop"]
    spawn_fn = _STATE["spawn_fn"]
    if sched is None or bots is None or bot_loop is None or spawn_fn is None:
        return {"ok": False, "error": "scheduler 未启动"}

    try:
        minutes = int(minutes)
    except (TypeError, ValueError):
        return {"ok": False, "error": "minutes 必须是整数"}
    if not (1 <= minutes <= 1440):
        return {"ok": False, "error": "minutes 必须在 1..1440 之间"}
    if not (chat_id and thread_id):
        return {"ok": False, "error": "缺少 chat_id / thread_id"}
    if not (note and note.strip()):
        return {"ok": False, "error": "note 不能为空"}

    # profile → bot：显式优先；单 bot 时可省略。
    bot = bots.get(profile) if profile else None
    if bot is None:
        if len(bots) == 1:
            bot = next(iter(bots.values()))
        else:
            return {"ok": False, "error": f"profile {profile!r} 未加载（多 bot 必须指定）"}

    user = user_id or bot.store.find_primary_user() or ""
    if not user:
        return {"ok": False, "error": "无法确定归属人 user_id"}
    # 回复锚点缺失时退回 thread_id 本身（handle_spawn 能把 om_ 自动转 omt_）。
    anchor = anchor_message_id or thread_id

    tz = ZoneInfo("Asia/Shanghai")
    run_date = datetime.now(tz) + timedelta(minutes=minutes)
    job_id = f"wake-{thread_id[-8:]}-{uuid.uuid4().hex[:6]}"
    rec = {
        "job_id": job_id,
        "profile": bot.profile.name,
        "chat_id": chat_id,
        "thread_id": thread_id,
        "anchor": anchor,
        "user_id": user,
        "minutes": minutes,
        "note": note.strip(),
        "fire_at": run_date.isoformat(),
        "created_at": datetime.now(tz).isoformat(),
    }
    if retry_n:
        # 上一次唤醒那一轮没跑成的补跑（schedule_wake_retry），prompt 和公告里会注明
        rec["retry_n"] = int(retry_n)
        rec["retry_why"] = " ".join((retry_why or "").split())[:200]
    try:
        _arm_wake(bot, rec, run_date, persist=True)
    except Exception as e:
        return {"ok": False, "error": f"add_job 失败: {type(e).__name__}: {e}"}

    fire_local = run_date.strftime("%m/%d %H:%M")
    print(
        f"[scheduler/wake] ✅ 已排 {job_id} → {fire_local} (+{minutes}min) "
        f"profile={bot.profile.name} thread={thread_id[:12]}...",
        flush=True,
    )

    # 往本话题贴一条可见公告，把"已排好自动唤醒 + 具体时间"告诉用户。否则调度只在
    # 后台发生、用户看不到，容易在等待期间以为没排、又手动唤醒一次，导致本话题被
    # 重复续跑（用户反馈的痛点）。best-effort：发失败只 log，绝不影响已排定的唤醒。
    # schedule_wake 跑在 HTTP handler 线程里，reply_text 是 async → 投回 bot_loop 执行。
    announce = (
        f"⏰ 已排定自动唤醒：约 {minutes} 分钟后（{fire_local}）我会自己醒来继续本话题，在那之前无需再手动唤醒我。"
    )
    if retry_n:
        announce = (
            f"⏰ 这次自动唤醒没跑成，已排定约 {minutes} 分钟后（{fire_local}）自动补跑"
            f"（第 {retry_n} 次，最多 {len(WAKE_RETRY_DELAYS_MIN)} 次），不用手动唤醒。"
        )

    async def _announce():
        try:
            await bot.feishu.reply_text(anchor, announce)
        except Exception as e:
            print(f"[scheduler/wake] ⚠️ {job_id} 唤醒公告发送失败: {type(e).__name__}: {e}", flush=True)

    try:
        asyncio.run_coroutine_threadsafe(_announce(), bot_loop)
    except Exception as e:
        print(f"[scheduler/wake] ⚠️ {job_id} 唤醒公告提交失败: {type(e).__name__}: {e}", flush=True)

    return {"ok": True, "fire_at_local": fire_local, "job_id": job_id}


def schedule_wake_retry(
    *, profile: str, chat_id: str, thread_id: str, anchor_message_id: str, user_id: str, prompt: str, why: str
) -> dict:
    """唤醒那一轮没跑成时，把同一条待办隔几分钟再排一次（最多 len(WAKE_RETRY_DELAYS_MIN) 次）。

    自己给自己接力的巡检靠每一轮末尾再排下一次唤醒，中间有一轮没跑成整条链就断了，而且
    没有人在看（2026-12-25 20:41：~/.claude.json 坏了 4 分钟，SGB 值班巡检从此停了两小时）。
    prompt 是没跑成那一轮收到的唤醒 prompt，待办和已补跑次数都从里面取，不依赖内存状态。

    返回 {"ok": True, "fire_at_local", "attempt", "minutes"}；不排时 {"ok": False, "error"}，
    其中补跑次数用完带 "gave_up": True。本话题已经有待触发的唤醒就不排（那一轮出错前
    可能已经自己排好了下一次，再排一条会变成两条链）。
    """
    parsed = parse_wake_prompt(prompt)
    if parsed is None or not parsed["note"]:
        return {"ok": False, "error": "不是唤醒 prompt"}
    attempt = parsed["retry_n"] + 1
    if attempt > len(WAKE_RETRY_DELAYS_MIN):
        return {"ok": False, "error": f"已自动补跑 {parsed['retry_n']} 次", "gave_up": True}
    if get_pending_wakes_for_thread(thread_id, chat_id):
        return {"ok": False, "error": "本话题已有待触发的唤醒"}
    minutes = WAKE_RETRY_DELAYS_MIN[attempt - 1]
    res = schedule_wake(
        profile=profile,
        chat_id=chat_id,
        thread_id=thread_id,
        anchor_message_id=anchor_message_id,
        user_id=user_id,
        minutes=minutes,
        note=parsed["note"],
        retry_n=attempt,
        retry_why=why,
    )
    if res.get("ok"):
        res.update(attempt=attempt, minutes=minutes)
    return res


def schedule_cron(
    *,
    profile: str,
    chat_id: str,
    user_id: str,
    cron: str,
    prompt: str,
    title: str = "",
    timezone: str = "Asia/Shanghai",
    model: str = "",
    effort: str = "",
    once: bool = False,
) -> dict:
    """新增一条定时任务（真·"每天几点干个啥"）—— cc_mcp_server 的 schedule_cron 后端。

    once=True：只在 cron 下一次匹配的时刻跑一次，话题开出来后条目自动删掉（见 _make_async_fire）。

    安全落盘：prompt 写进独立 data/agent_crons/<name>.md（避开多行 prompt 的 YAML 转义雷），
    再用 yaml.safe_dump 生成一条 entry **追加**到 scheduled_tasks.yaml（只 append、不 load+dump，
    保留既有注释和 ${VAR}），最后调 reload_tasks() 即时生效。重启后仍在（落了盘）。
    复用全套现成 cron 管线（quota 预检 / 建话题 / spawn / 睡眠安全调度）。

    返回 {"ok": True, "name", "cron", "next_run", "prompt_file"} 或 {"ok": False, "error"}。
    """
    sched = _STATE["scheduler"]
    bots = _STATE["bots"]
    config_path = _STATE["config_path"]
    if sched is None or bots is None or not config_path:
        return {"ok": False, "error": "scheduler 未启动（需要 scheduled_tasks.yaml 至少一条任务才会起）"}

    cron = (cron or "").strip()
    if not cron:
        return {"ok": False, "error": "cron 不能为空（五段：分 时 日 月 周）"}
    if not (prompt and prompt.strip()):
        return {"ok": False, "error": "prompt 不能为空"}
    if not chat_id:
        return {"ok": False, "error": "缺少 chat_id"}

    bot = bots.get(profile) if profile else None
    if bot is None and len(bots) == 1:
        bot = next(iter(bots.values()))
    if bot is None:
        return {"ok": False, "error": f"profile {profile!r} 未加载（多 bot 必须指定）"}
    prof = bot.profile.name
    user = user_id or bot.store.find_primary_user() or ""
    if not user:
        return {"ok": False, "error": "无法确定归属人 user_id"}

    # 先校验 cron 合法（非法就别落盘）
    try:
        trig = CronTrigger.from_crontab(cron, timezone=timezone)
    except Exception as e:
        return {"ok": False, "error": f"cron 非法: {e}"}
    if once and trig.get_next_fire_time(None, datetime.now(ZoneInfo(timezone))) is None:
        return {"ok": False, "error": f"cron {cron!r} 之后不会再有匹配的时刻，排不了一次性任务"}

    # model / effort 同样先校验再落盘，否则一条写坏的 entry 会让整个 yaml 加载不了
    try:
        model = _normalize_model(model)
        effort = _normalize_effort(effort, "schedule_cron")
    except ValueError as e:
        return {"ok": False, "error": str(e)}

    # uuid 后缀：同一秒批量创建两条也不会撞 job id
    name = f"agent_cron_{int(time.time())}_{uuid.uuid4().hex[:4]}"
    base_dir = os.path.dirname(os.path.abspath(config_path))
    rel_prompt = os.path.join("data", "agent_crons", f"{name}.md")
    abs_prompt = os.path.join(base_dir, rel_prompt)
    try:
        os.makedirs(os.path.dirname(abs_prompt), exist_ok=True)
        with open(abs_prompt, "w", encoding="utf-8") as f:
            f.write(prompt.strip() + "\n")
    except OSError as e:
        return {"ok": False, "error": f"写 prompt 文件失败: {type(e).__name__}: {e}"}

    entry = {
        "name": name,
        "profile": prof,
        "cron": cron,
        "timezone": timezone,
        "chat_id": chat_id,
        "user_id": user,
        "topic_title": (title.strip() or "⏰ 定时任务")[:60],
        "topic_body": ("🧵 一次性定时任务（agent 创建，跑完自动删除）" if once else "🧵 定时任务（agent 创建）"),
        "prompt_file": rel_prompt,
    }
    if once:
        entry["once"] = True
    # 只在显式指定时落字段，保持 yaml 干净（缺省 = 跟随 profile / CLI 默认）
    if model:
        entry["model"] = model
    if effort:
        entry["effort"] = effort
    # yaml.safe_dump 负责所有转义/引号；append-only 保留既有内容与注释。
    chunk = yaml.safe_dump([entry], allow_unicode=True, sort_keys=False, default_flow_style=False)
    try:
        with _YAML_LOCK:
            existing = ""
            if os.path.exists(config_path):
                with open(config_path, encoding="utf-8") as f:
                    existing = f.read()
            sep = "" if (not existing or existing.endswith("\n")) else "\n"
            with open(config_path, "w", encoding="utf-8") as f:
                f.write(existing + sep + chunk)
    except OSError as e:
        # 落盘失败：清理已写的 prompt 文件，避免留垃圾
        try:
            os.remove(abs_prompt)
        except OSError:
            pass
        return {"ok": False, "error": f"写 scheduled_tasks.yaml 失败: {type(e).__name__}: {e}"}

    res = reload_tasks()
    if not res.get("ok"):
        return {"ok": False, "error": f"reload 失败: {res.get('error')}"}

    job = sched.get_job(name)
    nxt = str(job.next_run_time) if (job and job.next_run_time) else "?"
    over = "".join(f" {k}={v}" for k, v in (("model", model), ("effort", effort)) if v)
    kind = "（只跑一次）" if once else ""
    print(f"[scheduler/cron] ✅ 新增 {name}{kind} profile={prof} cron='{cron}'{over} → next {nxt}", flush=True)
    return {
        "ok": True,
        "name": name,
        "cron": cron,
        "next_run": nxt,
        "prompt_file": rel_prompt,
        "model": model,
        "effort": effort,
        "once": bool(once),
    }


def list_crons(chat_id: str = "") -> dict:
    """列出 scheduler 里的 job（含 agent 创建的重复 cron + 一次性 wake）。

    chat_id 非空时只返回该 chat 作用域内的 job（多群共用 bot 时不把 A 群排的
    任务名泄露给 B 群的 agent）；归属未知的 job 一并隐藏。chat_id 为空 = 全量
    （本机运维路径，如 http /list_crons 不带参）。"""
    sched = _STATE["scheduler"]
    if sched is None:
        return {"ok": False, "error": "scheduler 未启动"}
    jobs = []
    for j in sched.get_jobs():
        if chat_id and _JOB_CHAT_SCOPE.get(str(j.id)) != chat_id:
            continue
        jobs.append(
            {
                "name": j.id,
                "next_run": str(j.next_run_time) if j.next_run_time else None,
                "agent_created": str(j.id).startswith("agent_cron_"),
                "once": str(j.id) in _ONCE_NAMES,
            }
        )
    return {"ok": True, "jobs": jobs}


def reload_tasks() -> dict:
    """重新读 yaml + prompt_file，原地刷新已注册的任务。
    返回 {"removed": [...], "added": [...], "errors": [...]}。
    保留 scheduler 实例，只 remove + add_job，不打断正在跑的任务。
    """
    sched = _STATE["scheduler"]
    if sched is None:
        raise RuntimeError("scheduler 未启动，不能 reload")

    config_path = _STATE["config_path"]
    bots = _STATE["bots"]
    bot_loop = _STATE["bot_loop"]
    spawn_fn = _STATE["spawn_fn"]

    with _RELOAD_LOCK:
        return _reload_tasks_locked(sched, config_path, bots, bot_loop, spawn_fn)


def _reload_tasks_locked(sched, config_path, bots, bot_loop, spawn_fn) -> dict:
    try:
        new_tasks = _load_tasks(config_path)
    except Exception as e:
        return {"ok": False, "error": f"加载 yaml 失败: {type(e).__name__}: {e}"}

    old_names = set(_TASK_REGISTRY.keys())
    removed, added, errors = [], [], []
    missed, spent = _once_plan(new_tasks)
    due_missed = _due_plan(new_tasks)

    # 清空旧 jobs
    for name in list(old_names):
        try:
            sched.remove_job(name)
        except Exception:
            pass
        _JOB_CHAT_SCOPE.pop(name, None)
        removed.append(name)
    _TASK_REGISTRY.clear()
    _ONCE_NAMES.clear()

    # 重新注册
    for task in new_tasks:
        bot = bots.get(task.profile)
        if bot is None:
            errors.append(f"{task.name}: profile {task.profile!r} 未加载")
            continue
        try:
            trigger = CronTrigger.from_crontab(task.cron, timezone=task.timezone)
        except Exception as e:
            errors.append(f"{task.name}: cron 非法 {e}")
            continue
        if task.name in spent:
            continue  # 跑过了只是条目没删掉：不再注册，_once_after_load 会把它收掉
        async_fire = _make_async_fire(task, bot, spawn_fn)
        _TASK_REGISTRY[task.name] = async_fire
        _JOB_CHAT_SCOPE[task.name] = task.chat_id
        if task.once:
            _ONCE_NAMES.add(task.name)
        sched.add_job(
            _make_sync_fire(task.name, async_fire, bot_loop),
            trigger=trigger,
            id=task.name,
            name=task.name,
            misfire_grace_time=None,
            coalesce=True,
            max_instances=1,
        )
        added.append(task.name)
        print(
            f"[scheduler/reload] ✅ {task.name} → cron='{task.cron}' tz={task.timezone}"
            + ("（只跑一次）" if task.once else ""),
            flush=True,
        )

    try:
        _once_after_load(new_tasks, bots, missed, spent)
        _due_after_load(new_tasks, bots, due_missed)
    except Exception as e:
        print(f"[scheduler/once] ⚠️ 重载后处理失败: {type(e).__name__}: {e}", flush=True)
    return {"ok": True, "removed": removed, "added": added, "errors": errors}


def start_scheduler(
    config_path: str,
    bots: dict,  # profile_name -> BotInstance
    bot_loop: asyncio.AbstractEventLoop,
    spawn_fn: SpawnFn,
) -> BackgroundScheduler | None:
    """加载 YAML 并启动 BackgroundScheduler（独立线程跑）。

    job 触发时同步 wrapper 用 run_coroutine_threadsafe 把 async _fire 投到 bot_loop —
    避免 scheduler 线程阻塞，同时让业务逻辑跑在已经持有 bot 状态的那个 loop 上。

    若 yaml 不存在或为空，返回 None。
    """
    # yaml 为空/不存在也照常启动：scheduler 还是 wake_me_in / schedule_cron 的
    # 持久兑现层，没配 cron 任务不等于不需要它（此前空配置直接 return None，
    # 导致新部署里 runtime MCP 的 wake/cron 能力整体不可用）。
    tasks = _load_tasks(config_path)
    if not tasks:
        print(f"[scheduler] 未配置定时任务（{config_path}），空载启动（wake/cron 仍可用）", flush=True)

    scheduler = BackgroundScheduler(timezone="Asia/Shanghai")
    _TASK_REGISTRY.clear()
    _ONCE_NAMES.clear()
    missed, spent = _once_plan(tasks)
    due_missed = _due_plan(tasks)

    for task in tasks:
        bot = bots.get(task.profile)
        if bot is None:
            print(f"[scheduler] ⚠️ 任务 {task.name!r} profile={task.profile!r} 未加载，跳过", flush=True)
            continue

        try:
            trigger = CronTrigger.from_crontab(task.cron, timezone=task.timezone)
        except Exception as e:
            print(f"[scheduler] ⚠️ 任务 {task.name!r} cron={task.cron!r} 非法: {e}", flush=True)
            continue
        if task.name in spent:
            continue  # 跑过了只是条目没删掉：不再注册，下面 _once_after_load 会把它收掉

        async_fire = _make_async_fire(task, bot, spawn_fn)
        _TASK_REGISTRY[task.name] = async_fire
        _JOB_CHAT_SCOPE[task.name] = task.chat_id
        if task.once:
            _ONCE_NAMES.add(task.name)

        scheduler.add_job(
            _make_sync_fire(task.name, async_fire, bot_loop),
            trigger=trigger,
            id=task.name,
            name=task.name,
            # None = 永远补跑迟到的任务。
            # 进程长跑 + 系统睡眠后唤醒，wall clock 可能已跨过多个 cron 时间点；
            # coalesce=True 会把多次合并为 1 次，所以即便睡了 3 天醒来也只补 1 次。
            misfire_grace_time=None,
            coalesce=True,
            max_instances=1,  # 同任务并发只能 1 个
        )
        print(
            f"[scheduler] ✅ {task.name} → profile={task.profile} chat={task.chat_id[:12]}... "
            f"cron='{task.cron}' tz={task.timezone}" + ("（只跑一次）" if task.once else ""),
            flush=True,
        )

    scheduler.start()
    _STATE["scheduler"] = scheduler
    _STATE["config_path"] = config_path
    _STATE["bots"] = bots
    _STATE["bot_loop"] = bot_loop
    _STATE["spawn_fn"] = spawn_fn

    # 一次性任务：重启期间错过的补跑，上个进程认领了却没收尾的把条目收掉
    try:
        _once_after_load(tasks, bots, missed, spent)
        _due_after_load(tasks, bots, due_missed)
    except Exception as e:
        print(f"[scheduler/once] ⚠️ 启动后处理失败: {type(e).__name__}: {e}", flush=True)

    # 60s 一次的 wake-nudger：强制 scheduler 重算 next_run_time。
    # 哪怕 monotonic clock 因系统睡眠而 drift，wakeup() 会让 scheduler 立刻按
    # wall clock 重新检查所有 jobs，misfire_grace_time=None 的会被补跑。
    threading.Thread(target=_wake_nudge_loop, args=(scheduler,), daemon=True, name="sched-nudger").start()

    # 5min 一次的 stale-lock reaper：清掉 mtime > 60min 的 stale lock dir，让链自愈。
    threading.Thread(target=_reap_loop, daemon=True, name="sched-lock-reaper").start()

    # 启动时立即跑一次 reaper —— 让重启 cc-lark 时能立即清掉积压的 stale lock
    initial_cleaned = _reap_stale_locks()
    if initial_cleaned:
        print(f"[reaper] startup pass cleaned {initial_cleaned} stale lock(s)", flush=True)

    # 重装上次进程留下的 pending wake（/restart 不再吞掉排队中的 wake_me_in）
    try:
        restore_pending_wakes()
    except Exception as e:
        print(f"[scheduler/wake] ⚠️ 恢复落盘唤醒失败: {type(e).__name__}: {e}", flush=True)

    # 重投上个进程没跑完的 run（/restart / 崩溃 / 机器重启后自动接着跑，不用人再发一遍）
    try:
        restore_pending_resumes()
    except Exception as e:
        print(f"[scheduler/resume] ⚠️ 恢复续跑失败: {type(e).__name__}: {e}", flush=True)

    print(
        f"[scheduler] 已启动（BackgroundScheduler），加载 {len(scheduler.get_jobs())} 个定时任务，lock-reaper 已起",
        flush=True,
    )
    return scheduler


def _wake_nudge_loop(scheduler: BackgroundScheduler) -> None:
    """每 60s 调一次 scheduler.wakeup() 强制重算 next_run_time。

    APScheduler 内部用 threading.Event.wait(timeout) 等下次 fire，timeout 走的也是
    CLOCK_MONOTONIC，macOS 睡眠期间不推进——长 wait 会被冻结，醒来后还得继续等。
    这个 nudger 用短 sleep 把 scheduler 拉醒，让它按 wall clock 重新调度。
    """
    while True:
        time.sleep(60)
        try:
            scheduler.wakeup()
        except Exception:
            pass


def _make_async_fire(task: ScheduledTask, bot, spawn_fn: SpawnFn, *, late_from: str = "", late_due: str = ""):
    """生成 async coroutine。fire_task_now 直接 await，sync wrapper 投到 bot_loop。

    late_from：补跑时的原定时刻（"12/27 10:00"），会写进 prompt 开头。
    late_due：重复任务补跑的是哪一轮（状态里记的那个时刻），那一轮已经跑过就不补。
    """

    async def _fire(manual: bool = False):
        tag = f"[scheduler/{task.name}]"
        once = task.once and not manual
        if once and not _once_claim(task.name):
            print(f"{tag} 一次性任务已经跑过或正在跑，这次跳过", flush=True)
            return
        if not task.once and not manual and not _due_claim(task, late_due):
            print(f"{tag} 原定 {late_from} 的那一轮已经跑过，不补", flush=True)
            return
        anchor_msg_id = ""
        err = ""
        try:
            # 不做用量预检：yixin 2026-11-23 要求去掉刹车线，额度剩多少都照派。
            # 真撞上限由 runner 自己的 rate_limit / 撞墙自动切号兜底。
            print(f"{tag} fire → 在 chat={task.chat_id[:12]}... 发顶楼", flush=True)
            with pending_start.busy():  # 重启等话题建完再走；后面的由 handle_spawn 登记
                anchor_msg_id = await bot.feishu.send_post_to_chat(
                    chat_id=task.chat_id,
                    title=task.topic_title,
                    body_text=task.topic_body,
                    mention_open_id=(task.user_id if task.mention else ""),
                )
            over = "".join(f" {k}={v}" for k, v in (("model", task.model), ("effort", task.effort)) if v)
            print(f"{tag} anchor={anchor_msg_id[:14]}... → /spawn{over}", flush=True)
            if once:
                # 话题开出来 = 这一次算数了，现在就删条目，不等整轮跑完：spawn_fn 要等会话
                # 结束才返回（长任务一小时以上），中途热重启的话这个协程就没了。
                try:
                    await asyncio.to_thread(_once_remove, task, "已触发")
                except Exception as e:
                    print(f"{tag} ⚠️ 一次性任务删条目异常: {type(e).__name__}: {e}", flush=True)

            prompt = task.prompt
            if late_from:
                what = "这条一次性定时任务" if task.once else "这一轮定时任务"
                prompt = (
                    f"（补跑说明：{what}原定 {late_from} 触发，当时没能跑"
                    "（bot 正在重启或不在线），现在补跑。和时间有关的判断请按现在的实际时间来。）\n\n" + prompt
                )
            # /spawn 服务端会把 om_xxx 自动转成 omt_xxx
            result = await spawn_fn(
                bot,
                user_id=task.user_id,
                chat_id_raw=task.chat_id,
                thread_id=anchor_msg_id,
                anchor_message_id=anchor_msg_id,
                prompt=prompt,
                model=task.model,
                effort=task.effort,
                cron=task.name,  # 进 runs.jsonl，按任务算成本用
            )
            err = _spawn_never_started(result)
            print(f"{tag} ❌ 没跑起来: {err}" if err else f"{tag} done", flush=True)
        except Exception as e:
            err = f"{type(e).__name__}: {e}"[:200]
            print(f"{tag} ❌ 异常: {type(e).__name__}: {e}", flush=True)
            traceback.print_exc()
        if once and err:
            try:
                await _once_failed(task, bot, anchor=anchor_msg_id, err=err)
            except Exception as e:
                print(f"{tag} ⚠️ 一次性任务收尾异常: {type(e).__name__}: {e}", flush=True)

    return _fire


def _make_sync_fire(name: str, async_fire: Callable[[], Awaitable[None]], bot_loop: asyncio.AbstractEventLoop):
    """BackgroundScheduler 调的同步 job —— 把 async 业务投回 bot_loop，不阻塞 scheduler 线程。"""

    def _sync_fire():
        try:
            asyncio.run_coroutine_threadsafe(async_fire(), bot_loop)
        except Exception as e:
            print(f"[scheduler/{name}] ❌ submit 失败: {type(e).__name__}: {e}", flush=True)

    return _sync_fire
