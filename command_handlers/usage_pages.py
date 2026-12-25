"""/usage：每个 runner 一页。Claude 那页在 claude_usage。"""

import asyncio
from dataclasses import dataclass

import codex_quota
import quota_format
from command_handlers import (
    agy_accounts,
    agy_quota,
    card_buttons,
    claude_usage,
    codex_accounts,
    context_usage,
    model_panel,
)
from command_handlers.registry import CommandContext, LockFree, Reply, command


# ── /usage：每个 runner 一页 ──────────────────────────────────────────────
@dataclass(frozen=True)
class _UsageView:
    """渲染一页 /usage 要的东西。"""

    ctx: CommandContext
    runner: str
    cur: dict  # 会话原始记录

    @property
    def last_usage(self) -> dict:
        return self.cur.get("last_usage") or {}

    def model(self) -> str:
        return model_panel.session_model(self.ctx.store, self.cur, self.ctx.chat_id, self.runner)

    def context_line(self, model: str) -> str:
        return context_usage.format_context_line(
            self.cur.get("session_id"), model, runner=self.runner, current_usage=self.last_usage or None
        )

    def reply(self, lines: list[str], buttons: list[dict] | None = None) -> str | dict:
        """没给按钮就只放一个刷新；没有 chat_id（按钮没处回传）时是纯文本。"""
        text = "\n".join(lines)
        if not buttons and self.ctx.chat_id:
            buttons = [card_buttons.run_cmd_button("🔄 刷新", "/usage", self.ctx.chat_id)]
        return {"text": text, "buttons": buttons} if buttons else text


async def _usage_dots(view: _UsageView) -> str:
    # Dot 的额度算在 ChatGPT 账号上，这里查不到；顺手做一次连通性体检更有用
    import dots_runner

    profile_name = view.ctx.profile_name
    lines = ["🫧 **OpenAI Dots 连接状态**", ""]
    try:
        st = await dots_runner.run_driver_oneshot(profile_name, "status")
        lines.append(f"Dot：`{st.get('name') or '?'}`（房间 `{(st.get('room') or '?')[:12]}…`）")
        lines.append("状态：" + (f"忙（{st.get('label')}）" if st.get("busy") else "空闲"))
    except Exception as e:
        lines.append(f"❌ 连不上 Dots 页面：{e}")
    relay = "运行中" if dots_runner.relay_running(profile_name) else "没在跑"
    lines.append(f"回复转发器：{relay}（豆包说的每一条都转到私聊）")
    lines.append("额度：算在 ChatGPT 账号上，cc-lark 这边查不到。")
    return "\n".join(lines)


async def _usage_codex(view: _UsageView) -> Reply:
    chat_id = view.ctx.chat_id
    model = view.model()
    lines = ["📊 **Codex 用量**", "", view.context_line(model)]
    rate_limits = await asyncio.to_thread(codex_quota.get_codex_rate_limits)
    bar_lines = codex_quota.codex_usage_bar_lines(rate_limits)
    if bar_lines:
        suffix = "（最近任务上报）" if rate_limits.get("_source") == "reported" else ""
        lines.append("")
        lines.append(f"**Codex 配额{suffix}**")
        lines.extend(bar_lines)
    else:
        lines.append("Codex 配额: `实时获取失败，请稍后重试`")
    codex_rows: list[dict] = []
    try:
        from codex_account_switcher import SHARED_NOTE, list_accounts_summary, mask_email

        codex_rows = await asyncio.to_thread(list_accounts_summary)
        active_row = next((r for r in codex_rows if r.get("active")), None)
        if active_row:
            lines.append("")
            lines.append(f"账号：`{active_row['name']}`（{mask_email(active_row['email'])}）· {SHARED_NOTE}")
    except Exception:
        codex_rows = []
    lines.append("")
    lines.append("Runner: `codex`")
    lines.append(f"模型: `{model}`")
    buttons = codex_accounts.codex_switch_buttons(chat_id, for_usage=True, rows=codex_rows) if chat_id else []
    if any(b["value"].get("action") == "switch_usage" for b in buttons):
        lines.append("👇 点按钮切 codex 账号（只影响新任务）")
    return view.reply(lines, buttons)


# 查不到额度的后端：只报上下文 / runner / 模型
_CONTEXT_ONLY_USAGE_TITLES = {
    "opencode": "📈 **opencode 用量**",
    "grok": "📈 **Grok CLI 用量**",
    "mimo": "📈 **MiMo Code 用量**",
    "maka": "📈 **Apache Maka 用量**",
}


