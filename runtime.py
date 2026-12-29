"""后台基础设施：事件循环、看门狗、WS 启动、摘要后台、定时任务。

不含业务逻辑。所有需要"业务回调"的地方（如 WS 收到消息后调谁、scheduler 派单调谁）
都通过 `configure(...)` 注入，避免循环 import + 让 runtime 可以单独测试。
"""

from __future__ import annotations

import asyncio
import re
import sys
import threading
import time
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import lark_oapi as lark
import lark_oapi.ws.client as _lark_ws_mod

from attachment_store import sweep_dirs
from bot_instance import BotInstance
from log_util import log
from scheduler import start_scheduler
from session_store import _write_custom_title, generate_summary

# ── lark_oapi 的模块级 loop 替换为 per-thread 代理 ────────────
#
# lark_oapi.ws.client 有一个模块级全局 `loop`，所有 ws.Client 实例共用它，
# 原生不支持「同进程跑多个 bot」。把它替换成代理对象，按调用线程的默认事件
# 循环动态分发——每个 WS 线程先 set_event_loop(new_loop) 拿到自己的事件循环，
# 然后 lark_oapi 内部所有 `loop.*` 调用都会落到正确的那个 loop。


class _PerThreadLoopProxy:
    def __getattr__(self, attr):
        return getattr(asyncio.get_event_loop(), attr)


def install_loop_proxy() -> None:
    """**必须在创建任何 ws.Client 之前调用。**"""
    _lark_ws_mod.loop = _PerThreadLoopProxy()


# ── 长连接取地址的请求加超时 ─────────────────────────────────
#
# 每次（重）连都要先 POST 一次拿 wss 地址。SDK 用同步的 requests 发、不带超时（1.10.0 还是这样），
# 这个域名的 TLS 握手晚高峰卡住过：真撞上的话这个 bot 的重连就停在这一步，一直收不到消息，
# 也没有任何日志。超时后 SDK 按「连不上」处理，自己接着重试。

_WS_ENDPOINT_TIMEOUT = (10, 20)  # 建连（含 TLS 握手）、等响应


class _RequestsWithTimeout:
    """顶替 lark_oapi.ws.client 里的 `requests`：没写超时的 post 补上一个，其余照旧。"""

    def __init__(self, real):
        self._real = real

    def post(self, *args, **kwargs):
        kwargs.setdefault("timeout", _WS_ENDPOINT_TIMEOUT)
        return self._real.post(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._real, name)


def install_ws_timeout() -> None:
    """幂等。和 install_loop_proxy 一样要在建 ws.Client 之前调。"""
    if not isinstance(_lark_ws_mod.requests, _RequestsWithTimeout):
        _lark_ws_mod.requests = _RequestsWithTimeout(_lark_ws_mod.requests)


# ── 配置注入 ──────────────────────────────────────────────────


@dataclass
class RuntimeBindings:
    """业务回调集合。configure() 注入。"""

    # WS 收到消息时调，签名 (bot, event) -> Awaitable[None]
    on_lark_message: Callable[..., Awaitable[None]]
    # 用户点了卡片按钮（SDK 长连接路径）时调
    on_card_action: Callable
    # /spawn 派单 handler（给 scheduler 用）
    spawn_fn: Callable[..., Awaitable[None]]
    # 用户撤回了一条消息（im.message.recalled_v1），签名 (bot, event) -> Awaitable[None]
    on_lark_recall: Callable[..., Awaitable[None]] | None = None
    # Telegram 的长轮询（telegram_gateway.start_polling）；没有 Telegram profile 可以不给
    start_telegram_polling: Callable | None = None


_bindings: RuntimeBindings | None = None
_bots: dict[str, BotInstance] = {}
_bot_loop: asyncio.AbstractEventLoop | None = None


def configure(*, bot_loop: asyncio.AbstractEventLoop, bots: dict[str, BotInstance], bindings: RuntimeBindings) -> None:
    global _bot_loop, _bots, _bindings
    _bot_loop = bot_loop
    _bots = bots
    _bindings = bindings


# ── bot 事件循环（跨 profile 共享） ───────────────────────────


def create_bot_loop() -> asyncio.AbstractEventLoop:
    """创建并启动 bot_loop（一个独立的 asyncio loop 跑在后台线程）。"""
    loop = asyncio.new_event_loop()

    def _run():
        asyncio.set_event_loop(loop)
        loop.run_forever()

    threading.Thread(target=_run, daemon=True, name="bot-loop").start()
    # Lark 请求在这个循环上复用连接（别的循环、测试里的循环不复用）
    import lark_keepalive

    lark_keepalive.bind(loop)
    return loop


