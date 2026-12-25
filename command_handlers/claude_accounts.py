"""Claude 账号：/accounts 全景、/switch 选择卡和切换（账户池 / env token 池）。"""

from command_handlers import card_buttons


def get_accounts() -> str:
    """渲染 /accounts 命令——展示所有保存账户的 5h/7d 用量、score、可用性。"""
    try:
        from account_switcher import AccountSwitcher, current_account_name, probe_all
    except Exception as e:
        return f"❌ account_switcher 加载失败：{e}"
    try:
        from account_switcher import active_env_token_name, env_token_names, probe_env_tokens

        if env_token_names():
            accounts, current = probe_env_tokens(), active_env_token_name()
        else:
            accounts, current = probe_all(), current_account_name()
    except Exception as e:
        return f"❌ 探测账户失败：{e}"
    sw = AccountSwitcher()  # 无 send_fn、纯渲染
    return sw.render_matrix(accounts, current)


def _claude_switch_rows() -> tuple[list[dict], bool]:
    """切换按钮的数据源 → (rows, token_mode)。每行至少有 name / active。

    登记了 env token 池时切的是 token（账户池被 env 钉死、切了也不生效）；
    否则是 ~/.claude/accounts 里的 saved 账户。"""
    from account_switcher import env_token_names, list_accounts_summary, list_env_tokens

    if env_token_names():
        return list_env_tokens(), True
    return list_accounts_summary(), False


# token 池分两档（account_switcher.TIER_*）：Fable 档的切换目标写成 `fable:<名>`
# （token 名不许带冒号，不会撞名）。`/switch fable:温泉`、`/switch fable 温泉`、
# `/all switch fable:温泉`、/usage 按钮的 name 都用这个写法；不带前缀的是 Opus 等那档。
FABLE_SWITCH_PREFIX = "fable:"


TOKEN_TIER_USES = {"main": "Opus 等用", "fable": "Fable 用"}


TOKEN_TIER_GROUPS = {t: f"**{u}哪个号**" for t, u in TOKEN_TIER_USES.items()}


def _parse_switch_target(raw: str) -> tuple[str, str]:
    """切号目标 → (档位, 名字)：`fable:温泉` / `fable 温泉` → ("fable", "温泉")，
    其余 → ("main", 原样)。"""
    text = (raw or "").strip()
    low = text.lower()
    if low.startswith(FABLE_SWITCH_PREFIX):
        return "fable", text[len(FABLE_SWITCH_PREFIX) :].strip()
    head, _, rest = text.partition(" ")
    if head.lower() == "fable" and rest.strip():
        return "fable", rest.strip()
    return "main", text


def switch_target_label(raw: str) -> str:
    """toast 上的人话：`fable:温泉` → `温泉（Fable 用）`。"""
    tier, name = _parse_switch_target(raw)
    return f"{name}（Fable 用）" if tier == "fable" else name


def account_switch_buttons(chat_id: str, *, for_usage: bool = False) -> list[dict]:
    """账户切换按钮列表——`/switch` 无参选择卡与 `/usage` 底部复用同一份。

    active 账户前缀 `●`。读取失败或没有保存账户时返回空列表（调用方自行降级）。
    登记了 token 池（>1 个）时按钮分两排（带 `group` 小标题）：「Opus 等用哪个号」
    「Fable 用哪个号」，Fable 那排的目标名写成 `fable:<名>`（见 _parse_switch_target）。

    for_usage=False（`/switch` 选择卡）：点击发 `/switch <名称>`，把当前卡片刷成
    切换结果文本。
    for_usage=True（`/usage` 底部）：
    - 仅当保存了 >1 个账户时，才展示各账户的切换按钮（点击走 `switch_usage` 动作原地重渲染）；
    - 若只有 1 个账户或没有保存账户，不展示无意义的切换按钮；
    - 只要 for_usage=True 且有 chat_id，末尾必带「🔄 刷新」按钮，点击原地重跑 `/usage`。
    """
    try:
        rows, token_mode = _claude_switch_rows()
    except Exception:
        rows, token_mode = [], False
    # (档位前缀, ● 看哪个字段, 小标题)；不是 token 池就只有一排、不带小标题
    tiers = [("", "active", None)]
    if token_mode and len(rows) > 1:
        tiers = [
            ("", "active", TOKEN_TIER_GROUPS["main"]),
            (FABLE_SWITCH_PREFIX, "fable_active", TOKEN_TIER_GROUPS["fable"]),
        ]

    def _btn(row: dict, prefix: str, flag: str, group: str | None, value: dict) -> dict:
        b = {"text": ("● " if row.get(flag) else "") + row["name"], "value": value}
        if group:
            b["group"] = group
        return b

    buttons: list[dict] = []
    if for_usage:
        if len(rows) > 1:
            for prefix, flag, group in tiers:
                for row in rows:
                    value = {"action": "switch_usage", "name": prefix + row["name"], "cid": chat_id}
                    buttons.append(_btn(row, prefix, flag, group, value))
        if chat_id:
            buttons.append(card_buttons.run_cmd_button("🔄 刷新", "/usage", chat_id))
        return buttons

    for prefix, flag, group in tiers:
        for row in rows:
            value = {"action": "run_cmd", "cmd": f"/switch {prefix}{row['name']}", "cid": chat_id}
            buttons.append(_btn(row, prefix, flag, group, value))
    return buttons


