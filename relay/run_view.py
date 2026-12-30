"""任务卡长什么样：标题栏、折叠的过程、停止按钮、运行中 / 收尾两种版式。只拼卡片，不发请求。"""

from __future__ import annotations

import card_reader
import card_ui
from relay import run_text

# ── 任务卡的富排版（标题栏状态色 / 工具轨迹折叠 / 停止按钮）─────────────
# 运行卡的工具步骤也收进默认不展开的「过程」面板（12-04 yixin：手机上一屏全是步骤）。
# 代价：卡片每 1.5 秒整卡刷新一次，运行中点开的面板会被刷新弹回去（12-03 实测「会收」）；
# 正在跑哪一步 footer 里有，完整轨迹跑完在收尾卡的同款面板里看。
# 折叠面板里的工具轨迹最多放多少字（Lark 卡片整体有体积上限，超了只留最近的）
_PANEL_TOOLS_MAX_CHARS = 6000
# 运行中的卡片在会话列表里显示的那行字；重启后也靠它认出「还停在运行中」的卡（orphaned_card）
_RUNNING_SUMMARY = "⏳ 运行中…"


def _model_tag(model: str) -> str:
    m = (model or "").strip()
    return m[len("claude-") :] if m.startswith("claude-") else m


def _header_tags(model: str, effort: str = "") -> list[str]:
    """标题栏右边的标签：模型 + 这一轮实际的推理强度（12-07 yixin：要看得出当前 effort）。"""
    return [_model_tag(model), (effort or "").strip()]


def card_effort(bot, session) -> str:
    """这一轮实际跑的推理强度，给卡片标题栏看。

    话题 /effort（含 `/medium xxx` 快捷）或群级默认已经在 session.effort 里；没有就按
    runner 落到 profile/全局默认（Claude 是 profile env 文件 > CLAUDE_EFFORT，和
    claude_runner 取值同序）。都没配 = CLI 自己的默认，档位不知道，返回空串不显示。
    """
    eff = getattr(session, "effort", None)
    if isinstance(eff, str) and eff.strip():
        return eff.strip().lower()
    runner = getattr(session, "runner", None)
    try:
        from command_handlers.effort_levels import profile_default_effort as _profile_default_effort

        eff = _profile_default_effort(bot.store, bot, runner if isinstance(runner, str) else "")
    except Exception:
        return ""
    return eff if isinstance(eff, str) else ""


def _tools_panel_text(lines: list[str]) -> str:
    """工具轨迹拼成面板正文；太长就只留最近的，前面注明省略了几步。"""
    kept: list[str] = []
    size = 0
    for line in reversed(lines):
        size += len(line) + 1
        if kept and size > _PANEL_TOOLS_MAX_CHARS:
            break
        kept.append(line)
    kept.reverse()
    dropped = len(lines) - len(kept)
    head = f"<font color='grey'>…更早的 {dropped} 步省略</font>\n" if dropped else ""
    return head + "\n".join(kept)


def _stop_button(stop_value: dict | None) -> dict | None:
    if not stop_value:
        return None
    return card_ui.button(
        "⏹ 停止", stop_value, type="danger", confirm=("停止这个任务？", "已经跑出来的进度会留在卡片上。")
    )


def live_run_card(
    *,
    tools_short: list[str],
    tools_full: list[str],
    body: str,
    footer: str,
    model: str = "",
    effort: str = "",
    stop_value: dict | None = None,
) -> dict:
    """运行中的任务卡：蓝色标题栏 + 折起来的「过程」面板 + 正文 + 计时 / 停止按钮。

    tools_short 运行中不用了（步骤全进面板，跟收尾卡一个样），留着参数给调用方对齐。
    """
    els: list[dict] = _process_panel("🔍 过程", tools_full or tools_short, "")
    if body:
        els += card_ui.md(body)
    if not els:
        els += card_ui.md("⏳ 思考中...")
    els.append(card_ui.footer_row(footer, _stop_button(stop_value)))
    return card_ui.card(els, head=card_ui.header("running", tags=_header_tags(model, effort)), summary=_RUNNING_SUMMARY)