async def _usage_context_only(view: _UsageView) -> Reply:
    model = view.model()
    lines = [_CONTEXT_ONLY_USAGE_TITLES[view.runner]]
    ctx_line = view.context_line(model)
    if ctx_line:
        lines.append(ctx_line)
    lines.append(f"Runner: `{view.runner}`")
    lines.append(f"模型: `{model}`")
    return view.reply(lines)


def _qoder_plan_lines(profile) -> list[str]:
    """Qoder 套餐额度（交互式 /usage 面板里那几行）；读不到就给一句原因。"""
    from qoder_runner import fetch_qoder_plan_usage

    try:
        u = fetch_qoder_plan_usage(
            getattr(profile, "qoder_bin", "") or None,
            getattr(profile, "qoder_config_dir", "") or None,
            getattr(profile, "qoder_api_key", "") or None,
        )
    except Exception as e:
        return [f"**订阅额度**：读取失败（{type(e).__name__}: {str(e)[:120]}）"]
    head = "**订阅额度**"
    if u.get("plan"):
        head += f" — {u['plan']}"
        if u.get("expires"):
            head += f"（{u['expires']} 到期）"
    lines = [head]
    for key, label in (("plan_credits", "套餐 credits"), ("addon_credits", "加购 credits")):
        used_total = u.get(key)
        if not used_total:
            continue
        used, total = used_total
        if total <= 0:
            lines.append(f"{label}：已用 {used:g}（无额度）")
            continue
        left = max(total - used, 0)
        lines.append(f"{label} 剩余 {quota_format.fmt_pct_bar(left / total)}")
        lines.append(f"已用 {used:g} / {total:g}，剩 {left:g}")
    org = u.get("org_package")
    if org and org.upper() != "N/A":
        lines.append(f"组织资源包：{org}")
    return lines


async def _usage_qoder(view: _UsageView) -> Reply:
    from qoder_runner import format_credits_suffix

    model = view.model()
    lines = ["📈 **Qoder CLI 用量**"]
    ctx_line = view.context_line(model)
    if ctx_line:
        lines.append(ctx_line)
    credits = format_credits_suffix(view.last_usage)
    if credits:
        lines.append(f"上一轮 credits: {credits}")
    lines.append("Runner: `qoder`")
    lines.append(f"模型: `{model}`")
    lines.append("")
    lines.extend(await asyncio.to_thread(_qoder_plan_lines, view.ctx.profile))
    return view.reply(lines)


def _kiro_plan_lines(profile) -> list[str]:
    """Kiro 套餐额度（交互式 /usage 面板）；读不到就给一句原因。"""
    from kiro_runner import fetch_kiro_plan_usage

    try:
        u = fetch_kiro_plan_usage(getattr(profile, "kiro_bin", "") or None)
    except Exception as e:
        return [f"**订阅额度**：读取失败（{type(e).__name__}: {str(e)[:120]}）"]
    head = "**订阅额度**"
    if u.get("plan"):
        head += f" — {u['plan']}"
    if u.get("resets"):
        head += f"（{u['resets']} 重置）"
    lines = [head]
    used, total = u["plan_credits"]
    if total > 0:
        left = max(total - used, 0)
        lines.append(f"套餐 credits 剩余 {quota_format.fmt_pct_bar(left / total)}")
        lines.append(f"已用 {used:g} / {total:g}，剩 {left:g}")
    else:
        lines.append(f"套餐 credits：已用 {used:g}（无额度）")
    if u.get("overage"):
        lines.append(f"超额：{u['overage']}")
    return lines


async def _usage_kiro(view: _UsageView) -> Reply:
    model = view.model()
    lines = ["📈 **Kiro CLI 用量**"]
    ctx_line = view.context_line(model)
    if ctx_line:
        lines.append(ctx_line)
    turn = view.last_usage.get("_turn_credits")
    if isinstance(turn, (int, float)):
        lines.append(f"上一轮 credits: {turn:.2f}")
    lines.append("Runner: `kiro`")
    lines.append(f"模型: `{model}`")
    lines.append("")
    lines.extend(await asyncio.to_thread(_kiro_plan_lines, view.ctx.profile))
    return view.reply(lines)