# ── 活跃时间戳（供调用方追踪 WS 是否还在收事件） ──────────

last_event_ts = time.time()

# 按 profile 的最近活跃时间戳。全局 last_event_ts 会被「任意一个 bot 收到事件」
# 刷新，所以无法判断「某一条 WS 单独死了」——曾经 hermes 的 WS 静默挂掉，但
# 其它 profile 照常收事件把全局时间戳喂饱，于是没有任何监控发现 hermes 变哑。
# 这里按 profile 名分开记，供 WS 看门狗 / 状态查询用。
_profile_last_event: dict[str, float] = {}
_profile_last_event_lock = threading.Lock()


def touch_event() -> None:
    """每收到一次 Lark event 调一次，刷新最近活跃时间。"""
    global last_event_ts
    last_event_ts = time.time()


def _touch_profile_event(name: str) -> None:
    """刷新某个 profile 的最近活跃时间（每收到一次该 bot 的事件调一次）。"""
    with _profile_last_event_lock:
        _profile_last_event[name] = time.time()


def profile_idle_seconds() -> dict[str, float]:
    """返回每个 profile 距上次收到事件的秒数（用于状态查询 / 调试）。"""
    now = time.time()
    with _profile_last_event_lock:
        return {name: now - ts for name, ts in _profile_last_event.items()}


# ── 后台定时摘要生成 ────────────────────────────────────────

# 会话 jsonl 已被 Claude CLI 按 cleanupPeriodDays 清掉的，永远生成不了摘要。
# 用这个占位摘要把它们标记掉，避免每 10 分钟对同一批死条目空转（线上曾积压 1883 个、
# 7 天 0 成功——循环永远只取前 5 个，而这 5 个的文件早不存在了）。
SUMMARY_MISSING_MARK = "（会话文件已被 CLI 清理，无法生成摘要）"
_SUMMARY_API_BATCH = 20  # 每个 profile 每轮最多真调 API 生成几条（haiku 很便宜；积压时 10 分钟消化 20 条）
_SUMMARY_MISSING_BATCH = 300  # 每个 profile 每轮最多标记几条“文件已不存在”
_SUMMARY_INTERVAL_SEC = 600
_summary_last_pending: dict[str, int] = {}
_summary_token_warned_at = 0.0


def _summary_pass(
    bots: dict, *, api_batch: int = _SUMMARY_API_BATCH, missing_batch: int = _SUMMARY_MISSING_BATCH, sleep_fn=time.sleep
) -> dict[str, dict]:
    """跑一遍所有 profile 的摘要补齐。返回 {profile: {"api": n, "missing": m, "pending": k}}。

    与老实现的区别：① 文件不存在的会话直接标记 SUMMARY_MISSING_MARK 跳过；
    ② 不再永远取前 5 个，而是顺着积压往后找可处理的；③ token 拿不到时本轮不空撞 API。
    """
    global _summary_token_warned_at
    from session_store import _find_session_file, _get_api_token

    stats: dict[str, dict] = {}
    for bot in bots.values():
        try:
            unsummarized = bot.store.get_all_unsummarized()
        except Exception as e:
            log(bot.profile.name, "summary", "warn", f"扫描未摘要会话失败: {e}")
            continue
        if not unsummarized:
            _summary_last_pending.pop(bot.profile.name, None)
            continue
        pending = len(unsummarized)
        if _summary_last_pending.get(bot.profile.name) != pending:
            log(bot.profile.name, "summary", "info", f"发现 {pending} 个未摘要会话")
            _summary_last_pending[bot.profile.name] = pending

        token = _get_api_token()
        if not token and time.time() - _summary_token_warned_at > 3600:
            _summary_token_warned_at = time.time()
            log(
                bot.profile.name,
                "summary",
                "warn",
                "拿不到 Claude API token（credentials 文件过期且 keychain 读不到），本轮只标记已清理的会话",
            )

        api_done = missing_done = 0
        changed = False
        seen: set[str] = set()
        for user_id, sid in unsummarized:
            if sid in seen:
                continue
            seen.add(sid)
            if api_done >= api_batch and missing_done >= missing_batch:
                break
            summaries = bot.store._data.setdefault(user_id, {}).setdefault("summaries", {})
            if summaries.get(sid):
                continue
            fpath = _find_session_file(sid)
            if not fpath:
                if missing_done < missing_batch:
                    summaries[sid] = SUMMARY_MISSING_MARK
                    missing_done += 1
                    changed = True
                continue
            if api_done >= api_batch or not token:
                continue
            api_done += 1
            try:
                summary = generate_summary(sid, token)
            except Exception as e:
                log(bot.profile.name, "summary", "warn", f"#{sid[:8]} 失败: {e}")
                summary = ""
            if summary:
                summaries[sid] = summary
                try:
                    _write_custom_title(sid, summary)
                except Exception:
                    pass
                changed = True
                log(bot.profile.name, "summary", "info", f"#{sid[:8]} → {summary}")
            sleep_fn(5)
        if changed:
            try:
                # 这里是后台线程：保存要排到事件循环上做，不能直接 _save()（见该方法说明）
                bot.store.save_threadsafe()
            except Exception as e:
                log(bot.profile.name, "summary", "warn", f"保存摘要失败（下次保存会带上）: {type(e).__name__}: {e}")
        if missing_done:
            log(bot.profile.name, "summary", "info", f"标记 {missing_done} 个已被清理的会话为不可摘要")
        stats[bot.profile.name] = {"api": api_done, "missing": missing_done, "pending": pending}
    return stats