def simple_live_card(text: str, *, model: str = "", effort: str = "", stop_value: dict | None = None) -> dict:
    """运行中途的一句话状态（「🔄 重试中」之类）：同样的标题栏 + 停止按钮。"""
    els = card_ui.md(text or "⏳ 思考中...")
    btn = _stop_button(stop_value)
    if btn:
        els.append(card_ui.button_row([btn]))
    return card_ui.card(els, head=card_ui.header("running", tags=_header_tags(model, effort)), summary=_RUNNING_SUMMARY)


def orphaned_card(card: dict, note: str) -> dict | None:
    """进程硬死后留在「运行中」的卡片 → 灰色「被中断」：进度照留，停止按钮和计时换成 note。

    card 是从平台读回来的那份 JSON。不在运行中（已经收过尾、不是任务卡）返回 None，别去动它。
    """
    summary = ((card.get("config") or {}).get("summary") or {}).get("content") or ""
    if summary != _RUNNING_SUMMARY and not card_reader.is_loading(card_reader.card_text(card)):
        return None
    els = [
        _without_element_ids(el)
        for el in (card.get("body") or {}).get("elements") or []
        if not any(sub.get("tag") == "button" for sub in card_ui.iter_elements(el))
        and not card_reader.is_loading(str(el.get("content") or ""))
    ]
    old_tags = (card.get("header") or {}).get("text_tag_list") or []
    tags = [(t.get("text") or {}).get("content") or "" for t in old_tags]
    head = card_ui.header("stopped", "♻️ 被中断", tags=tags)
    return card_ui.card([*els, *card_ui.md(note)], head=head, summary="♻️ 被中断")


def _without_element_ids(node):
    """读回来的卡片带着平台自己编的 element_id（`_15`），原样发回去不合它的命名规则。"""
    if isinstance(node, list):
        return [_without_element_ids(x) for x in node]
    if isinstance(node, dict):
        return {k: _without_element_ids(v) for k, v in node.items() if k != "element_id"}
    return node


def _process_panel(title: str, tools_full: list[str], process_text: str) -> list[dict]:
    """「过程」折叠面板：完整工具轨迹 + 中间叙述。两样都没有就不出面板。"""
    parts = []
    if tools_full:
        parts.append(_tools_panel_text(tools_full))
    if process_text and process_text.strip():
        parts.append(process_text.strip())
    if not parts:
        return []
    n = len(tools_full)
    label = f"{title} · {n} 步（点开看）" if n else f"{title}（点开看）"
    inner: list[dict] = []
    for i, part in enumerate(parts):
        if i:
            inner.append(card_ui.hr())
        inner += card_ui.md(part)
    return [card_ui.panel(label, inner)]


def final_run_parts(
    *,
    status: str,
    elapsed: float,
    model: str,
    tools_full: list[str],
    process_text: str,
    body_md: str,
    footer_md: str = "",
    panel_title: str = "🔍 过程",
    effort: str = "",
) -> dict:
    """收尾卡的各部分（给 update_card_with_buttons 的 head/summary/lead/body 用）。"""
    title = f"{card_ui.STATUS_STYLES[status][1]} · {run_text.fmt_elapsed(elapsed)}"
    body = card_ui.md(body_md or "（无输出）")
    if footer_md:
        body.append(card_ui.note(footer_md))
    icon = {"done": "✅", "error": "❌", "incomplete": "⚠️", "stopped": "⏹"}[status]
    return {
        "head": card_ui.header(status, title, tags=_header_tags(model, effort)),
        "summary": card_ui.with_icon(icon, card_ui.summary_text(body_md) or card_ui.STATUS_STYLES[status][1]),
        "lead": _process_panel(panel_title, tools_full, process_text),
        "body": body,
    }


def assemble(parts: dict) -> dict:
    return card_ui.card(parts["lead"] + parts["body"], head=parts["head"], summary=parts["summary"])


def _split_usage_footer(text: str) -> tuple[str, str]:
    """把 run_text.format_usage_footer 拼在末尾的「— 📊 上下文 …」拆出来，单独做成灰色小字。"""
    marker = "\n\n— 📊"
    i = text.rfind(marker)
    if i < 0:
        return text, ""
    return text[:i], text[i + 2 :].strip()
