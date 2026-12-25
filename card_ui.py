"""Card JSON 2.0 零件：标题栏（状态色）、摘要、折叠面板、表格、指标卡、下拉框。

全是纯函数，只拼 dict，不发请求、不签名。发送 / 签名 / v1 降级在 feishu_client 里做：
回调值（按钮、下拉框的 `behaviors[].value`）在这里写成**未签名**的 dict，
`FeishuClient._protect_card_elements` 发出去之前按消息 id 统一签名。

开关：
  LARK_CARD_HEADER=0   关掉任务卡顶上的状态色标题栏（默认开）
"""

from __future__ import annotations

import copy
import os
import re
from collections.abc import Iterable
from typing import Any

from lark_md import normalize_lark_md

# 飞书 markdown 元素长度上限约 3000 字符，保守取 2800
MD_CHUNK = 2800

# 任务卡状态 → (标题栏颜色, 默认标题)
STATUS_STYLES: dict[str, tuple[str, str]] = {
    "running": ("blue", "⏳ 运行中"),
    "done": ("green", "✅ 已完成"),
    "error": ("red", "❌ 出错了"),
    "incomplete": ("orange", "⚠️ 没跑完"),
    "stopped": ("grey", "⏹ 已停止"),
    "queued": ("wathet", "⏳ 排队中"),
    "ask": ("orange", "❓ 等你回答"),
    "answered": ("green", "✅ 已回答"),
    "expired": ("grey", "⌛ 已失效"),
}


def headers_enabled() -> bool:
    raw = (os.getenv("LARK_CARD_HEADER", "1") or "1").strip().lower()
    return raw not in ("0", "false", "off", "no")


def plain(text: str) -> dict:
    return {"tag": "plain_text", "content": text}


def header(status: str, title: str = "", *, tags: Iterable[str] = (), force: bool = False) -> dict | None:
    """状态色标题栏。LARK_CARD_HEADER=0 时返回 None（force=True 的提问卡除外）。"""
    if not force and not headers_enabled():
        return None
    color, default_title = STATUS_STYLES.get(status, ("default", ""))
    h: dict[str, Any] = {"title": plain(title or default_title), "template": color}
    tag_list = [{"tag": "text_tag", "text": plain(t[:20]), "color": "neutral"} for t in tags if t][:3]
    if tag_list:
        h["text_tag_list"] = tag_list
    return h


_MD_STRIP = [
    (re.compile(r"```[\s\S]*?```"), " "),
    (re.compile(r"`([^`\n]*)`"), r"\1"),
    (re.compile(r"!\[[^\]]*\]\([^)]*\)"), ""),
    (re.compile(r"\[([^\]]+)\]\([^)]*\)"), r"\1"),
    (re.compile(r"<[^>]+>"), ""),
    (re.compile(r"[*_~#>|]+"), ""),
]


def summary_text(text: str, limit: int = 60) -> str:
    """把一段 markdown 压成会话列表里那一行预览：去格式、取第一行有字的、截断。"""
    s = text or ""
    for pat, rep in _MD_STRIP:
        s = pat.sub(rep, s)
    for line in s.splitlines():
        line = re.sub(r"^\s*([-+]|\d+[.)、])\s+", "", line).strip()
        line = re.sub(r"\s+", " ", line)
        if line and not set(line) <= set("-—=·.…"):
            return line if len(line) <= limit else line[: limit - 1] + "…"
    return ""


def with_icon(icon: str, text: str) -> str:
    """文案自己已经带着这个图标开头，就不再加一个。"""
    return text if text.startswith(icon) else f"{icon} {text}"


def md_chunks(content: str, size: int = MD_CHUNK) -> list[str]:
    """按行把长 markdown 切成不超过 size 的若干段；单行超长就硬切。"""
    if len(content) <= size:
        return [content]
    chunks: list[str] = []
    cur = ""
    for line in content.split("\n"):
        if len(line) > size:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.extend(line[i : i + size] for i in range(0, len(line), size))
            continue
        if len(cur) + len(line) + 1 > size:
            if cur:
                chunks.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        chunks.append(cur)
    return chunks


