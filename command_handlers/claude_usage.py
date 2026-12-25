"""Claude 额度：拉用量 headers，渲染 /usage（账户池和 env token 池两种视图）。"""

import json
import os
from datetime import datetime

from command_handlers import card_buttons, claude_accounts, quota_format


def fetch_quota_headers() -> dict:
    """发轻量 API 请求拉 Claude Max 用量 headers。

    返回结构：
        {"ok": True,  "u5h": 0.31, "u7d": 0.33, "r5h": 1736900000, "r7d": ...,
         "s5h": "allowed", "s7d": "allowed"}
        {"ok": False, "error": "..."}

    quota_watcher 和 /usage / /status 都共用这一个入口。
    """
    import ssl
    import urllib.error
    import urllib.request

    # 凭证读取由 account_switcher 按平台分流（macOS keychain / Linux
    # ~/.claude/.credentials.json），不再限定 macOS。
    try:
        from account_switcher import (
            _read_keychain_blob,
            credentials_store_label,
            ensure_keychain_intact,
            pinned_env_credential,
        )

        # 凭证被 env 钉死时 claude CLI 只认 env 那份 token，额度也必须按它探——
        # 否则 /usage、quota 预检都在探 credentials.json 里名义上的号（2026-09-28
        # 财务机实测：账户池清空后 /usage 报 credentials.json 403，实际 env token 正常）
        pin_key, token = pinned_env_credential()
        if pin_key:
            token_src = f"env `{pin_key}`"
        else:
            ensure_keychain_intact()  # /restart 周期里凭证被写丢时自愈
            # 统一走 account_switcher 的读取（macOS 上优先 -a <用户名>）：keychain 可能
            # 残留同 service 名的历史死条目，无 -a 读取会长期命中过期 token → 永远 401
            blob = _read_keychain_blob()
            if not blob:
                return {
                    "ok": False,
                    "error": f"读取凭证失败：{credentials_store_label()} 里没有 Claude 凭证，"
                    f"先在本机 `claude` 登录一次",
                }
            creds = json.loads(blob)
            token = creds["claudeAiOauth"]["accessToken"]
            token_src = credentials_store_label()
    except Exception as e:
        return {"ok": False, "error": f"读取凭证失败：{e}"}

    body = json.dumps(
        {"model": "claude-haiku-4-5-20251001", "max_tokens": 1, "messages": [{"role": "user", "content": "hi"}]}
    ).encode()

    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "anthropic-beta": "oauth-2025-04-20",
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    http_status = None
    try:
        from account_switcher import urlopen_with_retry

        ctx = ssl.create_default_context()
        with urlopen_with_retry(req, context=ctx, timeout=10) as resp:
            headers = dict(resp.headers)
    except urllib.error.HTTPError as e:
        # 401/403 = token 失效，明说要重登，别报成"无用量 headers"误导排障
        if e.code in (401, 403):
            return {
                "ok": False,
                "error": f"认证失败（HTTP {e.code}）：{token_src} 里的 token 已失效，请重新 `claude /login`",
            }
        http_status = e.code
        headers = dict(e.headers)
    except Exception as e:
        return {"ok": False, "error": f"获取用量失败：{e}"}

    def h(key):
        return headers.get(key) or headers.get(key.lower()) or headers.get(key.replace("-", "_"))

    def _to_float(v):
        try:
            return float(v) if v is not None else None
        except Exception:
            return None

    def _to_int(v):
        try:
            return int(v) if v is not None else None
        except Exception:
            return None

    out = {
        "ok": True,
        "u5h": _to_float(h("anthropic-ratelimit-unified-5h-utilization")),
        "u7d": _to_float(h("anthropic-ratelimit-unified-7d-utilization")),
        "r5h": _to_int(h("anthropic-ratelimit-unified-5h-reset")),
        "r7d": _to_int(h("anthropic-ratelimit-unified-7d-reset")),
        "s5h": h("anthropic-ratelimit-unified-5h-status") or "unknown",
        "s7d": h("anthropic-ratelimit-unified-7d-status") or "unknown",
    }
    if out["u5h"] is None and out["u7d"] is None:
        # 5xx / 529 = Anthropic 服务端过载/暂时不可用，这类响应本就不带用量
        # headers；别再吞成"响应中无用量 headers"误导成账户挂了。
        if http_status == 429:
            return {"ok": False, "error": "触发限流（HTTP 429），稍后重试"}
        if http_status and http_status >= 500:
            return {"ok": False, "error": f"Anthropic 服务暂时不可用（HTTP {http_status}），稍后重试"}
        return {"ok": False, "error": "响应中无用量 headers"}
    # 分模型周额度（Fable 7d 等）不在 headers 里，补一发 OAuth usage 端点
    try:
        from account_switcher import fetch_scoped_weekly_limits

        out["scoped7d"] = fetch_scoped_weekly_limits(token)
    except Exception:
        out["scoped7d"] = []
    return out


