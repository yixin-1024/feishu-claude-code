"""飞书/Lark × Claude Code Bot — 启动入口。

各子模块职责：
    bot_config      多 profile 配置加载（含 trinity role 字段）
    bot_instance    BotInstance：一个 profile 的运行时状态封装
    dispatcher      消息分发 + 业务核心（handle_message_async / _process_message / 卡片回调 ...）
    http_server     卡片回调 + /spawn / /trigger / /reload / /handover 等本机控制端点
    runtime         事件循环 / 看门狗 / WS 启动 / 摘要后台 / scheduler
    trinity_dispatch  三省体系 bot↔bot 调度
    lark_prompts    Prompt 模板加载器（prompts/{role}.md）

启动顺序（main 函数里）：
    1. install_loop_proxy（必须在 ws.Client 创建前）
    2. 创建 _bot_loop 并起后台线程
    3. 实例化所有 BotInstance
    4. configure 三个层（dispatcher / http_server / runtime）注入 loop/bots/handlers
    5. 启动 HTTP server + ngrok
    6. 启动看门狗 + 摘要后台
    7. 为每个 profile 起 WS 客户端
    8. 启动 scheduler
"""

from __future__ import annotations

import asyncio
import os
import sys
import time

# 确保项目目录在 sys.path 最前面
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# 必须抢在任何人 import lark_oapi 之前；开关写在 .env 里，所以先让 bot_config 把它读进来。
import bot_config as config
import lark_slim

_LARK_SDK_NOTE = lark_slim.install()

# install_loop_proxy 必须在创建任何 ws.Client 之前。runtime.__init__ 不动它，
# 提供一个 install 函数让主入口显式触发。
from runtime import install_loop_proxy, install_ws_timeout

install_loop_proxy()
install_ws_timeout()

from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse

import all_autorefresh
import dispatcher
import external_api
import group_allowlist
import hot_restart
import http_server
import inbox_watcher
import runtime
import telegram_gateway
from bot_instance import BotInstance, set_registry
from command_handlers import account_admin
from scheduler import (
    ThreadDelivery,
    cancel_wake,
    configure_delivery,
    fire_task_now,
    list_crons,
    list_tasks,
    reload_tasks,
    schedule_cron,
    schedule_wake,
)

# profile_name → BotInstance（跨进程共享，dispatcher / http_server / runtime 都依赖）
_bots: dict[str, BotInstance] = {}

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _external_api_deps(bot_loop: asyncio.AbstractEventLoop) -> external_api.ExternalApiDeps:
    """给外部触发 API 注入业务能力：派单 / 读 thread / 同步等 bot_loop 的结果。"""

    def _run_coro(coro, timeout: float):
        return asyncio.run_coroutine_threadsafe(coro, bot_loop).result(timeout=timeout)

    async def _dispatch(bot, *, agent: str = "", **kwargs):
        # route 可以指定 agent="gpt" 之类，把这条外部事件交给别的后端 bot 跑
        target_bot = None
        if agent:
            target_bot, err = http_server.resolve_target_agent(
                _bots, agent, exclude=bot.profile.name, chat_id=(kwargs.get("group_chat_id") or "").strip()
            )
            if target_bot is None:
                return {"ok": False, "error": err}
        return await dispatcher.dispatch_task(bot, target_bot=target_bot, **kwargs)

    async def _check_membership(bot, chat_id: str):
        return await bot.feishu.is_bot_in_chat(chat_id)

    async def _add_group(bot, chat_id: str, cwd: str):
        # 在 bot_loop 上改 profile 的白名单/映射：和 /group add 同一线程，不和消息处理抢
        return group_allowlist.add_chat_to_profile(bot.profile, chat_id, cwd)

    return external_api.ExternalApiDeps(
        bots=_bots,
        dispatch=_dispatch,
        read_thread=dispatcher.read_thread,
        run_coro=_run_coro,
        continue_thread=dispatcher.continue_task,
        check_membership=_check_membership,
        add_group=_add_group,
    )


