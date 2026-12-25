"""agy（Antigravity）账号切换：与 Claude 那套同形，但底层只有 keychain 一份态。"""

from command_handlers import account_admin, card_buttons

# `/switch` 在 agy runner 下的保留子命令（不能当账号名用）：存成这些名字的快照切不过去，
# `/switch list` 只会列账号。和 handle_agy_switch 认的子命令一致。
_AGY_SWITCH_SUBCMDS = {"save", "logout", "remove", "rm", "list", "ls"}


def agy_switch_buttons(chat_id: str, *, for_usage: bool = False, include_accounts: bool = True) -> list[dict]:
    """agy 账号切换按钮——`/accounts`、`/switch` 选择卡、`/usage` 底部共用。

    active 账号前缀 `●`。与 Claude 版 `account_switch_buttons` 同语义：

    for_usage=False：点击发 `/switch <名称>`，整张卡换成切换结果文本。
    for_usage=True（`/usage` 底部）：
    - 仅当保存了 >1 个账号时才给切换按钮（点击走 `switch_usage` 动作原地重渲染）；
    - 只要有 chat_id，末尾必带「🔄 刷新」按钮。
    include_accounts=False：不列账号按钮。profile 用自己的 agy_home 时就这样，
    因为切号按钮切的是本机全局那份登录，跟这个 bot 用的号无关。
    """
    rows: list[dict] = []
    if include_accounts:
        try:
            from agy_account_switcher import list_accounts_summary

            rows = list_accounts_summary()
        except Exception:
            rows = []
    buttons: list[dict] = []
    if for_usage:
        if len(rows) > 1:
            for row in rows:
                text = ("● " if row.get("active") else "") + row["name"]
                buttons.append({"text": text, "value": {"action": "switch_usage", "name": row["name"], "cid": chat_id}})
        if chat_id:
            buttons.append(card_buttons.run_cmd_button("🔄 刷新", "/usage", chat_id))
        return buttons

    for row in rows:
        text = ("● " if row.get("active") else "") + row["name"]
        buttons.append(card_buttons.run_cmd_button(text, f"/switch {row['name']}", chat_id))
    return buttons


def agy_current_account() -> tuple[str, str]:
    """当前 agy 账号 (快照名, email)。读不到就回 ("", "")——调用方按需降级。"""
    try:
        from agy_account_switcher import current_account_name, current_email

        return (current_account_name() or "", current_email() or "")
    except Exception:
        return ("", "")


def get_agy_accounts(chat_id: str) -> dict | str:
    """渲染 agy 版 `/accounts`：当前账号 + token 到期 + 已存账号列表 + 切换按钮。"""
    try:
        from agy_account_switcher import render_accounts_text

        text = render_accounts_text()
    except Exception as e:
        return f"❌ agy_account_switcher 加载失败：{e}"
    buttons = agy_switch_buttons(chat_id) if chat_id else []
    return {"text": text, "buttons": buttons} if buttons else text


def _get_agy_switch_picker(chat_id: str) -> dict | str:
    """`/switch` 无参数（agy runner）时的账号选择卡。"""
    try:
        from agy_account_switcher import current_email, list_accounts_summary

        rows = list_accounts_summary()
        cur_email = current_email()
    except Exception as e:
        return f"❌ 读取 agy 账号失败：{e}"
    if not rows:
        return (
            "❌ 还没有保存任何 agy 账号。\n"
            f"当前 keychain 里的是：`{cur_email or '（无）'}`\n"
            "发 `/switch save <名字>` 先把它存下来，再去 `agy` 里登另一个号并同样保存。"
        )
    current = next((row["name"] for row in rows if row.get("active")), None)
    current_line = (
        f"当前账号：`{current}`（{cur_email}）" if current else f"当前账号：`未保存`（{cur_email or '无凭证'}）"
    )
    return {
        "text": (
            "👤 **切换 agy（Antigravity）账号**\n"
            f"{current_line}\n"
            "切换只改本机全局 agy 凭证（终端里的 `agy` 和 bot 共用同一份），"
            "不改当前 chat 的 runner / model。"
        ),
        "buttons": agy_switch_buttons(chat_id),
    }


def switch_agy_account(name: str) -> str:
    """执行一次 agy 账号切换。"""
    try:
        from agy_account_switcher import list_account_files, use_account

        ok, detail = use_account(name)
    except Exception as e:
        return f"❌ agy 账号切换失败：{e}"
    if not ok:
        available = "、".join(f"`{n}`" for n in list_account_files()) or "（无）"
        return f"❌ agy 账号切换失败：{detail}\n可用账号：{available}"
    if detail.startswith("already using"):
        return f"✅ 当前已经是 agy 账号 `{name}`。"
    return (
        f"✅ agy 账号已切换：{detail}\n"
        "新启动的 agy 任务会用该账号；正在运行的任务不受影响。\n"
        "发 `/usage` 可以看这个号的额度。"
    )


def _save_agy_account(args: str) -> str:
    """`/switch save [名字] [--force]`——把当前 keychain 里的 agy 号存成快照。"""
    parts = args.split()
    force = "--force" in parts
    names = [p for p in parts if not p.startswith("--")]
    if names and names[0].lower() in _AGY_SWITCH_SUBCMDS:
        return f"❌ `{names[0]}` 是保留字，换个名字"
    try:
        from agy_account_switcher import save_current_account

        ok, detail = save_current_account(names[0] if names else None, guard_email=not force)
    except Exception as e:
        return f"❌ 保存 agy 账号失败：{e}"
    if not ok:
        return f"❌ 保存 agy 账号失败：{detail}"
    return f"✅ 已保存 agy 账号：{detail}\n之后 `/switch <名字>` 即可切回来。"


def _remove_agy_account(name: str) -> str:
    try:
        from agy_account_switcher import remove_account

        ok, detail = remove_account(name)
    except Exception as e:
        return f"❌ 删除 agy 账号失败：{e}"
    return ("✅ " if ok else "❌ ") + detail


def _logout_agy_account(args: str) -> str:
    """`/switch logout [--force]`——清空 keychain，好让 agy 下次启动重新登号。"""
    force = "--force" in args.split()
    try:
        from agy_account_switcher import logout

        ok, detail = logout(require_saved=not force)
    except Exception as e:
        return f"❌ agy 登出失败：{e}"
    if not ok:
        return f"❌ agy 登出失败：{detail}"
    return f"✅ {detail}\n⚠️ 登录要在本机终端里跑 `agy` 完成（要开浏览器授权），bot 代不了。"


def handle_agy_switch(args: str, user_id: str, chat_id: str, bot) -> dict | str:
    """agy runner 下的 `/switch`：无参 / list 谁都能看，切换和 `save`/`logout`/`remove` 只限管理员。"""
    args = (args or "").strip()
    if not args:
        return _get_agy_switch_picker(chat_id)
    head, _, rest = args.partition(" ")
    head_l = head.lower()
    if head_l in ("list", "ls"):
        return get_agy_accounts(chat_id)
    if not account_admin.is_account_admin(bot, user_id):
        return account_admin.admin_only_text("agy")
    if head_l == "save":
        return _save_agy_account(rest.strip())
    if head_l == "logout":
        return _logout_agy_account(rest.strip())
    if head_l in ("remove", "rm"):
        target = rest.strip()
        if not target:
            return "⚠️ 用法：`/switch remove <名字>`"
        return _remove_agy_account(target)
    return switch_agy_account(head)