def _usage_title(account_label: str | None = None) -> str:
    title = "📊 **Claude 用量**"
    return f"{title} · 当前 `{account_label}`" if account_label else title


def _quota_line(label: str, used, status=None, reset_ts=None, countdown: bool = False) -> str:
    """一个额度一行：`剩余 **58%** · 明天 18:00 重置`，撞墙时中间多一个 ⛔。"""
    line = f"{label} **{quota_format.fmt_left_pct(used)}**"
    if status in quota_format.QUOTA_BLOCKED_STATUSES:
        line += " · ⛔ 已撞墙"
    if reset_ts:
        line += f" · {quota_format.fmt_reset(reset_ts, countdown)}"
    return line


def _usage_single_account_lines(data: dict, account_label: str | None = None, countdown: bool = False) -> list[str]:
    """当前账户的额度（共用片段）：周额度一行；还有 5 小时限额的号多一行；分模型周额度
    （Fable）各一行，重置时刻和周额度显示出来一样就不重复写。"""
    r7d = data.get("r7d")
    lines = [_usage_title(account_label), "", _quota_line("剩余", data.get("u7d"), data.get("s7d"), r7d, countdown)]
    if data.get("u5h") is not None or data.get("r5h") is not None:
        lines.append(_quota_line("5 小时剩余", data.get("u5h"), data.get("s5h"), data.get("r5h"), countdown))
    for sc in data.get("scoped7d") or []:
        if sc.get("u") is None:
            continue
        r = sc.get("r")
        if r and r7d and quota_format.fmt_reset_when(r) == quota_format.fmt_reset_when(r7d):
            r = None
        lines.append(_quota_line(f"{sc.get('name') or '?'} 剩余", sc["u"], sc.get("sev"), r, countdown))
    return lines


def _usage_other_line(a, tail: str = "", countdown: bool = False) -> str:
    """/usage 里其他账户 / token 的一行：能不能切 + 周额度剩余和它的重置时刻。
    还有 5 小时限额的多一段，后面跟 5 小时窗口自己的重置时刻；分模型周额度（Fable）
    探到了就写，重置时刻和周额度显示出来一样就不重复写。

    每个额度的 ⛔ 和重置时刻都紧跟在它自己后面：2026-12-06 以前整行只有一个重置
    时刻（周额度的），5 小时撞墙的号看着像要等到周额度重置才解除。
    Fable 以前只在比周额度还紧时才写，12-19 起 token 池分了 Fable 档、要挑号，
    yixin 嫌 M1/P1 看不出 Fable 剩多少，改成一直写。"""
    if a.probe_error:
        return f"`{a.name}` ⚠️ {a.probe_error}"
    parts = [f"剩 {quota_format.fmt_left_pct(a.u7d)}"]
    if a.s7d in quota_format.QUOTA_BLOCKED_STATUSES:
        parts.append("⛔ 已撞墙")
    if a.r7d:
        parts.append(quota_format.fmt_reset(a.r7d, countdown))
    if a.u5h is not None:
        parts.append(f"5 小时剩 {quota_format.fmt_left_pct(a.u5h)}")
        if a.s5h in quota_format.QUOTA_BLOCKED_STATUSES:
            parts.append("⛔ 已撞墙")
        if a.r5h:
            parts.append(quota_format.fmt_reset(a.r5h, countdown))
    elif a.s5h in quota_format.QUOTA_BLOCKED_STATUSES and a.s7d not in quota_format.QUOTA_BLOCKED_STATUSES:
        parts.append("⛔ 已撞墙")  # 5 小时撞墙但没回用量：没有那一段可挂，照旧标一次
    r7d_when = quota_format.fmt_reset_when(a.r7d) if a.r7d else None
    for sc in getattr(a, "scoped7d", None) or []:
        if sc.get("u") is None:
            continue
        parts.append(f"{sc.get('name') or '?'} 剩 {quota_format.fmt_left_pct(sc['u'])}")
        if sc.get("sev") in quota_format.QUOTA_BLOCKED_STATUSES:
            parts.append("⛔ 已撞墙")
        r = sc.get("r")
        if r and quota_format.fmt_reset_when(r) != r7d_when:
            parts.append(quota_format.fmt_reset(r, countdown))
    mark = "✅" if a.usable else "❌"
    return f"`{a.name}` {mark} " + " · ".join(parts) + tail