def _thread_delivery() -> ThreadDelivery:
    """定时唤醒 / 重启续跑到点后，由 dispatcher 把活送进话题。"""
    return ThreadDelivery(
        wake_thread_announced=dispatcher.wake_thread_announced,
        wake_thread_as_user=dispatcher.wake_thread_as_user,
        resume_run_internal=dispatcher.resume_run_internal,
        replay_pending_start=dispatcher.replay_pending_start,
        notify_resume_skipped=dispatcher.notify_resume_skipped,
        is_duplicate_event=dispatcher._is_duplicate_event,
    )


def _on_card_action(bot: BotInstance, data):
    """长连接的卡片点击：先拦非管理员的切号按钮，其余原样交给 dispatcher（验签、去重都在那边）。"""
    value = data.event.action.value or {}
    if denied := account_admin.button_denied(bot, data.event.operator.open_id, value.get("action", "")):
        return P2CardActionTriggerResponse({"toast": {"type": "warning", "content": denied}})
    return dispatcher.on_card_action(bot, data)


def _make_reload_all(ext_cfg_path: str):
    """/reload 一并刷新定时任务和外部触发路由（两份 yaml 都不必重启 bot）。"""

    def _reload_all() -> dict:
        result = reload_tasks()
        if ext_cfg_path:
            result["external_api"] = external_api.reload()
        return result

    return _reload_all