def md(content: str, *, continued_label: bool = True, **attrs) -> list[dict]:
    """一段 markdown → 1..n 个 markdown 元素（超长自动分段，后续段带「续 N」）。"""
    content = normalize_lark_md(content or "")
    out = []
    for i, chunk in enumerate(md_chunks(content)):
        if i > 0 and continued_label:
            chunk = f"**（续 {i}）**\n\n{chunk}"
        out.append({"tag": "markdown", "content": chunk, **attrs})
    return out


def note(content: str) -> dict:
    """灰色小字一行（备注 / 计时 footer）。"""
    return {
        "tag": "markdown",
        "text_size": "notation",
        "content": normalize_lark_md(f"<font color='grey'>{content}</font>"),
    }


def plain_line(text: str, *, size: str = "notation", color: str = "grey", lines: int = 0) -> dict:
    """一行纯文本（不解析 markdown，所以不用转义）。lines>0 时超出的行用「…」截掉。"""
    t: dict[str, Any] = {"tag": "plain_text", "content": text, "text_size": size, "text_color": color}
    if lines > 0:
        t["lines"] = lines
    return {"tag": "div", "text": t}


_MD_INLINE = re.compile(r"\*\*|`|<[^>]+>")


def md_to_plain(line: str) -> str:
    """把一行带 **加粗** / `代码` / <font> 的 markdown 去掉格式符，给 plain_line 用。"""
    return _MD_INLINE.sub("", line or "").strip()


def hr() -> dict:
    return {"tag": "hr"}


def panel(title_md: str, elements: list[dict], *, expanded: bool = False) -> dict:
    """折叠面板。title_md 是标题栏里的一行 markdown。"""
    return {
        "tag": "collapsible_panel",
        "expanded": expanded,
        "header": {
            "title": {"tag": "markdown", "content": normalize_lark_md(title_md)},
            "vertical_align": "center",
            "icon": {"tag": "standard_icon", "token": "down-small-ccm_outlined", "size": "16px 16px"},
            "icon_position": "right",
            "icon_expanded_angle": -180,
        },
        "border": {"color": "grey", "corner_radius": "5px"},
        "vertical_spacing": "4px",
        "padding": "4px 8px 4px 8px",
        "elements": elements or [{"tag": "markdown", "content": "（空）"}],
    }


def text_panel(title_md: str, content: str, *, expanded: bool = False) -> dict:
    return panel(title_md, md(content), expanded=expanded)


def button(
    text: str,
    value: dict | None = None,
    *,
    type: str = "default",
    size: str = "small",
    name: str = "",
    confirm: tuple[str, str] | None = None,
    url: str = "",
) -> dict:
    """按钮。value 走回调（未签名，发出去前统一签）；url 走打开链接。"""
    b: dict[str, Any] = {"tag": "button", "text": plain(text), "type": type, "size": size}
    if name:
        b["name"] = name
    if url:
        b["behaviors"] = [{"type": "open_url", "default_url": url}]
    elif value is not None:
        b["value"] = value
        b["behaviors"] = [{"type": "callback", "value": value}]
    if confirm:
        b["confirm"] = {"title": plain(confirm[0]), "text": plain(confirm[1])}
    return b


def button_row(buttons: list[dict], *, flow: bool = True) -> dict:
    return {
        "tag": "column_set",
        "flex_mode": "flow" if flow else "none",
        "horizontal_spacing": "8px",
        "columns": [{"tag": "column", "width": "auto", "elements": [b]} for b in buttons],
    }