def _bg_summary_loop():
    """扫描所有 profile 下未摘要的会话，逐个生成摘要。"""
    time.sleep(60)
    while True:
        try:
            _summary_pass(_bots)
        except Exception as e:
            log("global", "summary", "error", f"定时任务异常: {e}")
        time.sleep(_SUMMARY_INTERVAL_SEC)


def start_summary_thread() -> None:
    threading.Thread(target=_bg_summary_loop, daemon=True, name="bg-summary").start()


# ── 日志轮转（copytruncate）────────────────────────────────────
# bot 的 stdout 由 cc-lark.app 启动器 `>> ~/.feishu-claude/cc-lark.log` 追加重定向，
# 没有任何轮转，线上单文件涨到 106MB。这里在进程内做 copytruncate：复制到 .1、
# 原文件 truncate 到 0——fd 是 O_APPEND 打开的，truncate 后续写自动落到新文件头，
# 不用重开 stdout、不用 newsyslog 的 root 权限。复制与 truncate 之间的几毫秒内
# 写入的行会丢，日志场景可接受。
#   CC_LARK_LOG_PATH    默认 ~/.feishu-claude/cc-lark.log
#   CC_LARK_LOG_MAX_MB  默认 50；0 = 关闭
#   CC_LARK_LOG_KEEP    保留几代（.1 .. .N），默认 3


def rotate_log_if_needed(path: str, max_bytes: int, keep: int = 3) -> bool:
    """超过 max_bytes 就轮转一次；返回是否发生了轮转。"""
    import os
    import shutil

    if max_bytes <= 0 or not path or not os.path.isfile(path):
        return False
    try:
        if os.path.getsize(path) < max_bytes:
            return False
    except OSError:
        return False
    keep = max(1, int(keep))
    for i in range(keep - 1, 0, -1):
        src, dst = f"{path}.{i}", f"{path}.{i + 1}"
        if os.path.exists(src):
            os.replace(src, dst)
    shutil.copyfile(path, f"{path}.1")
    with open(path, "r+b") as f:
        f.truncate(0)
    return True


def _stdout_log_file() -> str:
    """stdout 实际追加写的那个普通文件（systemd `StandardOutput=append:` / shell `>>`）。

    服务器上 systemd 把 stdout 接到仓库里的 cc-lark.log，而默认路径是 Mac 启动器的
    ~/.feishu-claude/cc-lark.log——轮转线程盯着一个不存在的文件，真日志从 9 月涨到
    58MB 没人管。拿不到（不是 Linux / stdout 是终端或管道）就返回空串。
    """
    import os
    import stat

    try:
        target = os.readlink("/proc/self/fd/1")
        if os.path.isabs(target) and stat.S_ISREG(os.stat(target).st_mode):
            return target
    except OSError:
        pass
    return ""


def _log_rotation_settings() -> tuple[str, int, int]:
    import os

    path = os.path.expanduser(
        (os.getenv("CC_LARK_LOG_PATH") or _stdout_log_file() or "~/.feishu-claude/cc-lark.log").strip()
    )
    try:
        max_mb = float(os.getenv("CC_LARK_LOG_MAX_MB", "50") or "50")
    except ValueError:
        max_mb = 50.0
    try:
        keep = int(os.getenv("CC_LARK_LOG_KEEP", "3") or "3")
    except ValueError:
        keep = 3
    return path, int(max_mb * 1024 * 1024), keep