def _usage_chart(accounts, current: str | None) -> list[dict] | None:
    """/usage 的柱状图：每个账户 / token 的周额度、5 小时额度还剩多少（%）。

    返回 [图, 图例那行字]。Lark 手机端不画 VChart 的 title / legends（12-03 截图），
    两种颜色各代表什么只能自己写一行；图的配色钉死，和那行字的颜色对上。
    """
    import card_ui

    values = []
    for a in accounts:
        if getattr(a, "probe_error", None) or getattr(a, "u7d", None) is None:
            continue
        name = ("● " if a.name == current else "") + a.name
        values.append({"acct": name, "kind": "周额度剩余", "left": round(max(0.0, 1 - a.u7d) * 100)})
        if getattr(a, "u5h", None) is not None:
            values.append({"acct": name, "kind": "5 小时剩余", "left": round(max(0.0, 1 - a.u5h) * 100)})
    if not values:
        return None
    has_5h = any(v["kind"] == "5 小时剩余" for v in values)
    legend = "<font color='blue'>■</font> 周额度还剩（%）" + (
        "　<font color='wathet'>■</font> 5 小时额度还剩（%）" if has_5h else ""
    )
    return [
        card_ui.chart(
            {
                "type": "bar",
                "data": {"values": values},
                "xField": ["acct", "kind"],
                "yField": "left",
                "seriesField": "kind",
                "color": ["#3370FF", "#7DC3F7"],
                "axes": [{"orient": "left", "min": 0, "max": 100}],
                "label": {"visible": True},
                "legends": {"visible": True, "orient": "bottom"},
            },
            aspect_ratio="16:9" if len(values) > 4 else "2:1",
        ),
        {"tag": "markdown", "text_size": "notation", "content": legend},
    ]


def _account_usage_data(acc) -> dict:
    """Account → _usage_single_account_lines 吃的 dict。"""
    return {
        "u5h": acc.u5h,
        "u7d": acc.u7d,
        "r5h": acc.r5h,
        "r7d": acc.r7d,
        "s5h": acc.s5h,
        "s7d": acc.s7d,
        "scoped7d": getattr(acc, "scoped7d", None) or [],
    }


