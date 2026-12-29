"""操作者白名单：谁能在哪个群 @ bot、谁能私聊它、谁能改这些设置。

判定（`user_allowed`），群白名单（`<PREFIX>_ALLOWED_GROUP_CHAT_IDS`）照旧在它前面先判：

  1. 管理员（`<PREFIX>_ADMIN_OPEN_IDS`）永远放行——免得把自己关在门外。
  2. 群消息：这个群配了 `<PREFIX>_CHAT_USERS_<chat_id>=ou_a,ou_b` 就只认这份名单
     （**替代**全局名单；值为空 = 只有管理员）；名单里带一个 `+` = 全局名单之外再加这几个
     （`/add` 写的就是这种，以后全局名单加人，这个群跟着有）；值是 `*` 或没配 = 沿用全局名单。
  3. 私聊：`<PREFIX>_ALLOW_P2P=0` 关掉后只有管理员能私聊（默认开）；
     `<PREFIX>_P2P_USERS=ou_a,...` 非空时只认这份名单，空 = 沿用全局名单。
  4. 全局名单 `<PREFIX>_ALLOWED_OPEN_IDS`：空 = 不限人。

没权限的人一律静默忽略（dispatcher 里不回话，不暴露 bot 的存在）。

名单改了不用重启：每次判定前 `refresh` 看一眼 .env 有没有变（只是一次 stat），
变了就把这个 profile 的管理员 / 全局名单 / 群白名单 / 本群名单 / 私聊设置重读进内存
（实现在 bot_config.reload_acl_from_env，启动时注册进来）。所以直接改 .env 的那几行
也是下一条消息就生效。

管理员没配时 `is_admin` 对所有人返回 True —— 保持老行为（过了白名单的人都能
`/group`、`/restart`），升级后不会突然谁都重启不了。

`/add @某人`（人和 bot 都行，只有管理员能用）：群里发 = 只加本群，私聊发 = 加进全局名单
（单独设了名单的群不跟着变）。私聊改全局名单必须真的配了管理员，「没配 = 人人都算」不作数。
`/acl` 命令（只有管理员能用）看名单、删人、把群改成只许某几个人用、开关私聊。都实时生效并落 .env。
`/acl clear` 写 `=*` 而不是删行：Mac 上 /restart 拉起的新进程继承老进程的环境变量，
删掉的行会"复活"；写成 `*` 靠 load_dotenv(override=True) 覆盖掉旧值。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence

import group_allowlist

OPEN_ID_RE = re.compile(r"^ou_[A-Za-z0-9]{1,64}$")
# 本群名单里的这一项不是人，意思是「全局名单里的人也算」
INHERIT = "+"


# ── 判定 ─────────────────────────────────────────────────────────


_ENV_RELOADER: Callable[[object], bool] | None = None


def set_env_reloader(fn: Callable[[object], bool] | None) -> None:
    """bot_config 加载完 profile 后注册（避免互相 import）。"""
    global _ENV_RELOADER
    _ENV_RELOADER = fn


def refresh(profile) -> None:
    """.env 改过就把名单重读进内存。没注册 / 这个 profile 不参与热重读时什么都不做。"""
    fn = _ENV_RELOADER
    if fn is None or profile is None or not getattr(profile, "acl_env_sig", None):
        return
    try:
        fn(profile)
    except Exception as e:
        print(f"[acl] 重读 .env 名单失败，沿用旧名单: {e}", flush=True)


def _ids(profile, attr: str) -> set[str]:
    return set(getattr(profile, attr, None) or set())


def admin_ids(profile) -> set[str]:
    return _ids(profile, "admin_open_ids")


def is_admin(profile, user_id: str) -> bool:
    """能不能用 /acl /group /restart。没配管理员 = 过了白名单的人都算（老行为）。"""
    refresh(profile)
    admins = admin_ids(profile)
    if not admins:
        return True
    return bool(user_id) and user_id in admins


def chat_list(profile, raw_chat_id: str) -> set[str] | None:
    """本群单独配的名单；None = 没配（沿用全局）。空集 = 只有管理员。含 INHERIT = 全局名单之外再加这几个。"""
    lists = getattr(profile, "chat_allowed_open_ids", None) or {}
    if raw_chat_id in lists:
        return set(lists[raw_chat_id])
    return None


def p2p_enabled(profile) -> bool:
    return bool(getattr(profile, "allow_p2p", True))


def user_allowed(profile, user_id: str, *, is_group: bool, raw_chat_id: str = "") -> bool:
    """这个人能不能在这里触发 bot（群白名单由调用方先判）。"""
    refresh(profile)
    if not user_id:
        return False
    if user_id in admin_ids(profile):
        return True
    if is_group:
        users = chat_list(profile, raw_chat_id)
        if users is not None and (user_id in users or INHERIT not in users):
            return user_id in users
    else:
        if not p2p_enabled(profile):
            return False
        p2p_users = _ids(profile, "p2p_allowed_open_ids")
        if p2p_users:
            return user_id in p2p_users
    glob = _ids(profile, "allowed_open_ids")
    return not glob or user_id in glob


def parse_chat_users(value: str | None) -> set[str] | None:
    """.env 里 `<PREFIX>_CHAT_USERS_<chat_id>` 的值 → 名单。`*` → None（不单独限制）。"""
    text = (value or "").strip()
    if text == "*":
        return None
    return {x.strip() for x in text.split(",") if x.strip()}


# ── 落盘 ─────────────────────────────────────────────────────────


def chat_users_key(profile_name: str, chat_id: str) -> str:
    return f"{profile_name.upper()}_CHAT_USERS_{chat_id}"


def set_chat_users(profile, chat_id: str, users: set[str] | None, env_path: str = "") -> tuple[bool, str]:
    """内存实时生效 + 落 .env。users=None = 去掉本群名单（写 `*`）。"""
    if not group_allowlist.CHAT_ID_RE.match(chat_id or ""):
        return False, f"❌ chat_id 非法: {chat_id!r}"
    for u in users or ():
        if u != INHERIT and not OPEN_ID_RE.match(u):
            return False, f"❌ open_id 非法: {u!r}"
    lists = getattr(profile, "chat_allowed_open_ids", None)
    if lists is None:
        lists = {}
        profile.chat_allowed_open_ids = lists
    if users is None:
        lists.pop(chat_id, None)
        value = "*"
    else:
        lists[chat_id] = set(users)
        value = ",".join(sorted(users))
    return group_allowlist.set_env_line(chat_users_key(profile.name, chat_id), value, env_path)


def set_global_users(profile, users: set[str], env_path: str = "") -> tuple[bool, str]:
    """改全局名单：内存实时生效（原地改，别处拿着的引用跟着变）+ 落 .env。空名单 = 不限人，所以不收。"""
    if not users:
        return False, "❌ 全局名单不能清空（空 = 谁都能用）"
    for u in users:
        if not OPEN_ID_RE.match(u):
            return False, f"❌ open_id 非法: {u!r}"
    profile.allowed_open_ids.clear()
    profile.allowed_open_ids.update(users)
    return group_allowlist.set_env_line(f"{profile.name.upper()}_ALLOWED_OPEN_IDS", ",".join(sorted(users)), env_path)


def set_p2p(profile, enabled: bool, env_path: str = "") -> tuple[bool, str]:
    profile.allow_p2p = bool(enabled)
    return group_allowlist.set_env_line(f"{profile.name.upper()}_ALLOW_P2P", "1" if enabled else "0", env_path)


# ── /acl 命令 ────────────────────────────────────────────────────

USAGE = (
    "用法（人和 bot 都能加，可一次 @ 多个，也可写 ou_ 开头的 id）：\n"
    "`/add @某人` 群里 @我 发 = 只加这个群；管理员私聊我发 = 加进全局名单\n"
    "`/acl` 看名单\n"
    "`/acl remove @某人` 删人（群里删本群的，私聊删全局的）\n"
    "`/acl only @某人` 本群只许这几个人用\n"
    "`/acl clear` 去掉本群名单，恢复默认\n"
    "`/acl dm on|off` 开关私聊"
)


async def _names(bot, ids: Iterable[str], known: dict[str, str]) -> dict[str, str]:
    ids = list(ids)
    out = {i: known.get(i, "") for i in ids}
    missing = [i for i in ids if not out[i]]
    feishu = getattr(bot, "feishu", None)
    if missing and feishu is not None and hasattr(feishu, "batch_resolve_names"):
        try:
            got = await feishu.batch_resolve_names(missing)
            for i in missing:
                out[i] = got.get(i, "") or ""
        except Exception:
            pass
    return out


def _label(uid: str, names: dict[str, str]) -> str:
    nm = names.get(uid, "")
    return f"{nm}（{uid[:10]}…）" if nm else f"`{uid}`"


def _fmt_global(profile) -> str:
    glob = _ids(profile, "allowed_open_ids")
    return f"全局名单 {len(glob)} 人" if glob else "不限人"


async def _show(bot, raw_chat_id: str, is_group: bool, known: dict[str, str]) -> str:
    profile = bot.profile
    lines = ["🔐 **操作者名单**"]
    if is_group:
        users = chat_list(profile, raw_chat_id)
        if users is None:
            lines.append(f"本群：没单独设置，沿用默认（{_fmt_global(profile)}）")
        elif not users:
            lines.append("本群：只有管理员能 @")
        elif INHERIT in users:
            extra = sorted(users - {INHERIT})
            names = await _names(bot, extra, known)
            lines.append(f"本群：默认（{_fmt_global(profile)}）+ 另外加的 {len(extra)} 人")
            lines.extend(f"· {_label(u, names)}" for u in extra)
        else:
            names = await _names(bot, sorted(users), known)
            lines.append(f"本群：只有这 {len(users)} 人 + 管理员能 @")
            lines.extend(f"· {_label(u, names)}" for u in sorted(users))
    else:
        lists = getattr(profile, "chat_allowed_open_ids", None) or {}
        lines.append(f"单独设了名单的群：{len(lists)} 个")
    p2p_users = _ids(profile, "p2p_allowed_open_ids")
    if not p2p_enabled(profile):
        lines.append("私聊：关（只有管理员能私聊）")
    elif p2p_users:
        lines.append(f"私聊：开（只限 {len(p2p_users)} 人）")
    else:
        lines.append(f"私聊：开（{_fmt_global(profile)}）")
    admins = admin_ids(profile)
    if admins:
        names = await _names(bot, sorted(admins), known)
        lines.append("管理员：" + "、".join(names.get(a) or a[:10] + "…" for a in sorted(admins)))
    else:
        lines.append("管理员：未设置（能用 bot 的人都能改）")
    lines.append("")
    lines.append(USAGE)
    return "\n".join(lines)


async def handle_acl_command(
    bot, user_id: str, chat_id: str, args: str, mentions: Sequence[tuple[str, str]] = ()
) -> str:
    """`/acl …`。chat_id 是会话键（群 `oc_x[:omt_y]` / 私聊 = user_id）；
    mentions 是消息里 @ 到的人 [(open_id, 名字)]，已去掉 bot 自己。"""
    profile = bot.profile
    if not is_admin(profile, user_id):
        return "⛔ 只有管理员能改名单。"
    raw_chat_id = (chat_id or "").split(":", 1)[0]
    is_group = raw_chat_id.startswith("oc_")
    known = {oid: name for oid, name in mentions if oid}

    parts = (args or "").split()
    sub = parts[0].lower() if parts else ""
    rest = parts[1:]

    if sub in ("", "show", "list", "ls"):
        return await _show(bot, raw_chat_id, is_group, known)

    if sub == "dm":
        flag = rest[0].lower() if rest else ""
        if flag not in ("on", "off"):
            return "⚠️ 用法：`/acl dm on` 或 `/acl dm off`"
        enabled = flag == "on"
        _, info = set_p2p(profile, enabled)
        return _saved("✅ 私聊已打开" if enabled else "✅ 私聊已关闭（只有管理员还能私聊）", info)

    if sub not in ("add", "only", "remove", "rm", "del", "clear", "reset"):
        return f"⚠️ 不认识的子命令 `{sub}`\n\n{USAGE}"
    if not is_group and sub in ("only", "clear", "reset"):
        return "⚠️ 群名单要在那个群里 @我 发 `/acl …`。"
    if is_group and not group_allowlist.CHAT_ID_RE.match(raw_chat_id):
        return f"⚠️ 这个会话不支持设名单：`{raw_chat_id}`"

    if sub in ("clear", "reset"):
        _, info = set_chat_users(profile, raw_chat_id, None)
        return _saved(f"✅ 本群名单已去掉，恢复默认（{_fmt_global(profile)}）", info)

    ids = [oid for oid, _ in mentions if oid] + [tok for tok in rest if tok.startswith("ou_")]
    targets = list(dict.fromkeys(ids))
    bad = [t for t in targets if not OPEN_ID_RE.match(t)]
    if bad:
        return "⚠️ 这些 id 不对：" + "、".join(f"`{b}`" for b in bad)
    if not targets:
        return "⚠️ 要 @ 到具体的人或 bot（或写 ou_ 开头的 id）"

    names = await _names(bot, targets, known)
    if sub == "add":
        return _add_here(profile, raw_chat_id, targets, names) if is_group else _add_global(profile, targets, names)
    if sub == "only":
        return _only_here(profile, user_id, raw_chat_id, targets, names)
    if is_group:
        return _remove_here(profile, raw_chat_id, targets, names)
    return _remove_global(profile, targets, names)


def _who(ids: Iterable[str], names: dict[str, str]) -> str:
    return "、".join(_label(i, names) for i in ids)


def _saved(msg: str, info: str) -> str:
    """info 是落 .env 的结果；没写进去要说出来，不然重启后名单悄悄变回去。"""
    return f"{msg}\n⚠️ .env 没写进去，重启后会丢：{info}" if info.startswith("❌") else msg


def _add_here(profile, raw_chat_id: str, targets: list[str], names: dict[str, str]) -> str:
    current = chat_list(profile, raw_chat_id)
    if current is None and not _ids(profile, "allowed_open_ids"):
        return "ℹ️ 这个 bot 在本群不限人，谁都能 @，不用加。\n要改成只许某几个人用：`/acl only @某人`"
    new = [t for t in targets if not user_allowed(profile, t, is_group=True, raw_chat_id=raw_chat_id)]
    if not new:
        return f"ℹ️ 本来就能在本群用，不用加：{_who(targets, names)}"
    # 没单独设名单的群：在全局名单之外加，不能让原来能用的人反而用不了
    _, info = set_chat_users(profile, raw_chat_id, ({INHERIT} if current is None else current) | set(new))
    return _saved(f"✅ 已加白：{_who(new, names)}\n只在本群生效", info)


def _only_here(profile, user_id: str, raw_chat_id: str, targets: list[str], names: dict[str, str]) -> str:
    users = set(targets)
    if not admin_ids(profile):
        users.add(user_id)  # 没配管理员就没人能永远放行，别让发命令的人把自己关在外面
    _, info = set_chat_users(profile, raw_chat_id, users)
    extra = "" if user_id in targets or user_id not in users else "（含你自己）"
    return _saved(f"✅ 本群现在只有这 {len(users)} 人{extra} + 管理员能 @：{_who(targets, names)}", info)


def _remove_here(profile, raw_chat_id: str, targets: list[str], names: dict[str, str]) -> str:
    current = chat_list(profile, raw_chat_id)
    if current is None:
        return "⚠️ 本群还没设名单（现在是默认），没有人可删。"
    glob = _ids(profile, "allowed_open_ids")
    if INHERIT in current and glob & set(targets):
        current = (current - {INHERIT}) | glob  # 要删的人在全局名单里：本群得改成自己的一份才删得掉
    users: set[str] | None = current - set(targets)
    if users == {INHERIT}:
        users = None  # 加的人都删光了 = 回到默认
    _, info = set_chat_users(profile, raw_chat_id, users)
    if users is None:
        tail = f"本群恢复默认（{_fmt_global(profile)}）"
    elif INHERIT in users:
        tail = f"本群现在是默认（{_fmt_global(profile)}）+ 另外加的 {len(users) - 1} 人"
    elif users:
        tail = f"本群现在只有这 {len(users)} 人 + 管理员能 @"
    else:
        tail = "本群名单空了：现在只有管理员能 @（`/acl clear` 恢复默认）"
    return _saved(f"✅ 删了：{_who(targets, names)}\n{tail}", info)


def _global_locked(profile) -> str:
    """私聊改全局名单要真的配了管理员：没配时「过了白名单的都算管理员」，等于谁都能给别人开全局。"""
    if admin_ids(profile):
        return ""
    return f"⛔ 这个 bot 还没设管理员，私聊改不了全局名单（.env 配 `{profile.name.upper()}_ADMIN_OPEN_IDS`）。"


def _add_global(profile, targets: list[str], names: dict[str, str]) -> str:
    if locked := _global_locked(profile):
        return locked
    glob = _ids(profile, "allowed_open_ids")
    if not glob:
        return "ℹ️ 这个 bot 没设全局名单，谁都能用，不用加。"
    new = [t for t in targets if t not in glob and t not in admin_ids(profile)]
    if not new:
        return f"ℹ️ 已经在全局名单里，不用加：{_who(targets, names)}"
    _, info = set_global_users(profile, glob | set(new))
    lines = [f"✅ 已加进全局名单：{_who(new, names)}"]
    lists = getattr(profile, "chat_allowed_open_ids", None) or {}
    own = sum(INHERIT not in users for users in lists.values())
    if own:
        lines.append(f"ℹ️ 有 {own} 个群单独设了名单，那些群不受影响，要用得去群里再 `/add`")
    if not p2p_enabled(profile):
        lines.append("ℹ️ 私聊是关着的，只能在群里用")
    elif _ids(profile, "p2p_allowed_open_ids"):
        lines.append("ℹ️ 私聊另有名单，没一起加")
    return _saved("\n".join(lines), info)


def _remove_global(profile, targets: list[str], names: dict[str, str]) -> str:
    if locked := _global_locked(profile):
        return locked
    glob = _ids(profile, "allowed_open_ids")
    gone = [t for t in targets if t in glob]
    if not gone:
        return "⚠️ 全局名单里没有这些人，没有人可删。"
    if not glob - set(gone):
        return "⚠️ 不能把全局名单删空：空 = 谁都能用。"
    _, info = set_global_users(profile, glob - set(gone))
    return _saved(f"✅ 已从全局名单删掉：{_who(gone, names)}\n各群单独加过的不受影响", info)


def mention_targets(mentions, bot_open_id: str) -> list[tuple[str, str]]:
    """Lark 消息的 mentions → [(open_id, 名字)]，去掉 bot 自己和 @所有人。"""
    out: list[tuple[str, str]] = []
    for m in mentions or []:
        oid = getattr(getattr(m, "id", None), "open_id", "") or ""
        if not oid or oid == bot_open_id or not OPEN_ID_RE.match(oid):
            continue
        out.append((oid, getattr(m, "name", "") or ""))
    return out