def _log_rotate_loop(path: str, max_bytes: int, keep: int) -> None:
    while True:
        try:
            if rotate_log_if_needed(path, max_bytes, keep):
                log(
                    "global",
                    "log",
                    "info",
                    f"日志已轮转：{path} 超过 {max_bytes // (1024 * 1024)}MB，旧内容移到 {path}.1",
                )
        except Exception as e:
            log("global", "log", "warn", f"日志轮转失败: {e}")
        time.sleep(600)


def start_log_rotation_thread() -> None:
    path, max_bytes, keep = _log_rotation_settings()
    if max_bytes <= 0:
        log("global", "log", "info", "日志轮转已关闭（CC_LARK_LOG_MAX_MB=0）")
        return
    threading.Thread(target=_log_rotate_loop, args=(path, max_bytes, keep), daemon=True, name="log-rotate").start()
    log("global", "log", "info", f"日志轮转已启动：{path} > {max_bytes // (1024 * 1024)}MB 时轮转，保留 {keep} 代")


# ── 附件临时文件清理 ─────────────────────────────────────────
# bot 把消息附件下到 attachment_store.attachment_dir()（数据盘，没有就系统临时目录；feishu_client 的 feishu-*、telegram_client 的 tg-*），
# 自己从不删，只靠 systemd-tmpfiles 的 30 天。12-21 盘点：6 天攒了 793 个 / 696MB，而
# 系统盘只有 48G、已经 91%。这里只清自己下的：临时目录顶层、文件名符合下载时那两种
# 命名的普通文件，超过保留期没动过就删。原件都还在 Lark / Telegram 里，要用可以重新下。
#   CC_LARK_ATTACHMENT_TTL_DAYS  默认 7；0 = 不清

_ATTACHMENT_NAME_RE = re.compile(r"^(?:feishu|tg)-(?:[0-9a-f]{6}-.+|[a-z_]+-[0-9a-f]{8}\.[A-Za-z0-9]+)$")


def _attachment_ttl_days() -> float:
    import os

    try:
        return float(os.getenv("CC_LARK_ATTACHMENT_TTL_DAYS", "7") or "7")
    except ValueError:
        return 7.0


def sweep_attachments(ttl_days: float, *, tmp_dir: str | None = None, now: float | None = None) -> tuple[int, int]:
    """删掉临时目录里超过 ttl_days 天没动过的附件，返回（删了几个，共多少字节）。"""
    import os
    import tempfile

    if ttl_days <= 0:
        return 0, 0
    tmp_dir = tmp_dir or tempfile.gettempdir()
    cutoff = (time.time() if now is None else now) - ttl_days * 86400
    removed = freed = 0
    try:
        entries = list(os.scandir(tmp_dir))
    except OSError:
        return 0, 0
    for entry in entries:
        if not _ATTACHMENT_NAME_RE.match(entry.name):
            continue
        try:
            if not entry.is_file(follow_symlinks=False):
                continue
            st = entry.stat(follow_symlinks=False)
            if st.st_mtime >= cutoff:
                continue
            os.unlink(entry.path)
        except OSError:
            continue
        removed += 1
        freed += st.st_size
    return removed, freed


def _attachment_sweep_loop(ttl_days: float) -> None:
    time.sleep(300)  # 启动先让路；短命进程（测试、预检）走不到这里
    while True:
        try:
            removed = freed = 0
            for tmp_dir in sweep_dirs():
                n, size = sweep_attachments(ttl_days, tmp_dir=tmp_dir)
                removed, freed = removed + n, freed + size
            if removed:
                log(
                    "global",
                    "tmp",
                    "info",
                    f"清掉 {removed} 个超过 {ttl_days:g} 天的附件临时文件，腾出 {freed / 1024 / 1024:.0f}MB",
                )
        except Exception as e:
            log("global", "tmp", "warn", f"附件临时文件清理失败: {e}")
        time.sleep(6 * 3600)


def start_attachment_sweeper() -> None:
    ttl_days = _attachment_ttl_days()
    if ttl_days <= 0:
        log("global", "tmp", "info", "附件临时文件清理已关闭（CC_LARK_ATTACHMENT_TTL_DAYS=0）")
        return
    threading.Thread(target=_attachment_sweep_loop, args=(ttl_days,), daemon=True, name="attachment-sweep").start()
    log("global", "tmp", "info", f"附件临时文件清理已启动：超过 {ttl_days:g} 天的删掉")


# ── 磁盘水位告警 ────────────────────────────────────────────
# 12-16 根盘写满：消息处理抛 OSError、pending_resumes.json 写失败，没有任何提醒。
# 每 10 分钟看一次 bot 用到的几个盘，超过阈值私聊 owner；同一个盘一天最多提醒一次，
# 回落到阈值以下再涨上去算新事件（全局事件只私聊一条，别在话题里刷）。
#   CC_LARK_DISK_ALERT_PCT  默认 90；0 = 关闭