def footer_row(footer_md: str, right: dict | None = None) -> dict:
    """左边灰色小字（计时），右边一个按钮（停止）。没按钮就只是一行小字。"""
    if right is None:
        return note(footer_md)
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "8px",
        "columns": [
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "vertical_align": "center",
                "elements": [note(footer_md)],
            },
            {"tag": "column", "width": "auto", "vertical_align": "center", "elements": [right]},
        ],
    }


def select(
    options: list[tuple[str, str]],
    value: dict,
    *,
    placeholder: str = "请选择",
    initial: str = "",
    name: str = "",
    width: str = "fill",
) -> dict:
    """下拉单选。options=[(显示文字, 选项值)]；选中后回调带 action.option=选项值。"""
    el: dict[str, Any] = {
        "tag": "select_static",
        "placeholder": plain(placeholder),
        "width": width,
        "options": [{"text": plain(label[:60]), "value": str(v)} for label, v in options],
        "behaviors": [{"type": "callback", "value": value}],
    }
    if name:
        el["name"] = name
    if initial and any(str(v) == initial for _, v in options):
        el["initial_option"] = initial
    return el


def kpi_row(items: list[tuple[str, str, str, str]]) -> dict:
    """一排指标卡。items=[(标题, 数字, 小字说明, 颜色)]，颜色用 Lark 的 font color 名。"""
    cols = []
    for title, value, sub, color in items:
        els = [
            {"tag": "markdown", "text_size": "notation", "content": f"<font color='grey'>{title}</font>"},
            {
                "tag": "markdown",
                "text_size": "heading",
                "content": f"**<font color='{color or 'default'}'>{value}</font>**" if color else f"**{value}**",
            },
        ]
        if sub:
            els.append(
                {
                    "tag": "markdown",
                    "text_size": "notation",
                    "content": normalize_lark_md(f"<font color='grey'>{sub}</font>"),
                }
            )
        cols.append(
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "background_style": "grey",
                "padding": "6px 8px 6px 8px",
                "vertical_spacing": "2px",
                "elements": els,
            }
        )
    return {
        "tag": "column_set",
        "flex_mode": "bisect" if len(cols) > 2 else "none",
        "horizontal_spacing": "8px",
        "columns": cols,
    }


def table(columns: list[dict], rows: list[dict], *, page_size: int = 10) -> dict:
    """表格。columns=[{"name","display_name","data_type",...}]，rows=[{name: 值}]。"""
    return {
        "tag": "table",
        "page_size": max(1, min(page_size, 10)),
        "row_height": "low",
        "header_style": {"background_style": "grey", "bold": True, "text_align": "left", "text_size": "normal"},
        "columns": columns,
        "rows": rows,
    }


def col(name: str, display: str, data_type: str = "text", **extra) -> dict:
    return {"name": name, "display_name": display, "data_type": data_type, "horizontal_align": "left", **extra}


def tag_cell(text: str, color: str) -> list[dict]:
    """options 类型单元格：一个彩色标签。"""
    return [{"text": text, "color": color}]


# Lark 一张卡里的表格有数量上限，超了整张卡被拒（230099 / ErrCode 11310 "card table
# number over limit"）。官方文档只写了「单个富文本组件最多四个表格」；12-21 实测一张卡
# 4 个 markdown 表格能过、8 个被拒。所以被拒之后只留 4 个，其余降成代码块。
TABLE_LIMIT = 4
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$")
_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")


def is_table_limit_error(err: BaseException) -> bool:
    """Lark 因为表格太多拒收这张卡：重发同样内容没用，要先减表格。"""
    return "table number over limit" in str(err)


