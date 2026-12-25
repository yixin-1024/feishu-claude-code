"""命令的回复怎么发成卡片：普通卡、带按钮的卡、命令菜单、不用排队的只读命令。"""

from __future__ import annotations

import sys
import traceback

import all_autorefresh
import card_ui
import commands
from bot_instance import BotInstance
from feishu_client import _err_desc
from log_util import log

# ── 命令菜单（锁外即时响应）──────────────────────────────────

_COMMAND_MENU_GROUPS = [
    (
        "**会话**",
        [
            {"text": "🆕 新会话", "value": {"action": "run_cmd", "cmd": "/new"}},
            {"text": "📋 新会话(规划)", "value": {"action": "run_cmd", "cmd": "/new plan"}},
            {"text": "📂 恢复会话", "value": {"action": "run_cmd", "cmd": "/resume"}},
            {"text": "⏹ 停止任务", "value": {"action": "run_cmd", "cmd": "/stop"}},
        ],
    ),
    (
        "**配置**",
        [
            {"text": "🔄 切模型", "value": {"action": "run_cmd", "cmd": "/model"}},
            {"text": "🧠 推理强度", "value": {"action": "run_cmd", "cmd": "/effort"}},
            {"text": "⚙️ 切模式", "value": {"action": "run_cmd", "cmd": "/mode"}},
            {"text": "📁 工作空间", "value": {"action": "run_cmd", "cmd": "/ws"}},
        ],
    ),
    (
        "**查看**",
        [
            {"text": "📊 状态", "value": {"action": "run_cmd", "cmd": "/status"}},
            {"text": "📈 用量", "value": {"action": "run_cmd", "cmd": "/usage"}},
            {"text": "🖥 服务器", "value": {"action": "run_cmd", "cmd": "/server"}},
            {"text": "⏰ 定时任务", "value": {"action": "run_cmd", "cmd": "/cron"}},
            {"text": "🛠 Skills", "value": {"action": "run_cmd", "cmd": "/skills"}},
            {"text": "🔌 MCP", "value": {"action": "run_cmd", "cmd": "/mcp"}},
            {"text": "📄 目录", "value": {"action": "run_cmd", "cmd": "/ls"}},
            {"text": "❓ 帮助", "value": {"action": "run_cmd", "cmd": "/help"}},
        ],
    ),
]


async def show_command_menu(bot: BotInstance, user_id: str, chat_id: str, is_group: bool, msg_id: str):
    """显示分组命令菜单，不走队列锁"""
    elements = []
    for title, buttons in _COMMAND_MENU_GROUPS:
        elements.append({"tag": "markdown", "content": title})
        columns = []
        for btn in buttons:
            value = {**btn["value"], "cid": chat_id, "profile": bot.profile.name, "_cc_uid": user_id}
            columns.append(
                {
                    "tag": "column",
                    "width": "auto",
                    "elements": [
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": btn["text"]},
                            "type": "default",
                            "size": "small",
                            "name": f"menu_{btn['value']['cmd'].replace('/', '').replace(' ', '_')}",
                            "value": value,
                            "behaviors": [{"type": "callback", "value": value}],
                        }
                    ],
                }
            )
        elements.append({"tag": "column_set", "flex_mode": "flow", "columns": columns})
    try:
        if is_group:
            card_id = await bot.feishu.reply_card(msg_id, content="⚡ 快捷命令", loading=False)
        else:
            card_id = await bot.feishu.send_card_to_user(user_id, content="⚡ 快捷命令", loading=False)
        await bot.feishu.update_card_elements(card_id, elements)
    except Exception as e:
        log(bot.profile.name, "menu", "error", f"命令菜单发送失败: {e}")


# 命令回复 dict 里能带的排版键（原样转给 update_card_with_buttons）：
#   corner / after   /all 的右上角小字、按钮下面的正文
#   select           一组按钮收成下拉框（/model、/effort）
#   body             用这组卡片元素代替 text 渲染正文（/server、/status、/cron）
#   lead / trail     正文上面 / 下面再放的元素（/usage 的柱状图）
#   head / summary   标题栏、会话列表预览
_LAYOUT_KEYS = ("corner", "after", "select", "body", "lead", "trail", "head", "summary")
_RICH_LAYOUT_KEYS = ("select", "body", "lead", "trail", "head", "summary")


def _bind_card_values(node, bot: BotInstance, user_id: str) -> None:
    """命令卡自定义元素里的回调值（按钮 / 下拉框）补上 profile + 发起人，好验签。"""
    for el in card_ui.iter_elements(node):
        for behavior in el.get("behaviors", []) or []:
            val = behavior.get("value")
            if behavior.get("type") == "callback" and isinstance(val, dict):
                val.setdefault("profile", bot.profile.name)
                val["_cc_uid"] = user_id
        if isinstance(el.get("value"), dict):
            el["value"].setdefault("profile", bot.profile.name)
            el["value"]["_cc_uid"] = user_id