def main():  # noqa: C901
    # 没走 log() 的 print 行（[scheduler/wake] [thread] [retry] …）补上时间戳
    import log_util

    log_util.install_stdout_timestamps()
    # 热重启（execve）过来的：上一个镜像留下的子进程现在归我们收尸，最先登记，
    # 免得它们退出后变僵尸（见 hot_restart.reap_inherited_children）。
    hot_handoff = os.environ.pop(hot_restart.ENV_HANDOFF, "")
    if hot_handoff:
        n = hot_restart.reap_inherited_children()
        print(f"♻️ 热重启：新代码已接手（PID 不变），收养 {n} 个旧子进程")
    print("🚀 飞书/Lark Agent Bot 启动中...")
    print(f"   Lark SDK    : {_LARK_SDK_NOTE}")
    print(f"   已加载 {len(config.PROFILES)} 个 profile")
    for p in config.PROFILES:
        if p.allowed_open_ids:
            allow_desc = f"{len(p.allowed_open_ids)} 人"
        else:
            # Telegram bot 的用户名是公开的，白名单为空时网关一律拒绝（见 acl_reject）
            allow_desc = "⛔ 空=全拒" if p.is_telegram else "⚠️ 所有人"
        group_desc = f"{len(p.allowed_group_chat_ids)} 群" if p.allowed_group_chat_ids else "禁用"
        role_desc = f"role={p.role}" if p.role else "—"
        ident = f"bot_id={p.app_id}" if p.is_telegram else f"app={p.app_id}"
        print(
            f"   · {p.name:<10} {p.brand_label}  "
            f"{ident}  runner={p.runner} model={p.default_model or config.DEFAULT_MODEL}  "
            f"cwd={p.default_cwd}  "
            f"allow={allow_desc}  groups={group_desc}  "
            f"lark-cli profile={p.lark_cli_profile}  {role_desc}"
        )
    print(f"   默认后端    : {config.DEFAULT_RUNNER}")
    print(f"   默认模型    : {config.DEFAULT_MODEL}")
    print(f"   权限模式    : {config.PERMISSION_MODE}")
    if config.TRINITY_ENABLED:
        print(f"   Trinity     : 已启用（roles: {sorted(config.PROFILES_BY_ROLE.keys())}）")

    # 1) 启动跨 profile 的 bot 事件循环
    bot_loop = runtime.create_bot_loop()

    # 2) 实例化所有 BotInstance
    for p in config.PROFILES:
        _bots[p.name] = BotInstance(p)
    set_registry(_bots)

    # 3) control plane secret：显式 env 优先，否则生成/复用 0600 token 文件。
    # 先写回 os.environ，后续每个 agent spawn 才能把同一个 token 注入 cc_mcp_server。
    control_token = http_server.load_or_create_control_token()
    os.environ["CC_LARK_CONTROL_TOKEN"] = control_token
    os.environ["CC_LARK_CONTROL_PORT"] = str(config.CONTROL_PORT)

    # 4) 三个层都通过 configure() 注入依赖（避免循环 import）
    dispatcher.configure(bot_loop=bot_loop, bots=_bots)

    # 4.1) 外部事件触发 API：后端服务 → HTTP → 在配置好的群里开话题跑 agent。
    # 配置文件不存在 = 功能关闭（/api/v1/* 一律 503），不影响其余启动流程。
    ext_cfg_path = os.path.join(_BASE_DIR, "external_triggers.yaml")
    try:
        ext_cfg = external_api.load_config(ext_cfg_path)
    except Exception as e:
        print(f"⚠️ external_triggers.yaml 加载失败，外部触发 API 保持关闭: {e}")
        ext_cfg = external_api.ApiConfig()
    external_api.configure(config=ext_cfg, deps=_external_api_deps(bot_loop), config_path=ext_cfg_path)

    http_server.configure(
        bot_loop=bot_loop,
        bots=_bots,
        handlers=http_server.HttpHandlers(
            handle_spawn=dispatcher.handle_spawn,
            handle_handover=dispatcher.handle_handover,
            handle_set_mode=dispatcher.handle_set_mode,
            handle_menu_command=dispatcher.handle_menu_command,
            handle_switch_usage=dispatcher.handle_switch_usage,
            handle_resume_session=dispatcher.handle_resume_session,
            handle_button_reply=dispatcher.handle_button_reply,
            fire_task=fire_task_now,
            list_tasks=list_tasks,
            reload_tasks=_make_reload_all(ext_cfg_path),
            schedule_wake=schedule_wake,
            cancel_wake=cancel_wake,
            dispatch_task=dispatcher.dispatch_task,
            read_thread=dispatcher.read_thread,
            handover_task=dispatcher.handover_task,
            steer_thread=dispatcher.steer_or_append_thread,
            set_model_effort=dispatcher.set_thread_model_effort,
            schedule_cron=schedule_cron,
            list_crons=list_crons,
            card_action_ext=dispatcher.card_action_ext,
        ),
        control_token=control_token,
    )
    # /cron 卡片上的暂停 / 恢复 / 删除按钮改完 yaml 后要重载（同 http /reload）
    dispatcher.CRON_RELOAD = _make_reload_all(ext_cfg_path)

    runtime.configure(
        bot_loop=bot_loop,
        bots=_bots,
        bindings=runtime.RuntimeBindings(
            on_lark_message=dispatcher.handle_message_async,
            on_card_action=_on_card_action,
            spawn_fn=dispatcher.handle_spawn,
            on_lark_recall=dispatcher.handle_recall_async,
            start_telegram_polling=telegram_gateway.start_polling,
        ),
    )
    configure_delivery(_thread_delivery())

    # 5) 拆分 HTTP listener：ngrok 只暴露 callback；control 只绑 loopback + token。
    cb_port = config.CALLBACK_PORT
    control_port = config.CONTROL_PORT
    if cb_port == control_port:
        raise RuntimeError("CONTROL_PORT must differ from CALLBACK_PORT")
    http_server.start_callback_server(cb_port)
    http_server.start_control_server(control_port)
    ngrok_url = http_server.start_ngrok(cb_port)
    if ngrok_url:
        print(f"   卡片回调    : {ngrok_url}/callback")
    else:
        print(f"   卡片回调    : http://localhost:{cb_port}/callback (需启动 ngrok)")
    print(f"   本机控制面  : http://127.0.0.1:{control_port} (Bearer token)")
    if external_api.is_enabled():
        base = ngrok_url or f"http://localhost:{cb_port}"
        print(
            f"   外部触发 API: {base}/api/v1/agent-tasks  "
            f"（{len(ext_cfg.routes)} route / {len(ext_cfg.clients)} client）"
        )
        for r in ext_cfg.routes.values():
            chat_desc = f"{r.chat_id[:14]}..." if r.chat_id else "-"
            if r.dynamic_chat:
                chat_desc += f" +{len(external_api.registered_chats(r.name))} 动态群"
            print(f"     · {r.name:<20} profile={r.profile} chat={chat_desc} cwd={r.cwd}")
        # 群 ↔ workspace 对不上是最容易犯又最难发现的配置错（消息跑错群），启动就喊出来
        for line in external_api.audit_route_groups():
            print(f"   ⚠️ {line}")
    else:
        print("   外部触发 API: 未启用（缺 external_triggers.yaml 或密钥未配）")

    # 6) 后台基础设施
    runtime.start_summary_thread()
    runtime.start_log_rotation_thread()
    runtime.start_attachment_sweeper()

    # 6.5) Telegram profile 先握手拿 bot 身份：@username 决定"怎样算 @ 到我"，
    # 所以必须在开始收消息之前拿到，不能等第一条消息来了再补。
    for bot in _bots.values():
        if not bot.profile.is_telegram:
            continue
        try:
            me = asyncio.run_coroutine_threadsafe(bot.feishu.get_me(), bot_loop).result(timeout=20)
            print(f"   Telegram    : {bot.profile.name} → @{me.get('username', '?')} (id={me.get('id')})")
            if not bot.feishu.can_read_all_group_messages:
                print(
                    "   ⚠️ privacy mode 开着：群里只能收到「@ bot / 回复 bot / 斜杠命令」，"
                    "读全群上下文需 BotFather → /setprivacy → Disable"
                )
            # 顺手把斜杠命令菜单注册上（手机上就有 "/" 菜单可点）。
            # CC_TG_SET_COMMANDS=0 可关（想在 BotFather 里自己维护菜单时）。
            if os.getenv("CC_TG_SET_COMMANDS", "1").strip().lower() not in ("0", "false", "no", "off"):
                asyncio.run_coroutine_threadsafe(bot.feishu.set_my_commands(), bot_loop).result(timeout=20)
        except Exception as e:
            print(f"   ⚠️ Telegram profile {bot.profile.name} getMe 失败: {e}")
        # Telegram 自己没有语音识别：借本进程里任一 Lark profile 的 ASR 通道
        asr_name = os.getenv("CC_TG_ASR_PROFILE", "").strip()
        asr_bot = (
            _bots.get(asr_name) if asr_name else next((b for b in _bots.values() if not b.profile.is_telegram), None)
        )
        if asr_bot is not None and not asr_bot.profile.is_telegram:
            bot.feishu.asr_client = asr_bot.feishu

    # 6.9) 热重启接管：在入站通道连上之前把上一个镜像交过来的任务接回去（先占住会话锁
    # 和并发额度，新消息进来时才会正确地排队 / 插话）；顺带清扫没人要的托管目录。
    try:
        adopted = asyncio.run_coroutine_threadsafe(dispatcher.adopt_handoff(hot_handoff), bot_loop).result(timeout=60)
        if hot_handoff:
            print(f"♻️ 热重启：接回 {len(adopted)} 个任务")
    except Exception as e:
        print(f"⚠️ 热重启接管失败（交给自动续跑）: {type(e).__name__}: {e}")

    # 7) 每个 profile 起入站通道（Lark=WS 长连接 / Telegram=getUpdates 长轮询）
    print("✅ 连接入站通道（自动重连）...")
    for bot in _bots.values():
        runtime.start_profile_channel(bot)

    # 7.1) OpenAI Dots：常驻转发器，豆包说的每一条都转回和用户的 Lark 私聊
    for bot in _bots.values():
        if bot.profile.runner == "dots" and not bot.profile.is_telegram:
            import dots_runner

            async def _start_dots_follower(b=bot):
                dots_runner.start_relay(b)

            asyncio.run_coroutine_threadsafe(_start_dots_follower(), bot_loop)
            print(f"🫧 Dots 转发器已挂到 profile {bot.profile.name}")

    # 8) 定时任务调度器（独立后台线程，绕开 asyncio monotonic timer 的 macOS 睡眠坑）
    sched_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scheduled_tasks.yaml")
    runtime.start_scheduler_bg(sched_path)

    # 8.1) inbox_watcher：事件驱动的"任务派单扫描器"
    inbox_cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "inbox_config.yaml")
    inbox_watcher.start(inbox_cfg_path, _bots, bot_loop)

    # 8.2) external_web_watcher：外部群个人号协议监听器
    ext_cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "external_groups.yaml")
    if os.path.exists(ext_cfg_path):
        from external_watcher.watcher import ExternalWebWatcher

        ext_watcher = ExternalWebWatcher(ext_cfg_path)
        asyncio.run_coroutine_threadsafe(ext_watcher.start(), bot_loop)

    # 8.3) /all 卡自动刷新：只跟 .env 里点了名的人私聊里最后一条 /all（见 all_autorefresh）
    auto_all = all_autorefresh.configured_profiles(_bots)
    if auto_all:
        asyncio.run_coroutine_threadsafe(all_autorefresh.run_loop(_bots, dispatcher.refresh_all_card), bot_loop)
        print(f"🔁 /all 卡自动刷新: 每 {all_autorefresh.interval_sec()}s（{', '.join(auto_all)}）")

    # 9) Claude Max 用量监控：跨阈值 / 窗口重置时主动给 owner 私聊通报
    # 通报通道：QUOTA_NOTIFY_PROFILE / QUOTA_NOTIFY_OPEN_ID 显式指定，
    # 缺省退回到第一个 profile 的第一个 allowed_open_id（默认 owner）。
    notify_profile = os.getenv("QUOTA_NOTIFY_PROFILE") or config.PROFILES[0].name
    explicit_id = os.getenv("QUOTA_NOTIFY_OPEN_ID", "").strip()
    if explicit_id:
        notify_open_id = explicit_id
    else:
        target = config.PROFILES_BY_NAME.get(notify_profile) or config.PROFILES[0]
        # allowed_open_ids 是 set：next(iter(...)) 的顺序受 hash 随机化影响，每次重启
        # 可能落到白名单里不同的人（曾导致额度通报发错人）。sorted 保证确定性，并
        # 告警提醒：真正指向 owner 请在 .env 显式配 QUOTA_NOTIFY_OPEN_ID。
        notify_open_id = next(iter(sorted(target.allowed_open_ids)), "")
        if notify_open_id:
            print(f"⚠️ QUOTA_NOTIFY_OPEN_ID 未配置，回退到 {notify_open_id[:14]}...（建议 .env 钉死收件人）")
    interval = int(os.getenv("QUOTA_WATCH_INTERVAL_SEC", "600"))
    # ACCOUNT_AUTO_SWITCH=1 启用多账户智能切换；冷却默认 30 min
    enable_switch = os.getenv("ACCOUNT_AUTO_SWITCH", "0").strip().lower() in ("1", "true", "yes", "on")
    switch_cooldown = int(os.getenv("ACCOUNT_SWITCH_COOLDOWN_SEC", "1800"))
    # 没有 claude profile 的机器（如手机上只跑 qoder）不碰 Claude 凭证：否则启动自检
    # 会私信 owner「缺 claudeAiOauth」，quota 轮询也只会报错。
    if any(getattr(p, "runner", "") == "claude" for p in config.PROFILES):
        try:
            runtime.start_quota_watcher(
                notify_profile,
                notify_open_id,
                interval,
                enable_account_switcher=enable_switch,
                switcher_cooldown_sec=switch_cooldown,
            )
        except Exception as e:
            print(f"⚠️ quota_watcher 启动失败: {e}")
    else:
        print("   Claude 额度监控: 跳过（没有 claude 后端的 profile）")

    # 9.0) 磁盘水位告警（12-16 根盘写满过一次，没人知道）
    try:
        runtime.start_disk_watcher(notify_profile, notify_open_id)
    except Exception as e:
        print(f"⚠️ 磁盘告警启动失败: {e}")

    # 9.1) Codex 额度监控：每 30 min 查一次，窗口重置时私信 owner（仅当有 codex profile）
    if any(getattr(p, "runner", "") == "codex" for p in config.PROFILES):
        codex_interval = int(os.getenv("CODEX_QUOTA_WATCH_INTERVAL_SEC", "1800"))
        codex_notify_profile = os.getenv("CODEX_QUOTA_NOTIFY_PROFILE") or notify_profile
        codex_notify_open_id = os.getenv("CODEX_QUOTA_NOTIFY_OPEN_ID", "").strip() or notify_open_id
        try:
            runtime.start_codex_quota_watcher(codex_notify_profile, codex_notify_open_id, codex_interval)
        except Exception as e:
            print(f"⚠️ codex_quota_watcher 启动失败: {e}")

    # 主线程保持运行
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        print("\n⛔ 退出")


if __name__ == "__main__":
    main()