_disk_alerted_at: dict[str, float] = {}


def _disk_paths() -> list[str]:
    import os

    paths = [os.path.dirname(os.path.abspath(__file__)), os.path.expanduser("~/.feishu-claude")]
    extra = os.getenv("CC_LARK_DISK_ALERT_PATHS", "/mnt/data")
    paths += [p.strip() for p in extra.split(",") if p.strip()]
    seen, out = set(), []
    for p in paths:
        try:
            dev = os.stat(p).st_dev
        except OSError:
            continue
        if dev not in seen:
            seen.add(dev)
            out.append(p)
    return out


def disk_alerts(threshold_pct: float, *, now: float | None = None, usage_fn=None) -> list[str]:
    """返回这一轮该发的告警文本（已按盘一天一次去重）。usage_fn 便于测试。"""
    import shutil

    now = time.time() if now is None else now
    usage_fn = usage_fn or shutil.disk_usage
    msgs = []
    for path in _disk_paths():
        try:
            u = usage_fn(path)
        except OSError:
            continue
        pct = u.used / u.total * 100 if u.total else 0
        if pct < threshold_pct:
            _disk_alerted_at.pop(path, None)
            continue
        last = _disk_alerted_at.get(path)
        if last is not None and now - last < 86400:
            continue
        _disk_alerted_at[path] = now
        msgs.append(
            f"💾 磁盘快满了：{path} 已用 {pct:.0f}%（剩 {u.free / 1024**3:.1f}G）。"
            f"写满时 bot 收不了消息、续跑记录也存不下（12-16 出过一次）。"
        )
    return msgs


def start_disk_watcher(notify_profile: str, notify_open_id: str) -> None:
    import os

    try:
        threshold = float(os.getenv("CC_LARK_DISK_ALERT_PCT", "90") or "90")
    except ValueError:
        threshold = 90.0
    bot = _bots.get(notify_profile)
    if threshold <= 0 or bot is None or not notify_open_id or _bot_loop is None:
        return

    def _loop():
        while True:
            try:
                for text in disk_alerts(threshold):
                    log("global", "disk", "warn", text)
                    asyncio.run_coroutine_threadsafe(bot.feishu.send_text_to_user(notify_open_id, text), _bot_loop)
            except Exception as e:
                log("global", "disk", "warn", f"磁盘检查失败: {e}")
            time.sleep(600)

    threading.Thread(target=_loop, daemon=True, name="disk-watch").start()
    log("global", "disk", "info", f"磁盘告警已启动：超过 {threshold:.0f}% 私聊提醒")


# ── 外部触发接口被人试探时提醒 ──────────────────────────────
# 判断和去重都在 external_api.auth_failure_alert（10 分钟内鉴权失败太多、一波只提醒一条），
# 这里只管每分钟问一次、把文本私聊给 owner。


def start_extapi_auth_watcher(notify_profile: str, notify_open_id: str) -> None:
    import external_api

    bot = _bots.get(notify_profile)
    if bot is None or not notify_open_id or _bot_loop is None:
        return

    def _loop():
        while True:
            time.sleep(60)
            try:
                text = external_api.auth_failure_alert()
                if text:
                    log("global", "extapi", "warn", "鉴权失败太多，私聊提醒 owner 一次")
                    asyncio.run_coroutine_threadsafe(bot.feishu.send_text_to_user(notify_open_id, text), _bot_loop)
            except Exception as e:
                log("global", "extapi", "warn", f"鉴权失败提醒没发出去: {type(e).__name__}: {e}")

    threading.Thread(target=_loop, daemon=True, name="extapi-auth-watch").start()


# ── Claude Max 用量监控（5h/7d 跨阈值 + 重置通报）─────────────


