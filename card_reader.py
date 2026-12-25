"""把读回来的卡片 JSON（2.0 / 1.0 都有）还原成给 agent 看的文字。

`im/v1/messages` 默认不给卡片正文，带上 `card_msg_content_type=user_card_content` 才返回发送时
那份 JSON，而且是**更新后**的最新内容（文档只在 open.feishu.cn 写了，2026-12-25 两边都实测：
16 个群 1255 张卡，自己的、别的 bot 的、真人转发进来的都读得到）。
"""

from __future__ import annotations

import re

from card_ui import table_markdown
from lark_md import _WORD_JOINER

# 还没内容的占位卡
_LOADING = ("⏳ 思考中...", "⏳ 思考中")
# 任务卡的「过程」面板：几十条工具命令，搬进别人的上下文只是占地方。
# 「停止前的进度」「出错前的进度」这类要留着：那种卡片的结果就在里面。
_SKIP_PANEL = "🔍 过程"
_FONT_RE = re.compile(r"</?font\b[^>]*>")
_CONTINUED_RE = re.compile(r"^\*\*（续 \d+）\*\*\n+")


def is_loading(text: str) -> bool:
    return (text or "").strip() in _LOADING


def card_text(card: dict) -> str:
    """卡片标题 + 正文；一个字都认不出来返回空串。"""
    if not isinstance(card, dict):
        return ""
    title = _content((card.get("header") or {}).get("title"))
    body = "\n".join(_walk(_elements(card)))
    return "\n".join(x for x in (f"【{title}】" if title else "", body) if x)


def _elements(card: dict) -> list:
    body = card.get("body")
    els = (body.get("elements") if isinstance(body, dict) else None) or card.get("elements")
    if not els and isinstance(card.get("i18n_elements"), dict):
        els = next((v for v in card["i18n_elements"].values() if v), None)
    return els if isinstance(els, list) else []


def _content(node) -> str:
    """{"tag": "plain_text"/"lark_md"/"markdown", "content": …} → 干净的文字。"""
    text = node.get("content") if isinstance(node, dict) else ""
    if not isinstance(text, str):
        return ""
    # 发送时为了躲网关拦截插进去的不可见字符要拿掉，不然 agent 抄走的命令跑不了
    return _FONT_RE.sub("", _CONTINUED_RE.sub("", text)).replace(_WORD_JOINER, "").strip()


def _walk(elements) -> list[str]:
    out: list[str] = []
    for el in elements if isinstance(elements, list) else []:
        if isinstance(el, dict):
            out.extend(x for x in _element(el) if x)
    return out


def _element(el: dict) -> list[str]:
    tag = el.get("tag")
    if tag in ("markdown", "plain_text", "lark_md"):
        return [_content(el)]
    if tag in ("div", "checker"):
        fields = [_content(f.get("text")) for f in el.get("fields") or [] if isinstance(f, dict)]
        return [_content(el.get("text")), *fields]
    if tag == "table":
        return [table_markdown(el)]
    if tag == "collapsible_panel":
        title = _content((el.get("header") or {}).get("title"))
        return [] if title.startswith(_SKIP_PANEL) else [title, *_walk(el.get("elements"))]
    # 其余都当容器：分栏、表单、备注……按钮和图片里没有要看的字
    return _walk(el.get("columns") or el.get("elements"))