def get_account_switch_picker(chat_id: str) -> dict | str:
    """构建 `/switch` 无参数时的账户选择卡片，不发 quota 探测请求。"""
    try:
        rows, token_mode = _claude_switch_rows()
    except Exception as e:
        return f"❌ 读取 Claude Code 账户失败：{e}"
    if not rows:
        return "❌ 没有已保存的 Claude Code 账户。请先在本机运行 `claude-switch save <名称>`。"

    current = next((row["name"] for row in rows if row.get("active")), None)
    if token_mode:
        fable = next((row["name"] for row in rows if row.get("fable_active")), current)
        cur_line = (
            f"当前 token：`{current}`" if fable == current else f"当前 token：Opus 等用 `{current}`，Fable 用 `{fable}`"
        )
        return {
            "text": (
                "👤 **切换 Claude token**\n"
                f"{cur_line}\n"
                "新启动的任务立即用选中的 token；不改变当前 chat 的 runner / model。"
            ),
            "buttons": account_switch_buttons(chat_id),
        }
    current_line = f"当前账户：`{current}`" if current else "当前账户：`未识别`"
    return {
        "text": (
            "👤 **切换 Claude Code 账户**\n"
            f"{current_line}\n"
            "该操作只切换本机全局 Claude Code 凭证，不改变当前 chat 的 runner / model。"
        ),
        "buttons": account_switch_buttons(chat_id),
    }


def switch_claude_account(name: str) -> str:
    """同步执行一次显式 Claude Code 账户切换，供 asyncio.to_thread 调用。

    token 池模式下 `fable:<名>` / `fable <名>` 只切 Fable 那档，其余只切 Opus 等那档。"""
    tier, name = _parse_switch_target(name)
    try:
        from account_switcher import env_token_names, switch_env_token

        if env_token_names():
            ok, detail = switch_env_token(name, tier)
            if not ok:
                return f"❌ 切换 token 失败：{detail}"
            who = TOKEN_TIER_USES[tier]
            if detail == "already":
                return f"✅ 当前已经是 token `{name}`（{who}它）。"
            return (
                f"✅ 已切换到 token `{name}`（{who}它）。\n新启动的 Claude Code 任务会使用它；正在运行的任务不受影响。"
            )
    except Exception as e:
        return f"❌ 切换 token 失败：{e}"
    if tier == "fable":
        return "❌ 只有登记了 token 池（`token-add`）才能给 Fable 单独选号。"
    try:
        from account_switcher import list_account_files, manual_switch_hold_seconds, switch_account_manually

        ok, detail = switch_account_manually(name)
    except Exception as e:
        return f"❌ Claude Code 账户切换失败：{e}"

    try:
        available = list_account_files()
    except Exception:
        available = []
    available_line = "、".join(f"`{item}`" for item in available) or "（无）"
    if not ok:
        return f"❌ Claude Code 账户切换失败：{detail}\n可用账户：{available_line}"

    if detail.startswith("already using "):
        headline = f"✅ 当前已经是 Claude Code 账户 `{name}`。"
    else:
        headline = f"✅ Claude Code 账户已切换为 `{name}`。"
    lines = [
        headline,
        "新启动的 Claude Code 任务会使用该账户；正在运行的任务不受影响。",
        "当前 chat 的 runner / model 保持不变。",
    ]
    hold_sec = manual_switch_hold_seconds()
    if hold_sec:
        minutes = max(1, hold_sec // 60)
        lines.append(f"自动切换将在约 {minutes} 分钟的手动保护期后恢复判断。")
    if "identity missing" in detail:
        lines.append("⚠️ 该账户缺少 identity 快照，Claude Code 可能要求重新登录。")
    return "\n".join(lines)