def limit_md_tables(content: str, budget: int) -> tuple[str, int]:
    """一段 markdown 里的表格最多留 budget 个，其余包进代码块（等宽、原样可读）。

    返回 (新内容, 剩余额度)。代码块里本来就不渲染成表格的不算。"""
    lines = content.split("\n")
    out: list[str] = []
    in_fence = False
    i = 0
    while i < len(lines):
        line = lines[i]
        if _FENCE_RE.match(line):
            in_fence = not in_fence
        elif (
            not in_fence
            and "|" in line
            and i + 1 < len(lines)
            and "|" in lines[i + 1]
            and _TABLE_SEP_RE.match(lines[i + 1])
        ):
            j = i + 2
            while j < len(lines) and lines[j].strip() and "|" in lines[j]:
                j += 1
            if budget > 0:
                budget -= 1
                out.extend(lines[i:j])
            else:
                out.extend(["```", *lines[i:j], "```"])
            i = j
            continue
        out.append(line)
        i += 1
    return "\n".join(out), budget


def cap_tables(card: dict, keep: int = TABLE_LIMIT) -> dict:
    """整张卡的表格只留 keep 个（返回新卡，不动原卡）。

    明面上的正文先占额度，折叠面板（「过程」）里的后算：被降成代码块的优先是过程区。
    table 组件（/all 的服务器状态）降不了，直接从额度里扣。"""
    card = copy.deepcopy(card)
    outer: list[dict] = []
    inner: list[dict] = []
    components = 0

    def walk(node: Any, in_panel: bool) -> None:
        nonlocal components
        if isinstance(node, list):
            for item in node:
                walk(item, in_panel)
            return
        if not isinstance(node, dict):
            return
        tag = node.get("tag")
        if tag == "table":
            components += 1
            return
        if tag == "markdown" and isinstance(node.get("content"), str):
            (inner if in_panel else outer).append(node)
        for key, child in node.items():
            if key not in ("value", "behaviors", "options", "chart_spec"):
                walk(child, in_panel or tag == "collapsible_panel")

    walk((card.get("body") or {}).get("elements") or [], False)
    budget = max(0, keep - components)
    for el in outer + inner:
        el["content"], budget = limit_md_tables(el["content"], budget)
    return card


def chart(spec: dict, *, aspect_ratio: str = "16:9") -> dict:
    return {"tag": "chart", "aspect_ratio": aspect_ratio, "chart_spec": spec}


def card(elements: list[dict], *, head: dict | None = None, summary: str = "") -> dict:
    """拼一张完整的 2.0 卡片。"""
    c: dict[str, Any] = {"schema": "2.0"}
    config: dict[str, Any] = {"update_multi": True}
    if summary:
        config["summary"] = {"content": summary[:100]}
    c["config"] = config
    if head:
        c["header"] = head
    c["body"] = {"elements": elements}
    return c


def iter_elements(node: Any):
    """深度遍历卡片里所有元素 dict（不进回调 value）。"""
    if isinstance(node, list):
        for item in node:
            yield from iter_elements(item)
        return
    if not isinstance(node, dict):
        return
    if "tag" in node:
        yield node
    for key, child in node.items():
        if key in ("value", "behaviors", "options", "rows", "chart_spec"):
            continue
        yield from iter_elements(child)


def flatten_text(elements: list[dict]) -> str:
    """把一组元素里的 markdown / 纯文本拼回一段文字（文本快照、降级用）。"""
    out = []
    for el in iter_elements(elements):
        tag = el.get("tag")
        if tag == "markdown":
            c = (el.get("content") or "").strip()
            if c:
                out.append(c)
        elif tag == "div":
            c = ((el.get("text") or {}).get("content") or "").strip()
            if c:
                out.append(c)
    return "\n".join(out)


def table_markdown(el: dict) -> str:
    """表格降级成 markdown 列表（v1 卡片不认 table）。"""
    cols = el.get("columns") or []
    lines = []
    for row in el.get("rows") or []:
        cells = []
        for c in cols:
            v = row.get(c.get("name"))
            if isinstance(v, list):
                v = "、".join(str(x.get("text", x)) if isinstance(x, dict) else str(x) for x in v)
            if v not in (None, ""):
                cells.append(f"{c.get('display_name', c.get('name'))}：{v}")
        if cells:
            lines.append("- " + "　".join(cells))
    return "\n".join(lines)
