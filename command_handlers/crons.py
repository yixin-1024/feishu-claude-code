"""/cron：本群的定时任务列表。"""

import asyncio
from datetime import datetime

from command_handlers import card_buttons
from command_handlers.registry import CommandContext, LockFree, Reply, command


def _fmt_next_run(raw) -> str:
    if not raw:
        return "—"
    try:
        dt = datetime.fromisoformat(str(raw))
        return dt.strftime("%m-%d %H:%M")
    except Exception:
        return str(raw)[:16]


_DOW_CN = {"mon": "一", "tue": "二", "wed": "三", "thu": "四", "fri": "五", "sat": "六", "sun": "日"}


def cron_human(expr: str) -> str:
    """常见的 cron 写法翻成人话（上海时间）；认不出的原样返回。

    星期只认英文缩写：本机 APScheduler 的数字星期 0=周一（和标准 cron 不一样，
    见 memory project_apscheduler_crontab_dow_bug），数字的不翻，免得翻错。
    """
    parts = (expr or "").split()
    if len(parts) != 5:
        return expr
    mi, hr, dom, mon, dow = parts
    if mon != "*":
        return expr
    if mi.startswith("*/") and mi[2:].isdigit() and hr == dom == dow == "*":
        return f"每 {mi[2:]} 分钟"
    if not mi.isdigit():
        return expr
    m = int(mi)
    if hr == "*" and dom == dow == "*":
        return "每小时整点" if m == 0 else f"每小时第 {m} 分"
    if hr.startswith("*/") and hr[2:].isdigit() and dom == dow == "*":
        return f"每 {hr[2:]} 小时" + (f"（第 {m} 分）" if m else "")
    hours = hr.split(",")
    if not all(h.isdigit() for h in hours):
        return expr
    at = "、".join(f"{int(h):02d}:{m:02d}" for h in hours)
    if dom == "*" and dow == "*":
        return f"每天 {at}"
    if dom.isdigit() and dow == "*":
        return f"每月 {int(dom)} 号 {at}"
    if dom != "*":
        return expr
    d = dow.lower()
    if d == "mon-fri":
        return f"工作日 {at}"
    if d in ("sat,sun", "sun,sat", "sat-sun"):
        return f"周末 {at}"
    days = d.split(",")
    if all(x in _DOW_CN for x in days):
        return "每周" + "、".join(_DOW_CN[x] for x in days) + f" {at}"
    return expr


def _cron_item(title_md: str, meta: str, buttons: list[dict]) -> list[dict]:
    """一个定时任务：标题和按钮一行（按钮靠右），下面一行灰字写时间。

    时间放到整行宽度的第二行：和按钮挤一行的话手机上左边只剩半屏，cron 被折成好几截。
    """
    import card_ui

    return [
        {
            "tag": "column_set",
            "flex_mode": "none",
            "horizontal_spacing": "8px",
            "margin": "8px 0px 0px 0px",
            "columns": [
                {
                    "tag": "column",
                    "width": "weighted",
                    "weight": 1,
                    "vertical_align": "center",
                    "elements": [{"tag": "markdown", "content": title_md}],
                },
                {
                    "tag": "column",
                    "width": "auto",
                    "vertical_align": "center",
                    "elements": [
                        {
                            "tag": "column_set",
                            "flex_mode": "none",
                            "horizontal_spacing": "4px",
                            "columns": [{"tag": "column", "width": "auto", "elements": [b]} for b in buttons],
                        }
                    ],
                },
            ],
        },
        card_ui.plain_line(meta, lines=2),
    ]


def cron_overview(chat_id: str, headline: str = "") -> "str | dict":
    """/cron：本群的重复定时任务，每个一行，带暂停 / 恢复 / 删除按钮。"""
    import card_ui
    import cron_store

    raw_chat = (chat_id or "").split(":", 1)[0]
    if not raw_chat.startswith("oc_"):
        return "⏰ 定时任务是按群归属的，请在群里（或群里的话题里）发 `/cron`。"
    try:
        active = cron_store.list_active(raw_chat)
        paused = cron_store.list_paused(raw_chat)
    except Exception as e:
        return f"❌ 读取定时任务失败：{type(e).__name__}: {e}"
    next_runs: dict[str, str] = {}
    try:
        import scheduler

        res = scheduler.list_crons(raw_chat)
        for j in res.get("jobs") or []:
            next_runs[str(j.get("name"))] = j.get("next_run") or ""
    except Exception:
        pass

    head = f"⏰ **本群定时任务**　{len(active)} 个在跑" + (f"，{len(paused)} 个暂停" if paused else "")
    lines = ([headline, ""] if headline else []) + [head]
    if not active and not paused:
        lines.append("（本群还没有定时任务。让 AI 用 schedule_cron 排一个，或者说「每天 9 点帮我…」）")
        return {"text": "\n".join(lines), "buttons": [card_buttons.run_cmd_button("🔄 刷新", "/cron", chat_id)]}

    def _btn(text, op, name, typ="default", confirm=None):
        return card_ui.button(
            text, {"action": "cron_op", "op": op, "name": name, "cid": chat_id}, type=typ, confirm=confirm
        )

    els = card_ui.md("\n".join(lines))
    for t in active:
        title = t["title"] or t["name"]
        when = cron_human(t["cron"])
        nxt = _fmt_next_run(next_runs.get(t["name"]))
        if t.get("once"):
            # 只跑一次的任务：不说「每月 27 号」，说哪一刻跑
            bits = ["只跑一次" + (f" · {nxt}" if nxt != "—" else "")] + ([t["model"]] if t["model"] else [])
        else:
            bits = [when] + ([f"下次 {nxt}"] if nxt != "—" else []) + ([t["model"]] if t["model"] else [])
        lines.append(f"- ▶️ **{title}**　{' · '.join(bits)}　`{t['cron']}`　<font color='grey'>{t['name']}</font>")
        els += _cron_item(
            f"▶️ **{title}**",
            " · ".join(bits),
            [
                _btn("⏸ 暂停", "pause", t["name"]),
                _btn(
                    "🗑",
                    "cancel",
                    t["name"],
                    "danger",
                    ("删除这个定时任务？", f"「{title}」会被删掉（留档可人工找回）。"),
                ),
            ],
        )
    for t in paused:
        title = t["title"] or t["name"]
        when = cron_human(t["cron"])
        lines.append(f"- ⏸ **{title}**　{when}（已暂停）　`{t['cron']}`　<font color='grey'>{t['name']}</font>")
        els += _cron_item(
            f"⏸ **{title}**",
            f"{when} · 已暂停",
            [
                _btn("▶️ 恢复", "resume", t["name"], "primary"),
                _btn(
                    "🗑",
                    "cancel",
                    t["name"],
                    "danger",
                    ("删除这个定时任务？", f"「{title}」会被删掉（留档可人工找回）。"),
                ),
            ],
        )
    els.append(card_ui.note("改时间、改内容直接跟 AI 说；🗑 是删除"))
    return {
        "text": "\n".join(lines),
        "buttons": [card_buttons.run_cmd_button("🔄 刷新", "/cron", chat_id)],
        "body": els,
    }


# 裸 /cron 只列本群定时任务；暂停 / 恢复 / 删除走卡片按钮（cron_op）
@command("cron", "crons", help="`/cron` — 本群的定时任务，卡片上直接暂停 / 恢复 / 删除", lock_free=LockFree.WHEN_BARE)
async def handle_cron(ctx: CommandContext) -> Reply:
    return await asyncio.to_thread(cron_overview, ctx.chat_id)