def _get_env_token_usage(chat_id: str | None = None, compact: bool = False) -> "str | dict":
    """登记了 env token 池时的 /usage：顶部是正在用的 token，下面每个其他 token 一行，
    底部切换按钮分两排：Opus 等用哪个号、Fable 用哪个号（token 池分档，见
    account_switcher.TIER_*）。两档选的是同一个号时顶部和以前一样一块；不是同一个时
    顶部按档各一块（「Opus 等用 `P1`」「Fable 用 `温泉`」），下面列剩下的号。

    compact=True 是 /all 用的精简版（用户 2026-11-04 定的样式）：标题不带 token 名
    （按钮上有 ●），重置时刻后面跟倒计时，不写「其他 token」小标题和自动切换那行。"""
    from account_switcher import (
        TIER_FABLE,
        TIER_MAIN,
        active_env_token_name,
        evaluate,
        probe_env_tokens,
        switch_on_limit_enabled,
    )

    active = active_env_token_name(TIER_MAIN)
    fable = active_env_token_name(TIER_FABLE)
    accounts = probe_env_tokens()
    for a in accounts.values():
        evaluate(a, active)

    def _block(name: str, label: str | None) -> list[str]:
        acc = accounts.get(name)
        if acc is not None and not acc.probe_error and acc.u7d is not None:
            return _usage_single_account_lines(_account_usage_data(acc), account_label=label, countdown=compact)
        err = (acc.probe_error if acc is not None else None) or "未知"
        return [_usage_title(label), "", f"⚠️ 用量获取失败：{err}"]

    lines: list[str] = []
    if fable == active:
        lines.extend(_block(active, None if compact else active))
    else:
        lines.append(_usage_title())
        for tier, name in ((TIER_MAIN, active), (TIER_FABLE, fable)):
            lines += ["", f"**{claude_accounts.TOKEN_TIER_USES[tier]} `{name}`**"]
            lines.extend(_block(name, None)[2:])  # 去掉每块自己的标题和空行

    others = [a for a in accounts.values() if a.name not in (active, fable)]
    if others:
        lines.append("")
        if not compact:
            lines.append("**其他 token**")
        lines.extend(_usage_other_line(a, countdown=compact) for a in others)
    if len(accounts) > 1:
        lines.append("")
        if not compact:
            lines.append(
                "撞墙自动切换：✅ 已开（只切撞墙那一档）"
                if switch_on_limit_enabled()
                else "撞墙自动切换：⏸ 已关（`.env` 里 `ACCOUNT_SWITCH_ON_LIMIT=0`）"
            )

    buttons = claude_accounts.account_switch_buttons(chat_id, for_usage=True) if chat_id else []
    if not buttons:
        return "\n".join(lines).rstrip()
    switch = [b for b in buttons if b.get("value", {}).get("action") == "switch_usage"]
    if switch and not any(b.get("group") for b in switch):
        lines.append("👇 点按钮切 token" if compact else "👇 点按钮切 token（只影响新任务）")
    elif switch and not compact:
        lines.append("👇 点下面的按钮给两档各选一个号（只影响新任务）")
    reply = {"text": "\n".join(lines).rstrip(), "buttons": buttons}
    if not compact and len(accounts) > 1:
        chart = _usage_chart(accounts.values(), active)
        if chart:
            reply["trail"] = chart  # 正文下面、按钮上面
    return reply