async def _usage_pi(view: _UsageView) -> Reply:
    from pi_runner import format_cost, is_local_model, resolve_model, session_cost

    model = resolve_model(view.model(), view.ctx.profile_name)
    lines = ["📈 **pi 用量**"]
    ctx_line = view.context_line(model)
    if ctx_line:
        lines.append(ctx_line)
    # PI_LOCAL_* 也接收费的兼容服务，不能凭注册路径判断是否免费。
    turn = view.last_usage.get("_turn_cost_usd")
    total = await asyncio.to_thread(session_cost, view.cur.get("session_id"))
    if isinstance(turn, (int, float)) and turn > 0:
        lines.append(f"上一轮估算：{format_cost(turn)}")
    if isinstance(total, (int, float)) and total > 0:
        lines.append(f"本会话累计估算：{format_cost(total)}")
    lines.append("Runner: `pi`")
    lines.append(f"模型: `{model}`")
    if is_local_model(model):
        lines.append("费用按 Pi 记录的价目估算。未记录费用不代表免费。")
    else:
        lines.append("走本机的 Gemini API key 计费；Gemini 4 价格是估算。")
    return view.reply(lines)


async def _agy_usage_title(agy_home: str, api_key_provider: str) -> str:
    """标题里带上这个 bot 实际在用的 Google 号。"""
    if agy_home:
        # 这个 bot 有自己的 Google 登录：账号和额度都只看它的 HOME
        acct_name, acct_email = "", await asyncio.to_thread(agy_quota.agy_oauth_email, agy_home)
    else:
        acct_name, acct_email = await asyncio.to_thread(agy_accounts.agy_current_account)
        if not (acct_name or acct_email) and not api_key_provider:
            # Linux 没有 keychain，OAuth 登录态在 ~/.gemini 的凭证文件里
            acct_email = await asyncio.to_thread(agy_quota.agy_oauth_email)
    who = acct_name or acct_email
    return "📈 **Antigravity CLI 用量**" + (f" — 当前 `{who}`" if who else "")


async def _usage_agy(view: _UsageView) -> Reply:
    chat_id, profile = view.ctx.chat_id, view.ctx.profile
    model = view.model()
    agy_home = agy_quota.agy_profile_home(profile)
    api_key_provider = agy_quota.agy_api_key_provider(profile)
    lines = [await _agy_usage_title(agy_home, api_key_provider)]
    ctx_line = view.context_line(model)
    if ctx_line:
        lines.append(ctx_line)
    lines.append("")
    if api_key_provider:
        # API key 按量计费，没有订阅额度；别去查本机 OAuth 那个号的额度
        lines.append(
            f"订阅额度: `无——这个 bot 的 agy 走 API key（AGY_MODEL_PROVIDER={api_key_provider}），"
            "按量计费、没有额度概念`"
        )
    else:
        bar_lines = agy_quota.agy_usage_bar_lines(await asyncio.to_thread(agy_quota.fetch_agy_quota, profile))
        if bar_lines:
            lines.append("**订阅额度**")
            lines.extend(bar_lines)
        else:
            lines.append("订阅额度: `拿不到——agy 没登录，或 /usage 查询失败`")
    lines.append("")
    lines.append("Runner: `agy`")
    lines.append(f"模型: `{model}`")
    # 底部账号切换按钮：点击即切本机全局 agy 凭证并原地重渲染 /usage。
    # bot 用自己的 agy_home 时只留刷新按钮，因为全局那份不是它在用的号。
    buttons = agy_accounts.agy_switch_buttons(chat_id, for_usage=True, include_accounts=not agy_home) if chat_id else []
    if any(b.get("value", {}).get("action") == "switch_usage" for b in buttons):
        lines.append("")
        lines.append("👇 点账号按钮切换 Antigravity 账号 · 🔄 刷新用量：")
    return view.reply(lines, buttons)


_USAGE_PAGES = {
    "dots": _usage_dots,
    "codex": _usage_codex,
    "qoder": _usage_qoder,
    "kiro": _usage_kiro,
    "pi": _usage_pi,
    "agy": _usage_agy,
    **dict.fromkeys(_CONTEXT_ONLY_USAGE_TITLES, _usage_context_only),
}


@command("usage", help="`/usage` — 查看当前 runner 的上下文/用量信息", lock_free=LockFree.ALWAYS)
async def handle_usage(ctx: CommandContext) -> Reply:
    cur = await ctx.store.get_current_raw(ctx.user_id, ctx.chat_id)
    runner = ctx.runner_or_default(cur.get("runner"))
    page = _USAGE_PAGES.get(runner)
    if page is not None:
        return await page(_UsageView(ctx=ctx, runner=runner, cur=cur))
    # 走线程：get_usage 内部 probe_all() 会给**每个账户**发一次真实 API 请求
    # （单次就有 10s 超时）。留在事件循环里跑 = 这段时间全 profile 的卡片推送、
    # 流式刷新、WS 回调集体冻住，正是「/usage 一点整个 bot 就卡住」的根因。
    return await asyncio.to_thread(claude_usage.get_usage, ctx.chat_id)