def start_quota_watcher(
    notify_profile: str,
    notify_open_id: str,
    interval_sec: int = 600,
    *,
    enable_account_switcher: bool = False,
    switcher_cooldown_sec: int = 1800,
) -> None:
    """启动 quota_watcher 后台线程。

    通报通过 `notify_profile` 这个 bot 的 send_text_to_user 发给 `notify_open_id`。
    watcher 跑在独立线程，所以 send_fn 用 run_coroutine_threadsafe 把异步发送
    投回 bot_loop。

    enable_account_switcher：True 时同时启用多账户智能切换。每次 poll 之后
    探测所有 ~/.claude/accounts/*.json、按 5h+7d headroom 打分、必要时调
    account_switcher.use_account(name) 切到更优账户（keychain + ~/.claude.json
    identity 一起搬）。冷却 switcher_cooldown_sec 内不连切。正在跑 claude
    子进程时推迟到下一轮。
    """
    if _bot_loop is None or not _bots:
        raise RuntimeError("runtime not configured; call configure() first")
    bot = _bots.get(notify_profile)
    if bot is None:
        log("global", "quota", "warn", f"quota_watcher: profile {notify_profile!r} 未加载，跳过")
        return
    if not notify_open_id:
        log("global", "quota", "warn", "quota_watcher: notify_open_id 为空，跳过启动")
        return

    from quota_watcher import start_watcher_thread

    def _send(text: str) -> None:
        # watcher 线程里被调，必须投回 bot_loop 跑 async send
        try:
            asyncio.run_coroutine_threadsafe(bot.feishu.send_text_to_user(notify_open_id, text), _bot_loop)
        except Exception as e:
            log(notify_profile, "quota", "error", f"投递 quota 通报失败: {e}")

    switcher = None
    if enable_account_switcher:
        try:
            from account_switcher import AccountSwitcher, set_default_switcher

            # 注：不再传 has_active_children_fn——Claude 支持 keychain 热切换，正在跑的
            # claude 子进程不受影响，没必要因"有活跃子进程"而推迟切换。
            switcher = AccountSwitcher(send_fn=_send, cooldown_sec=switcher_cooldown_sec, enabled=True)
            # 注册成模块级默认实例：spawn claude 前（claude_runner.run_claude）按需
            # 触发 maybe_switch_before_spawn，不必等 quota_watcher 10min 轮询。
            set_default_switcher(switcher)
            log("global", "switcher", "info", f"account_switcher 启用，冷却 {switcher_cooldown_sec}s")
        except Exception as e:
            log("global", "switcher", "error", f"account_switcher 启动失败: {e}")
            switcher = None

    # 启动期凭证自愈：cc-lark /restart 周期里观察到 Claude CLI / MCP 子系统
    # 偶发把凭证 blob 覆写为只剩 mcpOAuth，丢掉 claudeAiOauth。这里先自检
    # 一次，缺失就从 saved 账户文件恢复（同时 patch ~/.claude.json identity），
    # 并 Lark 通报 owner。凭证存储按平台分流（macOS keychain / Linux
    # ~/.claude/.credentials.json），文案里用 store 变量说清是哪个。
    try:
        from account_switcher import auto_stash_identity_for_current, credentials_store_label, ensure_keychain_intact

        store = credentials_store_label()
        status, name = ensure_keychain_intact()
        if status == "pinned":
            log("global", "switcher", "info", f"凭证由 env `{name}` 指定，跳过 {store} 自检")
        elif status == "restored":
            log("global", "switcher", "warn", f"{store} claudeAiOauth 缺失，已从 {name!r} 自动恢复")
            _send(
                f"⚠️ **凭证自愈**\n\n"
                f"启动时发现 `{store}` 缺 `claudeAiOauth`，已从 saved 账户 `{name}` 写回。\n"
                f"根因怀疑是 Claude CLI / MCP 在 cc-lark 重启周期里只写 mcpOAuth 覆盖了 blob。"
            )
        elif status == "no_active":
            log("global", "switcher", "error", f"{store} claudeAiOauth 缺失且无可用 saved 账户")
            _send(
                f"⚠️ `{store}` 缺 `claudeAiOauth` 且 `~/.claude/accounts/` 没有可用 saved 账户——请手动 `claude` 登录或 `claude-switch use <name>`"
            )
        elif status == "error":
            log("global", "switcher", "error", f"凭证自愈失败: {name}")

        # 顺便：当前账户的 saved file 如果没存 identity，把 ~/.claude.json 抠一份补上。
        # 用户手动 login 切到 reg 干了一阵子，cc-lark 启动时就能自动把当时的 reg
        # identity stash 回 reg.json，下次切换才丝滑。
        # env 钉死时账户池不生效，没必要动 saved 账户文件。
        try:
            st, nm = ("noop", None) if status == "pinned" else auto_stash_identity_for_current()
            if st == "stashed":
                log("global", "switcher", "info", f"identity 已从 ~/.claude.json 自动 stash 回 {nm!r}")
            elif st == "error":
                log("global", "switcher", "warn", f"identity auto-stash 失败: {nm}")
        except Exception as e:
            log("global", "switcher", "warn", f"identity auto-stash 异常: {e}")
    except Exception as e:
        log("global", "switcher", "error", f"凭证自愈异常: {e}")

    start_watcher_thread(_send, interval=interval_sec, switcher=switcher)
    log(
        notify_profile,
        "quota",
        "info",
        f"quota watcher 启动 → 通报到 {notify_open_id[:14]}... 每 {interval_sec}s"
        + ("，账户智能切换：开" if switcher is not None else ""),
    )