def get_usage(chat_id: str | None = None, compact: bool = False) -> "str | dict":
    """渲染 /usage 命令的完整输出。

    保存了多个账户时：顶部是当前 active 账户的额度（一个额度一行，写剩余），下方
    每个其他账户一行（能不能切 / 剩余 / 重置），再显示自动切换开关，最后
    附上账户切换按钮（与 `/switch` 同款）——传入 chat_id 时才带按钮，返回
    `{"text", "buttons"}` dict；否则（或没保存账户）返回纯文本。

    登记了 env token 池（account_switcher.ENV_TOKENS_FILE）时整页换成 token 视图。
    """
    try:
        from account_switcher import env_token_names

        if env_token_names():
            return _get_env_token_usage(chat_id, compact=compact)
    except Exception:
        pass
    accounts: dict = {}
    current: str | None = None
    try:
        from account_switcher import current_account_name, evaluate, probe_all

        accounts = probe_all()
        current = current_account_name()
        for a in accounts.values():
            evaluate(a, current)
    except Exception:
        accounts = {}
        current = None

    # 没保存账户 → 老路径
    if not accounts:
        data = fetch_quota_headers()
        if not data.get("ok"):
            err_text = f"❌ {data.get('error', '获取用量失败')}"
            if chat_id:
                return {"text": err_text, "buttons": [card_buttons.run_cmd_button("🔄 刷新", "/usage", chat_id)]}
            return err_text
        try:
            from account_switcher import pinned_env_credential

            pinned = bool(pinned_env_credential()[0])
        except Exception:
            pinned = False
        lines = _usage_single_account_lines(data, account_label=("env-token（钉死）" if pinned else None))
        if chat_id:
            return {"text": "\n".join(lines), "buttons": [card_buttons.run_cmd_button("🔄 刷新", "/usage", chat_id)]}
        return "\n".join(lines)

    # 凭证被 env 钉死时，credentials.json 的活跃 slot 只是个名义值 —— 真正在跑的是
    # env 那份 token。顶部必须按它展示，否则账户名和额度全是错的（2026-09-14 实测：
    # 卡片说在跑 info，实际一直是 env token 的 reg 席位）。
    pin_key = ""
    pinned_acc = None
    try:
        from account_switcher import pinned_env_credential, probe_pinned_env_credential

        pin_key, _ = pinned_env_credential()
        if pin_key:
            pinned_acc = probe_pinned_env_credential()
    except Exception:
        pin_key, pinned_acc = "", None

    # 顶部：当前 active 账户的详尽 bar
    cur = pinned_acc if pin_key else (accounts.get(current) if current else None)
    lines: list[str] = []
    if pin_key:
        lines.append(
            f"📌 凭证被 env `{pin_key}` 钉死，真正在跑的是它（不是账户池里的 "
            f"`{current or '?'}`）；下面「其他账户」切了都**不生效**，"
            "要换号得改 .env 里的 token 或注释掉该行后重启服务。"
        )
        lines.append("")
    if cur and not cur.probe_error and cur.u7d is not None:
        lines.extend(
            _usage_single_account_lines(
                _account_usage_data(cur), account_label=("env-token（钉死）" if pin_key else cur.name)
            )
        )
    else:
        # current 探测失败 / 没识别 → 直接 fetch keychain 兜底
        data = fetch_quota_headers()
        if data.get("ok"):
            label = current or "未识别"
            lines.extend(_usage_single_account_lines(data, account_label=label))
        else:
            lines.append(f"⚠️ 当前账户用量获取失败：{data.get('error', '未知')}")

    # 其他账户的一行简表（按 score 降序，可用的先排）
    others = [a for a in accounts.values() if a.name != current]
    if others:
        # usable 在前；usable 段内按 score 降序；unusable 在后按 name
        others.sort(key=lambda a: (0 if a.usable else 1, -a.score, a.name))
        lines.append("")
        lines.append("**其他账户**")
        best_other = max((a for a in others if a.usable), key=lambda a: a.score, default=None)
        cur_score = cur.score if cur else 0.0
        cur_usable = bool(cur and cur.usable)
        for a in others:
            tail = ""
            if a is best_other and cur_usable and (a.score - cur_score) >= 0.15:
                tail = "（推荐切换）"
            elif a is best_other and not cur_usable:
                tail = "（当前不可用，候选）"
            lines.append(_usage_other_line(a, tail))

    # 自动切换开关状态
    auto_on = os.getenv("ACCOUNT_AUTO_SWITCH", "0").strip().lower() in ("1", "true", "yes", "on")
    cooldown = int(os.getenv("ACCOUNT_SWITCH_COOLDOWN_SEC", "1800"))
    lines.append("")
    if auto_on:
        lines.append(f"自动切换：✅ 已启用（冷却 {cooldown // 60} min · `/accounts` 看全景）")
    else:
        lines.append("自动切换：⏸ 未启用（`.env` 设 `ACCOUNT_AUTO_SWITCH=1` 打开）")

    # 底部账户切换按钮（点击即切换本机全局 Claude Code 账户，并原地重渲染 /usage）
    buttons = claude_accounts.account_switch_buttons(chat_id, for_usage=True) if chat_id else []
    if buttons:
        if any(b.get("value", {}).get("action") == "switch_usage" for b in buttons):
            lines.append("👇 点按钮切换 Claude Code 账户")
        reply = {"text": "\n".join(lines), "buttons": buttons}
        if not compact and len(accounts) > 1:
            chart = _usage_chart(accounts.values(), current)
            if chart:
                reply["trail"] = chart  # 正文下面、按钮上面
        return reply
    return "\n".join(lines)


def get_quota_compact() -> str:
    """获取 Claude Max 5h/7d 用量的紧凑一行版本，失败返回空串。"""
    data = fetch_quota_headers()
    if not data.get("ok"):
        return ""
    parts = []
    if data["u5h"] is not None:
        parts.append(f"5h {data['u5h'] * 100:.1f}%")
    if data["u7d"] is not None:
        parts.append(f"7d {data['u7d'] * 100:.1f}%")
    tail = ""
    if data["r5h"]:
        try:
            dt = datetime.fromtimestamp(data["r5h"])
            diff = dt - datetime.now()
            h_ = int(diff.total_seconds() // 3600)
            m_ = int((diff.total_seconds() % 3600) // 60)
            tail = f"（5h 重置 {h_}h{m_}m 后）"
        except Exception:
            pass
    return f"Claude 配额: `{' · '.join(parts)}` {tail}".strip()