def command_card_layout(reply, bot: BotInstance | None = None, user_id: str = "") -> dict:
    """命令回复里的额外排版（见 _LAYOUT_KEYS）。没有就是空 dict，老的调用（和测试里的
    假客户端）完全不受影响。给了 bot/user_id 时顺手把自定义元素里的回调值绑上发起人。"""
    if not isinstance(reply, dict):
        return {}
    layout = {k: reply[k] for k in _LAYOUT_KEYS if reply.get(k)}
    if bot is not None:
        for k in ("body", "lead", "trail"):
            if k in layout:
                _bind_card_values(layout[k], bot, user_id)
    return layout


def has_rich_layout(layout: dict) -> bool:
    return any(k in layout for k in _RICH_LAYOUT_KEYS)


def command_plain_text(text: str, layout: dict) -> str:
    """不带按钮排版时的全文（先发出去的占位卡 / 没按钮时直接 update_card）。"""
    after = layout.get("after")
    return f"{text}\n\n{after}" if after else text


async def send_command_reply(bot: BotInstance, user_id: str, is_group: bool, msg_id: str, reply) -> str:
    """把 handle_command 的返回值渲染成一张卡片发出去，返回这张卡的 message_id。

    reply 可以是纯文本，也可以是 {"text", "buttons"}（/model、/usage 这类带
    切换按钮的卡），/all 还多 `corner` / `after` 两个排版键。群里回原消息、
    私聊直发给用户。
    """
    if isinstance(reply, dict):
        reply_text, reply_buttons = reply["text"], reply.get("buttons", [])
    else:
        reply_text, reply_buttons = reply, []
    layout = command_card_layout(reply, bot, user_id)

    for btn in reply_buttons:
        val = btn.get("value")
        if isinstance(val, dict):
            val.setdefault("profile", bot.profile.name)
            val["_cc_uid"] = user_id

    first_text = command_plain_text(reply_text, layout)
    if is_group:
        card_id = await bot.feishu.reply_card(msg_id, content=first_text, loading=False)
    else:
        card_id = await bot.feishu.send_card_to_user(user_id, content=first_text, loading=False)

    if reply_buttons or has_rich_layout(layout):
        try:
            short = all(len(b["text"]) <= 12 for b in reply_buttons)
            await bot.feishu.update_card_with_buttons(card_id, reply_text, reply_buttons, flow=short, **layout)
        except Exception as btn_err:
            log(bot.profile.name, "btn", "warn", f"按钮渲染失败: {btn_err}")
    return card_id


def track_all_card(bot: BotInstance, user_id: str, is_group: bool, cmd: str, card_id: str) -> None:
    """私聊里发出去的 /all 卡交给 all_autorefresh 跟着定时刷（只跟 .env 里点了名的人、
    每人只跟最后一条）。记不上不影响这次回复。"""
    if cmd != "all" or is_group or not card_id:
        return
    try:
        if all_autorefresh.track(bot.profile.name, user_id, card_id):
            log(
                bot.profile.name,
                "autorefresh",
                "info",
                f"/all 卡 {card_id} 起每 {all_autorefresh.interval_sec()}s 自动刷新",
            )
    except Exception as e:
        log(bot.profile.name, "autorefresh", "warn", f"/all 卡没记上自动刷新: {_err_desc(e)}")


async def run_lock_free_command(
    bot: BotInstance, user_id: str, chat_id: str, is_group: bool, cmd: str, args: str, msg_id: str
) -> None:
    """在 per-chat 锁**外面**跑一条只读命令，和运行中的任务并行。

    只读命令（/usage /status /help …）跟前面那条消息没有任何关联，排队等它跑完
    纯属浪费。判定见 commands.is_lock_free_command。
    """
    tag = bot.profile.name
    log(tag, "cmd", "info", f"执行 {cmd}（免排队，与运行中任务并行）")
    try:
        reply = await commands.handle_command(cmd, args, user_id, chat_id, bot.store, bot=bot)
    except Exception as e:
        log(tag, "cmd", "error", f"/{cmd} 执行异常: {type(e).__name__}: {e}")
        traceback.print_exc(file=sys.stdout)
        sys.stdout.flush()
        reply = f"❌ `/{cmd}` 执行失败：{type(e).__name__}: {e}"
    if reply is None:
        return
    try:
        card_id = await send_command_reply(bot, user_id, is_group, msg_id, reply)
    except Exception as e:
        log(tag, "cmd", "error", f"/{cmd} 回复失败: {_err_desc(e)}")
        return
    track_all_card(bot, user_id, is_group, cmd, card_id)
