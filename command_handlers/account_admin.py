"""切换 / 保存 / 删除账号只许管理员：账号是整台机器共用的，一个人切了所有 bot 都跟着变。

Claude、codex、agy 共用这一套判定。`/switch`、`/all switch` 在命令里查；`/usage` 卡片上的
按钮在 `relay.card_actions.press_switch_usage` 里查（三个回调入口都从那里过），不合格就只弹一句提示。

没配管理员的 bot 不拦人（`user_acl.is_admin` 的老规矩）。撞墙后的自动切号不经过这里。
"""

import user_acl

BUTTON_ADMIN_ONLY = "⛔ 只有管理员能切换账号"


def is_account_admin(bot, user_id: str) -> bool:
    return bot is None or user_acl.is_admin(bot.profile, user_id)


def admin_only_text(runner: str) -> str:
    return f"⛔ 只有管理员能切换 / 添加 / 删除 {runner if runner in ('codex', 'agy') else 'Claude'} 账号。"