def start_codex_quota_watcher(notify_profile: str, notify_open_id: str, interval_sec: int = 1800) -> None:
    """启动 Codex 额度监控后台线程：窗口重置时给 owner 发 Lark 私信。

    通报通过 `notify_profile` 这个 bot 的 Markdown 卡片发给 `notify_open_id`。
    watcher 跑在独立线程，send_fn 用 run_coroutine_threadsafe 投回 bot_loop。
    """
    if _bot_loop is None or not _bots:
        raise RuntimeError("runtime not configured; call configure() first")
    bot = _bots.get(notify_profile)
    if bot is None:
        log("global", "codex_quota", "warn", f"codex_quota_watcher: profile {notify_profile!r} 未加载，跳过")
        return
    if not notify_open_id:
        log("global", "codex_quota", "warn", "codex_quota_watcher: notify_open_id 为空，跳过启动")
        return

    from codex_quota_watcher import start_watcher_thread as start_codex_watcher

    def _send(text: str) -> None:
        try:
            fut = asyncio.run_coroutine_threadsafe(
                bot.feishu.send_card_to_user(notify_open_id, content=text, loading=False), _bot_loop
            )
            # 阻塞等发送真正落地：否则 Future 被丢弃，协程内抛的异常（如对方从未
            # 开通与该 bot 的私聊 → 发不出去）会被静默吞掉，日志里查不到，看起来
            # 就像"重置了却没通报"。watcher 跑在独立线程，这里 block 一会儿无妨。
            fut.result(timeout=30)
        except Exception as e:
            log(
                notify_profile,
                "codex_quota",
                "error",
                f"投递 codex 额度通报失败（收件人 {notify_open_id[:14]}...）: {e}",
            )

    start_codex_watcher(_send, interval=interval_sec)
    log(
        notify_profile,
        "codex_quota",
        "info",
        f"codex 额度监控启动 → 通报到 {notify_open_id[:14]}... 每 {interval_sec}s",
    )


# ── 为 profile 启动 WebSocket 客户端 ─────────────────────────


def start_profile_channel(bot: BotInstance) -> None:
    """按渠道起这个 profile 的入站通道：Lark 走 WS 长连接，Telegram 走长轮询。

    两条通道最后都把事件投给同一个 `_bindings.on_lark_message`（Telegram 侧由
    telegram_gateway 把 update 翻成 Lark 事件的形状），所以业务层无感。
    """
    if bot.profile.is_telegram:
        start_profile_polling(bot)
        return
    start_profile_ws(bot)


def start_profile_polling(bot: BotInstance) -> None:
    """Telegram：getUpdates 长轮询（独立线程，异常自愈）。"""
    if _bindings is None or _bot_loop is None:
        raise RuntimeError("runtime not configured; call configure() first")
    if _bindings.start_telegram_polling is None:
        raise RuntimeError("RuntimeBindings.start_telegram_polling 没给，起不了 Telegram profile")

    name = bot.profile.name

    def _submit(coro):
        return asyncio.run_coroutine_threadsafe(coro, _bot_loop)

    def _touch():
        touch_event()
        _touch_profile_event(name)

    _touch_profile_event(name)
    _bindings.start_telegram_polling(bot, submit=_submit, on_message=_bindings.on_lark_message, touch=_touch)
    hint = (
        ""
        if bot.feishu.can_read_all_group_messages
        else (
            "；⚠️ privacy mode 开着，群里只能收到「@ 到 bot / 回复 bot / 斜杠命令」"
            "（BotFather → /setprivacy → Disable 才能读全群上下文）"
        )
    )
    log(name, "tg", "info", f"Telegram 长轮询已启动 (@{bot.feishu.bot_username or '?'}){hint}")


