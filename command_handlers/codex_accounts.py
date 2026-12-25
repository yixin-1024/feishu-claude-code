"""codex（ChatGPT）账号：本机所有 codex bot 共用一份 ~/.codex/auth.json。"""

import asyncio
from datetime import datetime

import user_acl
from command_handlers import card_buttons

# `/switch` 在 codex runner 下的保留子命令（不能当账号名用）
_CODEX_SWITCH_SUBCMDS = {"save", "remove", "rm", "list", "ls", "add", "login", "login-check", "login-cancel"}


CODEX_ADMIN_ONLY = "⛔ 只有管理员能切换 / 添加 / 删除 codex 账号。"


def codex_is_admin(bot, user_id: str) -> bool:
    return bot is None or user_acl.is_admin(bot.profile, user_id)


def codex_switch_buttons(chat_id: str, *, for_usage: bool = False, rows: list[dict] | None = None) -> list[dict]:
    """codex 账号按钮——`/accounts`、`/switch` 选择卡、`/usage` 底部共用。

    for_usage=False：每个号一个 `/switch <名字>` 按钮 + 「➕ 添加账号」。
    for_usage=True（`/usage` 底部）：>1 个号才给 switch_usage 按钮（原地重渲染），
    末尾「👤 账号」（看全景）+「🔄 刷新」。
    """
    if rows is None:
        try:
            from codex_account_switcher import list_accounts_summary

            rows = list_accounts_summary()
        except Exception:
            rows = []
    buttons: list[dict] = []
    if for_usage:
        if len(rows) > 1:
            for row in rows:
                buttons.append(
                    {
                        "text": ("● " if row.get("active") else "") + row["name"],
                        "value": {"action": "switch_usage", "name": row["name"], "cid": chat_id},
                    }
                )
        if chat_id:
            buttons.append(card_buttons.run_cmd_button("👤 账号", "/accounts", chat_id))
            buttons.append(card_buttons.run_cmd_button("🔄 刷新", "/usage", chat_id))
        return buttons
    for row in rows:
        buttons.append(
            card_buttons.run_cmd_button(
                ("● " if row.get("active") else "") + row["name"], f"/switch {row['name']}", chat_id
            )
        )
    if chat_id:
        buttons.append(card_buttons.run_cmd_button("➕ 添加账号", "/switch add", chat_id))
    return buttons


def get_codex_accounts(chat_id: str) -> dict | str:
    """codex 版 `/accounts`：每个号 email（打码）/ 套餐 / 7 天用量 / 重置时间 + 切换按钮。"""
    try:
        from codex_account_switcher import list_accounts_summary, render_accounts_text

        text = render_accounts_text(with_usage=True)
        rows = list_accounts_summary()
    except Exception as e:
        return f"❌ codex_account_switcher 加载失败：{type(e).__name__}"
    buttons = codex_switch_buttons(chat_id, rows=rows) if chat_id else []
    return {"text": text, "buttons": buttons} if buttons else text


def _get_codex_switch_picker(chat_id: str) -> dict | str:
    """`/switch` 无参数（codex runner）时的选择卡，不查额度（快）。"""
    try:
        from codex_account_switcher import SHARED_NOTE, current_email, list_accounts_summary, mask_email

        rows = list_accounts_summary()
        cur_email = mask_email(current_email()) if current_email() else "无"
    except Exception as e:
        return f"❌ 读取 codex 账号失败：{type(e).__name__}"
    current = next((row["name"] for row in rows if row.get("active")), None)
    current_line = f"当前账号：`{current}`（{cur_email}）" if current else f"当前账号：`未保存`（{cur_email}）"
    hint = "" if rows else "\n还没有保存任何账号：先 `/switch save` 把当前号存下来，再点「➕ 添加账号」用手机登新号。"
    return {
        "text": (
            "👤 **切换 codex（ChatGPT）账号**\n"
            f"{current_line}\n"
            f"{SHARED_NOTE}；新起的任务用新号，正在跑的不受影响。{hint}"
        ),
        "buttons": codex_switch_buttons(chat_id, rows=rows),
    }


def switch_codex_account(name: str) -> str:
    try:
        from codex_account_switcher import SHARED_NOTE, list_account_files, use_account

        ok, detail = use_account(name)
    except Exception as e:
        return f"❌ codex 账号切换失败：{type(e).__name__}"
    if not ok:
        available = "、".join(f"`{n}`" for n in list_account_files()) or "（无）"
        return f"❌ codex 账号切换失败：{detail}\n可用账号：{available}"
    if detail.startswith("already using"):
        return f"✅ 当前已经是 codex 账号 `{name}`。"
    return (
        f"✅ codex 账号已切换：{detail}\n"
        f"{SHARED_NOTE}。新启动的任务用这个号；正在跑的那一轮不受影响。\n"
        "发 `/usage` 可以看这个号的额度。"
    )


def _save_codex_account(args: str) -> str:
    parts = args.split()
    force = "--force" in parts
    names = [p for p in parts if not p.startswith("--")]
    if names and names[0].lower() in _CODEX_SWITCH_SUBCMDS:
        return f"❌ `{names[0]}` 是保留字，换个名字"
    try:
        from codex_account_switcher import save_current_account

        ok, detail = save_current_account(names[0] if names else None, guard_email=not force)
    except Exception as e:
        return f"❌ 保存 codex 账号失败：{type(e).__name__}"
    if not ok:
        return f"❌ 保存 codex 账号失败：{detail}"
    return f"✅ 已保存 codex 账号：{detail}\n之后 `/switch <名字>` 即可切回来。"