def start_profile_ws(bot: BotInstance) -> None:
    """为一个 profile 启动独立 WS 客户端（跑在单独线程，监督式自愈）。

    历史坑：lark_oapi 的 ws.Client.start() 内部虽有无限 _reconnect()，但若重连
    期间 _try_connect 抛出 ClientException（凭证错误 / 服务端某些返回码），异常会
    一路冒泡冲出 start() 把线程结束掉。旧实现只调一次 start()、不监督，于是这条
    WS 永久变哑（进程不崩、其它 profile 照常、launchd 不重启、lark_oapi 自身的
    日志又不进 cc-lark 日志 → 完全静默）。这里用监督循环包住：start() 一旦返回
    或抛异常，就退避后**重建 client 重连**，让单条 WS 死亡可自愈而无需整进程重启。
    """
    if _bindings is None or _bot_loop is None:
        raise RuntimeError("runtime not configured; call configure() first")
    name = bot.profile.name

    def _on_message(data) -> None:
        touch_event()
        _touch_profile_event(name)
        asyncio.run_coroutine_threadsafe(_bindings.on_lark_message(bot, data), _bot_loop)

    def _on_recall(data) -> None:
        touch_event()
        _touch_profile_event(name)
        if _bindings.on_lark_recall is not None:
            asyncio.run_coroutine_threadsafe(_bindings.on_lark_recall(bot, data), _bot_loop)

    def _on_card(data):
        touch_event()
        _touch_profile_event(name)
        # The WS connection is authenticated for this exact app/profile.  Pass the
        # bound bot through; action.value.profile must never be allowed to reroute it.
        return _bindings.on_card_action(bot, data)

    def _build_client():
        handler = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(_on_message)
            # 撤回：还在排队没送进模型的插话跟着取消（应用要订阅 im.message.recalled_v1）
            .register_p2_im_message_recalled_v1(_on_recall)
            .register_p2_card_action_trigger(_on_card)
            .register_p2_im_message_message_read_v1(lambda _e: None)
            # 表情回应事件没人消费，但应用订阅了它 → SDK 每条都刷一行 ERROR "processor not found"
            # （36 小时 342 条，占日志 ERROR 七成，真错误被淹没）。注册 no-op 吞掉。
            .register_p2_im_message_reaction_created_v1(lambda _e: None)
            .register_p2_im_message_reaction_deleted_v1(lambda _e: None)
            # 开发者后台还订阅着 v1.0 旧版「接收消息」（p1 `message`），v2 那份已经处理了。
            # 不注册的话 SDK 每条消息每个 bot 都刷一行 ERROR "processor not found,
            # type: message"——12-13~12-20 一周 5015 条，占日志 ERROR 的 99%。
            .register_p1_customized_event("message", lambda _e: None)
            .build()
        )
        return lark.ws.Client(
            bot.profile.app_id,
            bot.profile.app_secret,
            event_handler=handler,
            domain=bot.profile.domain,
            log_level=lark.LogLevel.INFO,
        )

    def _run():
        backoff = 5
        while True:
            started = time.time()
            try:
                # 每次都换一个全新的事件循环 + 全新 client：重连后旧 client 的内部
                # 状态（_connected/_ws）已脏，复用会卡死。lark_oapi 模块级 loop 代理
                # 按当前线程默认 loop 分发，不同 profile 的 WS 互不打架。
                asyncio.set_event_loop(asyncio.new_event_loop())
                _build_client().start()
                reason = "start() 正常返回（SDK 已放弃内部重连）"
            except Exception as e:
                reason = f"{type(e).__name__}: {e}"
            lived = int(time.time() - started)
            # 连得久（>2min）说明是新一次断线，退避重置；短时间反复失败才指数退避。
            if lived > 120:
                backoff = 5
            log(name, "ws", "warn", f"WS 断开（存活 {lived}s）：{reason}；{backoff}s 后重连")
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)

    _touch_profile_event(name)  # 启动即视为「刚活跃」，避免看门狗误判
    threading.Thread(target=_run, daemon=True, name=f"ws-{name}").start()
    log(name, "ws", "info", f"WS 客户端已启动 ({bot.profile.brand_label} · {bot.profile.domain})")


# ── 定时任务调度 ─────────────────────────────────────────────

_scheduler = None  # 持有引用避免被 GC


def start_scheduler_bg(config_path: str) -> None:
    """主入口调一次。BackgroundScheduler 自己跑独立线程，不依赖 bot_loop 的 timer。

    job 触发时同步 wrapper 用 run_coroutine_threadsafe 把 async 业务投回 bot_loop —
    跨睡眠周期的 monotonic drift 不再影响调度准确性（详见 scheduler.py docstring）。
    """
    global _scheduler
    if _bot_loop is None or _bindings is None:
        raise RuntimeError("runtime not configured; call configure() first")
    try:
        _scheduler = start_scheduler(
            config_path=config_path, bots=_bots, bot_loop=_bot_loop, spawn_fn=_bindings.spawn_fn
        )
    except Exception as e:
        log("global", "scheduler", "error", f"启动失败: {type(e).__name__}: {e}")
        traceback.print_exc(file=sys.stdout)