def _remove_codex_account(name: str) -> str:
    try:
        from codex_account_switcher import remove_account

        ok, detail = remove_account(name)
    except Exception as e:
        return f"❌ 删除 codex 账号失败：{type(e).__name__}"
    return ("✅ " if ok else "❌ ") + detail


def _codex_login_card(info: dict, chat_id: str) -> dict:
    from codex_account_switcher import SHARED_NOTE

    exp = datetime.fromtimestamp(float(info.get("expires_at") or 0)).strftime("%H:%M")
    reused = "（上一次发起的登录还在等，沿用同一组码）\n" if info.get("reused") else ""
    text = (
        "➕ **添加 codex（ChatGPT）账号**\n"
        f"{reused}"
        f"1. 手机/电脑浏览器打开：{info.get('url')}\n"
        f"2. 登录**要加的那个 ChatGPT 账号**，输入一次性码：`{info.get('code')}`\n"
        f"3. 登完回到这里点「✅ 我登好了」（{exp} 前有效，约 15 分钟）\n\n"
        "登录在临时目录里完成，存成新快照；**不会动当前正在用的号**。"
        f"存好后点它的按钮才会切过去（{SHARED_NOTE}）。\n"
        "⚠️ 这串码只给你自己用，别转发给别人。"
    )
    lid = info.get("id") or ""
    return {
        "text": text,
        "buttons": [
            card_buttons.run_cmd_button("✅ 我登好了", f"/switch login-check {lid}", chat_id),
            card_buttons.run_cmd_button("✖ 取消", f"/switch login-cancel {lid}", chat_id),
        ],
    }


def _codex_login_result_text(info: dict) -> str:
    state = info.get("state")
    if state == "saved":
        return (
            f"✅ codex 新账号{info.get('result')}\n还没切过去——发 `/switch {info.get('saved_name')}` 或点下面按钮切换。"
        )
    if state == "waiting":
        return "⏳ 还没检测到登录完成。手机上登完、页面显示成功后再点一次「✅ 我登好了」。"
    if state == "cancelled":
        return "✖ 这次登录已取消。"
    return f"❌ 添加 codex 账号没成功：{info.get('result') or state}\n可以 `/switch add` 重来。"


async def _start_codex_login(args: str, user_id: str, chat_id: str, bot) -> dict | str:
    import codex_account_switcher as cas

    loop = asyncio.get_running_loop()

    def _on_done(info: dict) -> None:
        # 后台线程回调：私聊发起人一条结果（不含 token / 完整邮箱）
        if bot is None or not user_id:
            return
        text = _codex_login_result_text(info)
        try:
            asyncio.run_coroutine_threadsafe(bot.feishu.send_text_to_user(user_id, text), loop)
        except Exception:
            pass

    name = (args or "").strip().split()[0] if (args or "").strip() else ""
    if name and name.lower() in _CODEX_SWITCH_SUBCMDS:
        return f"❌ `{name}` 是保留字，换个名字"
    ok, info = await asyncio.to_thread(cas.start_device_login, name, user_id, _on_done)
    if not ok:
        return f"❌ 发起 codex 登录失败：{info}"
    return _codex_login_card(info, chat_id)


def _codex_login_check(login_id: str, chat_id: str) -> dict | str:
    import codex_account_switcher as cas

    info = cas.login_status(login_id) if login_id else None
    if not info:
        return "❌ 找不到这次登录（bot 可能重启过），发 `/switch add` 重新发起。"
    if info["state"] == "waiting":
        card = _codex_login_card(info, chat_id)
        card["text"] = _codex_login_result_text(info) + "\n\n" + card["text"]
        return card
    text = _codex_login_result_text(info)
    if info["state"] == "saved":
        return {"text": text, "buttons": codex_switch_buttons(chat_id)}
    return text


async def handle_codex_switch(args: str, user_id: str, chat_id: str, bot) -> dict | str:
    """codex runner 下的 `/switch`：无参出选择卡；save / add / remove / login-* 管理分支。"""
    args = (args or "").strip()
    if not args:
        return await asyncio.to_thread(_get_codex_switch_picker, chat_id)
    head, _, rest = args.partition(" ")
    head_l, rest = head.lower(), rest.strip()
    if head_l in ("list", "ls"):
        return await asyncio.to_thread(get_codex_accounts, chat_id)
    if not codex_is_admin(bot, user_id):
        return CODEX_ADMIN_ONLY
    if head_l == "save":
        return await asyncio.to_thread(_save_codex_account, rest)
    if head_l in ("remove", "rm"):
        if not rest:
            return "⚠️ 用法：`/switch remove <名字>`"
        return await asyncio.to_thread(_remove_codex_account, rest)
    if head_l in ("add", "login"):
        return await _start_codex_login(rest, user_id, chat_id, bot)
    if head_l == "login-check":
        return await asyncio.to_thread(_codex_login_check, rest, chat_id)
    if head_l == "login-cancel":
        import codex_account_switcher as cas

        ok, msg = cas.cancel_login(rest)
        return ("✅ " if ok else "❌ ") + msg
    return await asyncio.to_thread(switch_codex_account, head)
