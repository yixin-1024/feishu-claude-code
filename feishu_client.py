"""
飞书 API 异步封装。

卡片渲染模式由 LARK_CARD_MODE 统一控制（v1 / v2 / cardkit，缺省 v2）：
  v2（默认）  → Card JSON 2.0 + patch 逐步整卡更新，简单可靠，线上主路径。
  v1          → Card JSON v1 降级兜底；Lark 2.0 渲染服务故障时的保命路径。
  cardkit     → CardKit 流式卡，客户端本地打字机 + 增量推送更顺滑。按 message_id
               在 FeishuClient 内部路由——只有 loading=True 的占位卡建成流式卡，
               后续 update_card / update_card_with_buttons 自动走 CardKit；失败
               自动回退 PATCH/文本/outbox，不丢结果。
向后兼容：LARK_CARD_MODE 未设时回退旧开关 LARK_CARD_STREAMING=1→cardkit、
LARK_CARD_SCHEMA=1.0→v1。
"""

import asyncio
import copy
import json
import os
import re
import tempfile
import time
import uuid

import lark_oapi as lark
from lark_oapi.api.contact.v3 import BatchUserRequest
from lark_oapi.api.im.v1.model import (
    CreateMessageRequest,
    CreateMessageRequestBody,
    GetMessageRequest,
    ListMessageRequest,
    PatchMessageRequest,
    PatchMessageRequestBody,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
)

import outbox
from card_security import sign_action_value
from lark_md import normalize_lark_md


class FeishuApiError(RuntimeError):
    """飞书 API 返回非成功码。携带结构化 code，供 _retry_with_backoff 判定是否可重试。

    str() 输出沿用旧的 "<action>: <code> <msg>" 格式，对现有 except/日志零影响。
    """

    def __init__(self, action: str, code, msg: str):
        self.code = code
        self.msg = msg
        super().__init__(f"{action}: {code} {msg}")


# ── 帖子正文里的 <at> 按字面显示，不让它变成真 @ ─────────────────
# Lark 会把 post 的 text 元素里的 `<at …>…</at>` 解析成真 @。2026-12-22 实测：
# user_id= / open_id= / id=、带不带引号、属性前后有空格都认；缺 `</at>` 的开标签会一路
# 吞到后面第一个 `</at>`；大写 <AT> 不认。
# 帖子正文贴的是 agent 写的提示词 / 指令原文，里面的 <at> 只是在教子 agent 怎么 @ 人，
# 贴出来却会把那个人（或别的 bot）真叫起来：12-22 派活顶楼就这样提前唤醒了审稿 bot。
# 要真 @ 人走 mention_open_id（单独的 at 元素），不靠正文。
_AT_PAIR_RE = re.compile(r"<at\b([^<>]*)>([^<]*)</at>")
_AT_OPEN_RE = re.compile(r"<at\b([^<>]*)>")
_AT_ID_RE = re.compile(r"""\b(?:user_id|open_id|union_id|ids?|email)\s*=\s*["']?([^"'\s>]+)""")
_AT_LEFTOVER_RE = re.compile(r"<(?=/?at(?:[\s>/]|$))")


def _at_ids(attrs: str) -> list[str]:
    got = _AT_ID_RE.search(attrs or "")
    return [i for i in got.group(1).split(",") if i] if got else []


def literal_at_text(text: str, only_ids: set | None = None) -> str:
    """把文本里的 <at> 标签换成纯文字「@名字」，发出去不会 @ 到任何人。

    成对的标签取里面的名字，没写名字就用 id；落单的开标签同样处理；落单的 `</at>`、
    被截断的半个标签把 `<` 换成全角，Lark 认不出来。没有 <at 的文本原样返回。

    only_ids：只动 @ 这几个 id 的标签，其余的 @ 原样留着（卡片里个别 id 无效时用）。
    """
    if not text or "<" not in text or "at" not in text:
        return text

    def plain(m: "re.Match") -> str:
        ids = _at_ids(m.group(1))
        if only_ids is not None and not only_ids.intersection(ids):
            return m.group(0)
        name = (m.group(2) if m.re is _AT_PAIR_RE else "").strip() or ",".join(ids)
        # 名字和 id 都没有（不像是在 @ 人）：内容留着，只把 `<` 换成全角
        return f"@{name}" if name else m.group(0).replace("<", "＜")

    out = _AT_PAIR_RE.sub(plain, text)
    out = _AT_OPEN_RE.sub(plain, out)
    return out if only_ids is not None else _AT_LEFTOVER_RE.sub("＜", out)


def defuse_at_text(text: str) -> str:
    """原文一个字不改，只把 <at> 标签的 `<` 换成全角：照样看得出写的是什么，但 Lark 认不出来。

    给「只是展示给人看」的原文用（卡片过程区里的命令、工具入参）：那里从来不该 @ 到人。
    12-22 一条命令里带了示例 `<at user_id="ou_…">`，整张卡从那一步起每次更新都被拒，
    定格在「运行中」。
    """
    if not text or "<" not in text or "at" not in text:
        return text
    return _AT_LEFTOVER_RE.sub("＜", text)


# 卡片里 @ 了一个 Lark 不认的 id（示例里的占位 id、别的应用下的 open_id、离职的人…），
# 整张卡被拒：230099 / ErrCode 100290 "there is an invalid user resource (at/person) in
# your card; ErrorValue: <那个 id>"。原样重发必然再被拒，要先把那个 @ 降成纯文字。
_INVALID_AT_VALUE_RE = re.compile(r"ErrorValue:\s*([^;]*);")


def _is_invalid_at_error(err: BaseException) -> bool:
    s = str(err)
    return "ErrCode: 100290" in s or "invalid user resource" in s


def _invalid_at_value(err: BaseException) -> str:
    m = _INVALID_AT_VALUE_RE.search(str(err))
    return m.group(1).strip() if m else ""


def defuse_card_ats(card: dict, only_ids: set | None = None) -> dict:
    """整张卡 markdown 里的 @ 降成纯文字（返回新卡，不动原卡）。only_ids 同 literal_at_text。"""
    import card_ui

    card = copy.deepcopy(card)
    for el in card_ui.iter_elements((card.get("body") or {}).get("elements") or []):
        if el.get("tag") == "markdown" and isinstance(el.get("content"), str):
            el["content"] = literal_at_text(el["content"], only_ids)
    return card


def _err_desc(e: BaseException) -> str:
    """异常的可读描述。

    httpx 的超时/连接类异常（ReadTimeout / ConnectTimeout / ConnectError …）str() 是空串，
    只打 {e} 会得到 "重试: " 这种看不出所以然的日志，必须带上类名。
    """
    if isinstance(e, json.JSONDecodeError) and e.pos == 0:
        # SDK 解析空 body：多半是网关 403 拦了内容（见 lark_md._defang_waf），重试没用
        return f"JSONDecodeError（飞书回了空响应，多为网关 WAF 拦截内容）: {e}"
    text = str(e)
    return f"{type(e).__name__}: {text}" if text else type(e).__name__


def _dedup_id() -> str:
    """一次发送的去重 id（Lark 的 uuid 参数）：同一个 id 一小时内最多发出一条消息，
    重复的请求直接拿回第一条的 message_id。

    每次「逻辑上的一次发送」取一个，重试时原样带上。不带的话，请求其实已经到了 Lark、
    只是回包丢了（读超时 / 2200 网关超时）再重试，就会多出一条一模一样的消息；
    占位卡多出来的那张没人更新，会一直停在「思考中」。12-25 实测：同一个 id 连发 4 次，
    话题里只有 1 条，4 次返回的 message_id 相同。
    """
    return uuid.uuid4().hex


def _load_non_retryable_codes() -> frozenset:
    """不可重试的错误码集合。

    默认含 99991403（Lark 发送额度耗尽）——这类错误重试只会白烧 2~3 倍额度，
    应立即放弃并转 outbox。可用 LARK_NO_RETRY_CODES="99991403,230020" 覆盖。
    """
    raw = os.getenv("LARK_NO_RETRY_CODES", "").strip()
    if not raw:
        return frozenset({99991403})
    codes = set()
    for tok in raw.replace("，", ",").split(","):
        tok = tok.strip()
        if tok.isdigit():
            codes.add(int(tok))
    return frozenset(codes or {99991403})


NON_RETRYABLE_CODES = _load_non_retryable_codes()

# 目标消息已经没了（被撤回 / 话题被删）：重试、换个方式再发都没有意义。
# 不受 LARK_NO_RETRY_CODES 覆盖影响，永远短路。12-18 18 点一个话题被删，
# 一小时里对着它 patch/回退了 76 次。
MESSAGE_GONE_CODES = frozenset(
    {
        230011,  # 消息已撤回
        230110,  # 消息已删除
        232009,  # 群已解散
    }
)

# 原样重发必然还是这个结果的错（文档给的处理办法都是「改内容 / 补权限」），不重试。
PERMANENT_CODES = frozenset(
    {
        230022,  # 内容含敏感信息
        230025,  # 消息体太长
        230027,  # 没有权限做这个操作
        230028,  # 没过数据防泄漏审查
        230031,  # 发出超过 14 天的消息不能再改
        99991672,  # 应用没开通这个接口要的权限
    }
)

# 撞上「单条消息更新太频繁」后每次重试前等多久（秒）。它要停一阵才放行：以前按 0.5 / 1 / 2 秒
# 连试，110 次里 103 次四次全败；停 30 秒以上的都恢复了。
_MESSAGE_LIMIT_DELAYS = (3.0, 8.0, 20.0)


# 读消息时带上它，卡片消息才返回正文（发送时的 JSON、更新后的最新内容），见 card_reader
_CARD_CONTENT = "user_card_content"


def _is_table_limit_error(err: BaseException) -> bool:
    import card_ui

    return card_ui.is_table_limit_error(err)


def is_message_gone(err: BaseException) -> bool:
    """飞书报「消息已撤回」：这条卡片 / 消息不在了，后续推送应该直接停。"""
    code = getattr(err, "code", None)
    if code is None:
        return "was withdrawn" in str(err)
    try:
        return int(code) in MESSAGE_GONE_CODES
    except (TypeError, ValueError):
        return False


def is_message_rate_limited(err: BaseException) -> bool:
    """同一条消息更新得太频繁（230020 的一种；另一种是整个群的限频，隔一两秒就过）。"""
    return getattr(err, "code", None) == 230020 and "single message" in str(err)


def _card_mode() -> str:
    """统一卡片渲染模式：v1 / v2 / cardkit（缺省 v2）。

    优先读 LARK_CARD_MODE：
      v1            → Card JSON v1（降级兜底，线上保命）
      v2            → Card JSON 2.0 + PATCH 整卡更新（默认，最稳）
      cardkit       → CardKit 流式卡（客户端打字机，失败回退 PATCH/文本/outbox）
    LARK_CARD_MODE 未设时，回退到旧的两个布尔开关（向后兼容）：
      LARK_CARD_STREAMING=1 → cardkit；LARK_CARD_SCHEMA=1.0 → v1；否则 v2。
    """
    raw = (os.getenv("LARK_CARD_MODE", "") or "").strip().lower()
    if raw in ("v1", "1", "1.0"):
        return "v1"
    if raw in ("v2", "2", "2.0"):
        return "v2"
    if raw in ("cardkit", "streaming", "stream", "kit"):
        return "cardkit"
    # 未显式设置 LARK_CARD_MODE → 回退旧开关
    if (os.getenv("LARK_CARD_STREAMING", "") or "").strip() in ("1", "true", "on", "yes"):
        return "cardkit"
    if (os.getenv("LARK_CARD_SCHEMA", "2.0") or "2.0").strip() in ("1", "1.0", "v1"):
        return "v1"
    return "v2"


def _streaming_enabled() -> bool:
    """是否启用 CardKit 流式卡片（默认否，走 PATCH）。"""
    return _card_mode() == "cardkit"


def _sanitize_filename(name: str) -> str:
    """把不安全的字符替换成下划线，保留 CJK/字母数字/常见标点。截断到 100 字符。"""
    safe_chars = "-_.() "
    cleaned = "".join(c if c.isalnum() or c in safe_chars else "_" for c in name)
    cleaned = cleaned.strip()
    return cleaned[:100] or "file"


# ── 卡片 schema 兼容层 ────────────────────────────────────────
# 调用方一律按 Card JSON 2.0 构造卡片；当 Lark 的 2.0 渲染服务故障
# （报 230099 Failed to create card content / Server Internal Error）时，
# 设 LARK_CARD_MODE=v1 即可把卡片临时降级成 v1 schema 顶着，
# 等官方修好 2.0 再切回 v2（默认），业务代码零改动。


def _use_v1_card() -> bool:
    """是否把卡片降级成 v1 schema（默认否，用 2.0）"""
    return _card_mode() == "v1"


def _callback_value(el: dict):
    """2.0 交互元素的回调值：优先 value，没有就取 behaviors 里 callback 的 value。"""
    if isinstance(el.get("value"), dict):
        return el["value"]
    for behavior in el.get("behaviors", []) or []:
        if behavior.get("type") == "callback" and isinstance(behavior.get("value"), dict):
            return behavior["value"]
    return None


def _downgrade_button(btn: dict) -> dict:
    """Card 2.0 button → v1 button（保留 value 供点击回调 action.value 读取）"""
    out = {
        "tag": "button",
        "text": btn.get("text", {"tag": "plain_text", "content": ""}),
        "type": btn.get("type", "default"),
    }
    if out["type"] not in ("default", "primary", "danger"):
        out["type"] = "primary" if "primary" in out["type"] else ("danger" if "danger" in out["type"] else "default")
    if "size" in btn:
        out["size"] = btn["size"]
    value = _callback_value(btn)
    if value is not None:
        out["value"] = value
    for behavior in btn.get("behaviors", []) or []:
        if behavior.get("type") == "open_url" and behavior.get("default_url"):
            out["url"] = behavior["default_url"]
    if "confirm" in btn:
        out["confirm"] = btn["confirm"]
    return out


def _downgrade_select(sel: dict) -> dict:
    out = {k: sel[k] for k in ("tag", "placeholder", "options", "initial_option") if k in sel}
    value = _callback_value(sel)
    if value is not None:
        out["value"] = value
    return out


# v1 能放进 action 行的交互元素
_V1_ACTION_TAGS = {"button", "select_static", "overflow", "date_picker", "picker_time", "picker_datetime"}


def _downgrade_action_item(el: dict) -> dict:
    return _downgrade_button(el) if el.get("tag") == "button" else _downgrade_select(el)


def _downgrade_element(el: dict) -> list:
    """把单个 2.0 元素降级成 0..n 个 v1 元素"""
    tag = el.get("tag")
    if tag == "markdown":
        return [{"tag": "div", "text": {"tag": "lark_md", "content": el.get("content", "")}}]
    if tag in _V1_ACTION_TAGS:
        return [{"tag": "action", "actions": [_downgrade_action_item(el)]}]
    if tag == "column_set":
        # v1 无 flow 列布局：列里的按钮 / 下拉收拢成一个 action 行，其余元素逐个降级
        actions, others = [], []
        for col in el.get("columns", []):
            for sub in col.get("elements") or []:
                if sub.get("tag") in _V1_ACTION_TAGS:
                    actions.append(_downgrade_action_item(sub))
                else:
                    others.extend(_downgrade_element(sub))
        result = list(others)
        if actions:
            result.append({"tag": "action", "actions": actions})
        return result
    if tag == "collapsible_panel":
        # v1 没有折叠面板：标题一行 + 内容平铺
        title = (((el.get("header") or {}).get("title") or {}).get("content") or "").strip()
        out = [{"tag": "div", "text": {"tag": "lark_md", "content": title}}] if title else []
        for sub in el.get("elements") or []:
            out.extend(_downgrade_element(sub))
        return out
    if tag in ("form", "interactive_container"):
        out = []
        for sub in el.get("elements") or []:
            out.extend(_downgrade_element(sub))
        return out
    if tag == "table":
        import card_ui

        text = card_ui.table_markdown(el)
        return [{"tag": "div", "text": {"tag": "lark_md", "content": text}}] if text else []
    if tag in (
        "chart",
        "person",
        "person_list",
        "input",
        "multi_select_static",
        "select_person",
        "multi_select_person",
        "checker",
        "select_img",
    ):
        return []  # v1 不认，降级时直接丢掉（v1 只是 2.0 故障时的保命模式）
    if tag == "hr":
        return [{"tag": "hr"}]
    if tag == "div" and isinstance(el.get("text"), dict):
        # 2.0 的 text_size / text_color v1 不认，只留内容和行数
        t = el["text"]
        keep = {k: t[k] for k in ("tag", "content", "lines") if k in t}
        return [{"tag": "div", "text": keep}]
    return [el]  # lark_md/img 等 v1 也认，原样保留


def _serialize_card(card: dict) -> str:
    """序列化卡片 dict；LARK_CARD_MODE=v1 时把 2.0 卡片降级成 v1"""
    if _use_v1_card():
        elements = (card.get("body") or {}).get("elements", [])
        v1_elements = []
        for el in elements:
            v1_elements.extend(_downgrade_element(el))
        v1 = {"config": {"wide_screen_mode": True}, "elements": v1_elements}
        head = card.get("header")
        if isinstance(head, dict) and head.get("title"):
            v1["header"] = {"title": head["title"], "template": head.get("template", "blue")}
        card = v1
    return json.dumps(card, ensure_ascii=False)


def _card_dict(content: str, loading: bool = False) -> dict:
    """
    构造卡片 Card JSON 2.0 dict（未序列化、未降级）。

    飞书卡片 markdown 元素有长度限制（约 3000 字符），
    超过限制时自动分段为多个 markdown 元素。
    """
    elements = []
    if loading:
        elements.append({"tag": "markdown", "content": "⏳ 思考中..."})
    else:
        content = normalize_lark_md(content)
        # 飞书 markdown 元素长度限制约 3000 字符，保守使用 2800
        MAX_CHUNK_SIZE = 2800

        if len(content) <= MAX_CHUNK_SIZE:
            # 内容不长，直接发送
            elements.append({"tag": "markdown", "content": content})
        else:
            # 内容过长，分段发送
            # 尝试按段落分割，避免在句子中间截断
            chunks = []
            current_chunk = ""

            # 按换行符分割
            lines = content.split("\n")

            for line in lines:
                # 如果单行就超过限制，强制截断
                if len(line) > MAX_CHUNK_SIZE:
                    # 先保存当前块
                    if current_chunk:
                        chunks.append(current_chunk)
                        current_chunk = ""

                    # 强制分割长行
                    for i in range(0, len(line), MAX_CHUNK_SIZE):
                        chunks.append(line[i : i + MAX_CHUNK_SIZE])
                    continue

                # 检查加上这行是否会超过限制
                if len(current_chunk) + len(line) + 1 > MAX_CHUNK_SIZE:
                    # 超过限制，保存当前块，开始新块
                    if current_chunk:
                        chunks.append(current_chunk)
                    current_chunk = line
                else:
                    # 未超过限制，追加到当前块
                    if current_chunk:
                        current_chunk += "\n" + line
                    else:
                        current_chunk = line

            # 保存最后一块
            if current_chunk:
                chunks.append(current_chunk)

            # 为每个块创建 markdown 元素
            for i, chunk in enumerate(chunks):
                # 第一块不加前缀，后续块加分段标记
                if i > 0:
                    chunk = f"**（续 {i}）**\n\n{chunk}"
                elements.append({"tag": "markdown", "content": chunk})

    return {"schema": "2.0", "body": {"elements": elements}}


def _corner_title_row(title: str, corner: str) -> dict:
    """卡片第一行：左边标题，右上角一行灰色小字（/all 的刷新时间）。"""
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
                "elements": [{"tag": "markdown", "content": normalize_lark_md(title)}],
            },
            {
                "tag": "column",
                "width": "auto",
                "vertical_align": "center",
                "elements": [
                    {
                        "tag": "markdown",
                        "text_align": "right",
                        "text_size": "notation",
                        "content": normalize_lark_md(f"<font color='grey'>{corner}</font>"),
                    }
                ],
            },
        ],
    }


def _select_from_buttons(buttons: list[dict], spec: dict) -> tuple[dict | None, list[dict]]:
    """把一组「run_cmd 同前缀」的按钮收成一个下拉框，剩下的按钮照旧。

    spec = {"prefix": "/model ", "placeholder": "切换模型", "initial": "/model opus",
            "keep": ["/model default"]}
    下拉框的回调值 = {"action": "run_cmd_select", "opts": [可选命令…], cid/profile/_cc_uid}，
    选中后 Lark 回调带 action.option（就是命令本身），dispatcher 核对在 opts 里才执行。
    少于 2 个可收的按钮时不做下拉，原样返回。
    """
    prefix = spec.get("prefix") or ""
    keep = set(spec.get("keep") or ())
    picked, rest = [], []
    for btn in buttons:
        value = btn.get("value") if isinstance(btn.get("value"), dict) else {}
        cmd = str(value.get("cmd") or "")
        if value.get("action") == "run_cmd" and prefix and cmd.startswith(prefix) and cmd not in keep:
            picked.append((btn, cmd))
        else:
            rest.append(btn)
    if len(picked) < 2:
        return None, buttons
    base = {k: v for k, v in picked[0][0]["value"].items() if k in ("cid", "profile", "_cc_uid")}
    value = {"action": "run_cmd_select", "opts": [cmd for _, cmd in picked], **base}
    import card_ui

    dropdown = card_ui.select(
        [(btn["text"], cmd) for btn, cmd in picked],
        value,
        placeholder=spec.get("placeholder") or "请选择",
        initial=spec.get("initial") or "",
    )
    return dropdown, rest


def _card_json(content: str, loading: bool = False) -> str:
    """生成卡片 JSON 字符串（默认 Card JSON 2.0；LARK_CARD_MODE=v1 时降级 v1）"""
    return _serialize_card(_card_dict(content, loading=loading))


class FeishuClient:
    def __init__(
        self,
        client: lark.Client,
        app_id: str = "",
        app_secret: str = "",
        domain: str = "https://open.feishu.cn",
        label: str = "",
    ):
        self.client = client
        self._app_id = app_id
        self._app_secret = app_secret
        self._domain = domain.rstrip("/")
        # bot/profile 标识，用于发送彻底失败时落 outbox 文件名
        self.label = label or (app_id[-6:] if app_id else "bot")
        self._bot_open_id: str | None = None
        # CardKit 流式卡登记表：message_id → {"card_id", "seq", "element_id"}。
        # 仅 LARK_CARD_MODE=cardkit 且 loading 占位卡才会登记；update_card 等据此
        # 决定走 CardKit 还是 PATCH。重启即丢，只服务进行中的 run。
        self._streaming_cards: dict[str, dict] = {}
        self._STREAMING_MAX = 200
        # interactive 卡片的最终文本快照（message_id → markdown 内容）。
        # thread_context 读历史时本 bot 的卡片优先用它：是没截断的原文，运行中的卡也是最新一帧。
        # 仅内存，重启就丢，丢了照样能从 Lark 读回来（见 card_reader）。
        self._card_text_cache: dict[str, str] = {}
        self._CARD_CACHE_MAX = 500  # 简单上限防止无界增长
        # 被 Lark 以「表格数超限」拒收过的卡片（见 _patch_capping_tables）
        self._table_capped: dict[str, None] = {}
        self._TABLE_CAPPED_MAX = 256
        # 被 Lark 以「卡片里有无效的 @」拒收过的卡片：message_id → 要降成纯文字的 id（None = 全部）
        self._at_defused: dict[str, set | None] = {}
        # open_id → 真实姓名 缓存（contact.v3.user.batch 解析结果）。
        # 命中缺失（外部用户 / 离职 / 缺权限）也写入空串，避免同一 id 反复打接口。
        # 仅内存，重启即丢；名字变更极低频，够用。thread_context 渲染话题历史时
        # 用它把 sender open_id 显示成"Lu Yixin"而不是"user_8b4782"。
        self._name_cache: dict[str, str] = {}
        self._NAME_CACHE_MAX = 2000
        # 收尾确认写延时（秒）：v2 静态卡终态 patch 后停一小会儿再补一次同内容，
        # 抵消飞书对紧邻两次 message patch 偶发乱序/合并导致完成态卡片停在流式快照
        # （带 `⏱ 计时`）不翻完成态的问题。见 update_card_final。<=0 关闭。
        try:
            self._FINAL_CONFIRM_DELAY = float(os.getenv("LARK_CARD_FINAL_CONFIRM_DELAY", "0.6") or "0.6")
        except ValueError:
            self._FINAL_CONFIRM_DELAY = 0.6

    def _signed_action_value(self, value: dict, message_id: str) -> dict:
        """Sign a callback value and bind it to its intended user + card message."""
        user_id = value.get("_cc_uid", "") if isinstance(value, dict) else ""
        return sign_action_value(value, self._app_secret, user_id=user_id, message_id=message_id)

    def _protect_card_elements(self, elements: list[dict], message_id: str) -> list[dict]:
        """Sign every callback value (buttons, dropdowns, form submits …) in an
        arbitrary Card JSON element tree."""
        protected = copy.deepcopy(elements)

        def visit(node):
            if isinstance(node, list):
                for item in node:
                    visit(item)
                return
            if not isinstance(node, dict):
                return
            if "tag" in node:
                raw = node.get("value") if isinstance(node.get("value"), dict) else None
                if raw is None:
                    for behavior in node.get("behaviors", []) or []:
                        if behavior.get("type") == "callback" and isinstance(behavior.get("value"), dict):
                            raw = behavior["value"]
                            break
                if isinstance(raw, dict):
                    signed = self._signed_action_value(raw, message_id)
                    # 2.0 按钮两处都写（老客户端读 value）；其它元素只改原本就有的字段
                    if node.get("tag") == "button" or isinstance(node.get("value"), dict):
                        node["value"] = signed
                    for behavior in node.get("behaviors", []) or []:
                        if behavior.get("type") == "callback":
                            behavior["value"] = signed
            for key, child in node.items():
                # Callback values are opaque business data, not Card JSON subtrees.
                if key != "value":
                    visit(child)

        visit(protected)
        return protected

    def _remember_card_text(self, message_id: str, content: str) -> None:
        """记下一张卡片的当前文本，给 thread_context 解析 bot 历史卡片用。"""
        if not message_id or not content:
            return
        # 朴素 FIFO 上限：超出就丢最早 1/4，避免无界内存增长
        if len(self._card_text_cache) >= self._CARD_CACHE_MAX:
            drop = max(1, self._CARD_CACHE_MAX // 4)
            for k in list(self._card_text_cache.keys())[:drop]:
                self._card_text_cache.pop(k, None)
        self._card_text_cache[message_id] = content

    def get_card_text(self, message_id: str) -> str:
        """查这条 interactive 消息 update_card 之后的最终文本（没有则空串）。"""
        return self._card_text_cache.get(message_id, "")

    def save_outbox(
        self, content: str, *, kind: str = "result", error: str = "", meta: dict | None = None
    ) -> str | None:
        """发送彻底失败时，把内容落到本 bot 的 outbox 文件，避免结果丢失。永不抛异常。"""
        return outbox.record(self.label, content, kind=kind, error=error, meta=meta)

    # ── CardKit 流式卡登记 ────────────────────────────────────
    def _register_streaming(self, message_id: str, card_id: str, element_id: str) -> None:
        if not message_id or not card_id:
            return
        if len(self._streaming_cards) >= self._STREAMING_MAX:
            for k in list(self._streaming_cards.keys())[: self._STREAMING_MAX // 4 or 1]:
                self._streaming_cards.pop(k, None)
        self._streaming_cards[message_id] = {"card_id": card_id, "seq": 0, "element_id": element_id}

    def _next_seq(self, message_id: str) -> tuple[str, str, int] | None:
        """取流式卡 (card_id, element_id, 递增后的 sequence)；非流式卡返回 None。"""
        st = self._streaming_cards.get(message_id)
        if not st:
            return None
        st["seq"] += 1
        return st["card_id"], st["element_id"], st["seq"]

    async def get_bot_open_id(self) -> str | None:
        """查询机器人自己的 open_id（首次调用时请求 /bot/v3/info 并缓存）。"""
        if self._bot_open_id:
            return self._bot_open_id

        def _fetch() -> str | None:
            import ssl
            import urllib.request

            ctx = ssl.create_default_context()
            token_body = json.dumps({"app_id": self._app_id, "app_secret": self._app_secret}).encode()
            token_req = urllib.request.Request(
                f"{self._domain}/open-apis/auth/v3/tenant_access_token/internal",
                data=token_body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(token_req, context=ctx, timeout=10) as r:
                token = json.loads(r.read())["tenant_access_token"]
            info_req = urllib.request.Request(
                f"{self._domain}/open-apis/bot/v3/info", headers={"Authorization": f"Bearer {token}"}
            )
            with urllib.request.urlopen(info_req, context=ctx, timeout=10) as r:
                data = json.loads(r.read())
            return (data.get("bot") or {}).get("open_id")

        try:
            self._bot_open_id = await asyncio.to_thread(_fetch)
        except Exception as e:
            print(f"[warn] 获取 bot open_id 失败: {e}", flush=True)
            return None
        return self._bot_open_id

    async def _retry_with_backoff(self, coro_func, max_retries: int = 3, initial_delay: float = 0.5):
        """
        执行异步操作，失败时指数退避重试。

        Args:
            coro_func: 返回 coroutine 的可调用对象
            max_retries: 最多重试次数（不包括首次尝试）；0 = 失败直接抛，由调用方记日志
            initial_delay: 初始延迟秒数

        Returns:
            操作结果

        Raises:
            最后一次尝试的异常
        """
        delay = initial_delay
        last_error = None
        op = getattr(coro_func, "__name__", "?").strip("_") or "?"

        for attempt in range(max_retries + 1):
            t_attempt = time.monotonic()
            try:
                return await coro_func()
            except Exception as e:
                last_error = e
                if max_retries <= 0:
                    raise
                # 额度耗尽等不可重试码：重试纯属白烧额度，立即放弃
                code = getattr(e, "code", None)
                if code is not None and code in MESSAGE_GONE_CODES:
                    print(f"[retry] 错误码 {code}：消息已撤回/不存在，不再重试", flush=True)
                    raise
                if code is not None and code in NON_RETRYABLE_CODES:
                    print(f"[retry] 错误码 {code} 不可重试（如额度耗尽），立即放弃: {e}", flush=True)
                    raise
                if code is not None and code in PERMANENT_CODES:
                    print(f"[retry] {op} 错误码 {code}，原样重发没用，不再重试: {e}", flush=True)
                    raise
                if _is_table_limit_error(e):
                    # 内容本身超限，原样重发必然再被拒：交给调用方减表格（_patch_capping_tables）
                    print(f"[retry] {op} 表格数超限，原样重发没用，不再重试", flush=True)
                    raise
                if _is_invalid_at_error(e):
                    # 同上：卡片里 @ 了 Lark 不认的 id，要先把它降成纯文字（_patch_capping_tables）
                    print(
                        f"[retry] {op} 卡片里有无效的 @（{_invalid_at_value(e) or '?'}），原样重发没用，不再重试",
                        flush=True,
                    )
                    raise
                # 带上是哪个 bot、这一次等了多久：13 个 bot 分属 Lark / 飞书两个域名，日志里只有
                # 「update 第 1 次失败: ConnectTimeout」的话，分不清是哪边的网络、卡了几秒。
                who = f"[{self.label}] " if getattr(self, "label", "") else ""
                took = f"（{time.monotonic() - t_attempt:.1f}s）"
                if attempt < max_retries:
                    if is_message_rate_limited(e):
                        delay = _MESSAGE_LIMIT_DELAYS[min(attempt, len(_MESSAGE_LIMIT_DELAYS) - 1)]
                    print(
                        f"[retry] {who}{op} 第 {attempt + 1} 次失败{took}，{delay:.1f}s 后重试: {_err_desc(e)}",
                        flush=True,
                    )
                    await asyncio.sleep(delay)
                    delay *= 2  # 指数退避
                else:
                    print(
                        f"[retry] {who}{op} 已达最大重试次数 {max_retries + 1}，放弃{took}: {_err_desc(e)}", flush=True
                    )

        raise last_error

    async def _patch_capping_tables(self, message_id: str, update, recap, *, max_retries: int = 3) -> None:
        """跑一次带重试的卡片 PATCH；Lark 嫌表格太多拒收时，让 recap() 把内容换成
        减过表格的版本（多出的降成代码块，见 card_ui.cap_tables）再发一次。

        不兜这一下的话收尾卡会停在「运行中」的最后一帧，结论另发一条没渲染的纯文本
        （12-21 GPT 一张 8 个表格的收尾卡就是这样）。被拒过的卡记下来，同一张卡之后的
        更新（心跳、收尾确认写）直接发减过的，不再每次先撞一回。

        卡片里 @ 了 Lark 不认的 id 被拒时同理（12-22 一张卡因此定格 4 分钟）：先把报出来的
        那个 id 的 @ 降成纯文字再发，还不行就把整张卡的 @ 全降掉。

        recap() = 按这张卡目前记下的毛病（_fix_card）重新渲染一遍。"""
        if message_id in self._table_capped or message_id in self._at_defused:
            recap()
        while True:
            try:
                await self._retry_with_backoff(update, max_retries=max_retries)
                return
            except Exception as e:
                # 每记一次毛病都往前走一步（表格只记一回；@ 最多 3 个 id，再不行全降），所以会停
                if not self._note_card_reject(message_id, e):
                    raise
                recap()

    def _note_card_reject(self, message_id: str, err: BaseException) -> bool:
        """卡片被拒：是能靠改内容救回来的毛病就记下来，返回 True（调用方重新渲染再发）。"""
        if _is_table_limit_error(err):
            if message_id in self._table_capped:
                return False
            print("[card] 表格数超限，多出的表格降成代码块后重发", flush=True)
            self._remember_bounded(self._table_capped, message_id, None)
            return True
        if _is_invalid_at_error(err):
            bad = _invalid_at_value(err)
            if message_id not in self._at_defused:
                ids = {bad} if bad else None
            else:
                ids = self._at_defused[message_id]
                if ids is None:
                    return False  # 整张卡的 @ 都降了还被拒：不是 @ 的问题，救不了
                ids = ids | {bad} if (bad and bad not in ids and len(ids) < 3) else None
            print(
                f"[card] 卡片里有无效的 @（{bad or '?'}），{'这个 id' if ids else '整张卡'}的 @ 降成纯文字后重发",
                flush=True,
            )
            self._at_defused.pop(message_id, None)
            self._remember_bounded(self._at_defused, message_id, ids)
            return True
        return False

    def _remember_bounded(self, book: dict, key: str, value) -> None:
        if len(book) >= self._TABLE_CAPPED_MAX:
            for k in list(book)[: self._TABLE_CAPPED_MAX // 4]:
                book.pop(k, None)
        book[key] = value

    def _fix_card(self, message_id: str, card: dict) -> dict:
        """按这张卡被拒时记下的毛病改内容：表格太多的减表格，@ 无效的降成纯文字。"""
        if message_id in self._table_capped:
            import card_ui

            card = card_ui.cap_tables(card)
        if message_id in self._at_defused:
            card = defuse_card_ats(card, self._at_defused[message_id])
        return card

    # ── 发送消息 ──────────────────────────────────────────────

    async def send_card_to_user(self, open_id: str, content: str = "", loading: bool = True) -> str:
        """向用户发送卡片消息，返回 message_id（带重试）。

        LARK_CARD_MODE=cardkit 且 loading 占位卡时，改建 CardKit 流式卡。
        """
        if loading and _streaming_enabled():
            try:
                return await self._create_streaming_card(open_id=open_id)
            except Exception as e:
                print(f"[cardkit] 创建流式卡失败，回退普通卡: {e}", flush=True)

        dedup = _dedup_id()

        async def _send():
            req = (
                CreateMessageRequest.builder()
                .receive_id_type("open_id")
                .request_body(
                    CreateMessageRequestBody.builder()
                    .receive_id(open_id)
                    .msg_type("interactive")
                    .content(_card_json(content, loading=loading))
                    .uuid(dedup)
                    .build()
                )
                .build()
            )
            resp = await self.client.im.v1.message.acreate(req)
            if not resp.success():
                raise FeishuApiError("发送卡片消息失败", resp.code, resp.msg)
            return resp.data.message_id

        mid = await self._retry_with_backoff(_send, max_retries=3)
        if not loading:
            self._remember_card_text(mid, content)
        return mid

    async def reply_card(self, message_id: str, content: str = "", loading: bool = True) -> str:
        """回复用户消息（卡片形式），触发通知。返回回复消息的 message_id（带重试）。

        LARK_CARD_MODE=cardkit 且 loading 占位卡时，改建 CardKit 流式卡。
        """
        if loading and _streaming_enabled():
            try:
                return await self._create_streaming_card(reply_to=message_id)
            except Exception as e:
                print(f"[cardkit] 创建流式卡失败，回退普通卡: {e}", flush=True)

        dedup = _dedup_id()

        async def _reply():
            req = (
                ReplyMessageRequest.builder()
                .message_id(message_id)
                .request_body(
                    ReplyMessageRequestBody.builder()
                    .msg_type("interactive")
                    .content(_card_json(content, loading=loading))
                    .uuid(dedup)
                    .build()
                )
                .build()
            )
            resp = await self.client.im.v1.message.areply(req)
            if not resp.success():
                raise FeishuApiError("回复卡片消息失败", resp.code, resp.msg)
            return resp.data.message_id

        mid = await self._retry_with_backoff(_reply, max_retries=3)
        if not loading:
            self._remember_card_text(mid, content)
        return mid

    async def update_card(self, message_id: str, content: str, *, card: dict | None = None, retry: bool = True):
        """更新已发送的卡片内容（带重试）。流式卡走 CardKit 增量推送，否则 PATCH。

        retry=False：运行中的帧用。失败直接抛，下一帧马上带着更新的内容来，重发的只会是旧内容。

        card：同内容的富卡片（card_ui.card 拼的，带标题栏 / 折叠面板 / 停止按钮）。
        给了就按它渲染，content 只进文本快照；流式卡不支持这些排版，仍推 content。
        """
        if card is not None and message_id not in self._streaming_cards:
            await self.patch_card(message_id, card, content, retry=retry)
            return
        if message_id in self._streaming_cards:
            await self._stream_update_text(message_id, content)
            self._remember_card_text(message_id, content)
            return

        async def _update():
            req = (
                PatchMessageRequest.builder()
                .message_id(message_id)
                .request_body(PatchMessageRequestBody.builder().content(_card_json(content, loading=False)).build())
                .build()
            )
            resp = await self.client.im.v1.message.apatch(req)
            if not resp.success():
                raise FeishuApiError("patch 卡片失败", resp.code, resp.msg)

        max_retries = 3 if retry else 0
        try:
            await self._retry_with_backoff(_update, max_retries=max_retries)
        except Exception as e:
            if not _is_invalid_at_error(e):
                raise
            print(f"[card] 卡片里有无效的 @（{_invalid_at_value(e) or '?'}），@ 降成纯文字后重发", flush=True)
            content = literal_at_text(content)
            await self._retry_with_backoff(_update, max_retries=max_retries)
        self._remember_card_text(message_id, content)

    async def update_card_final(self, message_id: str, content: str, *, card: dict | None = None):
        """卡片收尾：把内容钉成终态（完成/报错），抗飞书 patch 乱序。

        背景：v2 静态卡每次更新都是整卡 `apatch`，飞书对同一条消息「紧邻的两次
        patch」不保证应用顺序，偶发会把收尾这条 patch 排到最后一条流式/心跳 patch
        之前、或直接合并丢掉。结果：agent 已跑完（甚至已发了独立 ✅），卡片却停在
        带 `⏱ 2m42s` 计时 footer 的流式快照，不翻成完成态——即本次要修的 bug。

        修法：首次 patch 后停 `_FINAL_CONFIRM_DELAY` 秒再补一次同内容的确认写。
        此刻心跳已停、本 run 不再有其它 patch，确认写是飞书看到的最后一次写，稳定
        胜出；这次 patch 事件也顺带逼客户端重渲染（即便首次是纯客户端没刷新也兜住）。
        cardkit 流式卡本身用 sequence 号保序，不受此问题影响，直接走 update_card。
        """
        rich = {"card": card} if card is not None else {}
        await self.update_card(message_id, content, **rich)
        # 流式卡（cardkit）已由 sequence 保序，且收尾另有 finalize_streaming_card；
        # 不做二次写，避免多推一条打字机动画。
        if message_id in self._streaming_cards or self._FINAL_CONFIRM_DELAY <= 0:
            return
        await asyncio.sleep(self._FINAL_CONFIRM_DELAY)
        try:
            await self.update_card(message_id, content, **rich)
        except Exception as e:
            # 确认写失败不影响主流程：首次 patch 绝大多数情况下已经成功。
            print(f"[card] 收尾确认写失败（忽略）: {e}", flush=True)

    # ── 富卡片（标题栏 / 折叠面板 / 停止按钮 …）────────────────────
    def _render_rich(self, message_id: str, card: dict) -> str:
        """签名回调值 + 归一 markdown + 序列化（v1 模式自动降级）。"""
        card = dict(card)
        body = dict(card.get("body") or {})
        elements = self._protect_card_elements(body.get("elements") or [], message_id)
        import card_ui

        for el in card_ui.iter_elements(elements):
            if el.get("tag") == "markdown" and isinstance(el.get("content"), str):
                el["content"] = normalize_lark_md(el["content"])
        body["elements"] = elements
        card["body"] = body
        return _serialize_card(card)

    async def patch_card(self, message_id: str, card: dict, text: str, *, retry: bool = True):
        """用一张完整的 2.0 卡片（card_ui.card 拼的）原地更新消息。

        text 是同内容的纯文字版：进文本快照（thread_context 读历史卡片用），
        流式卡（cardkit）不支持这些排版时也拿它降级成整段文字推送。
        """
        if message_id in self._streaming_cards:
            await self.update_card(message_id, text)
            return
        content = self._render_rich(message_id, card)

        async def _update():
            req = (
                PatchMessageRequest.builder()
                .message_id(message_id)
                .request_body(PatchMessageRequestBody.builder().content(content).build())
                .build()
            )
            resp = await self.client.im.v1.message.apatch(req)
            if not resp.success():
                raise FeishuApiError("patch 卡片失败", resp.code, resp.msg)

        def _recap():
            nonlocal content
            content = self._render_rich(message_id, self._fix_card(message_id, card))

        await self._patch_capping_tables(message_id, _update, _recap, max_retries=3 if retry else 0)
        self._remember_card_text(message_id, text)

    async def reply_rich_card(self, message_id: str, card: dict, text: str) -> str:
        """回复一条富卡片：先发纯文字占位拿到消息 id，再按这个 id 签名回调值 patch 上去。

        回调值的签名绑定消息 id，发出去之前拿不到，所以必须两步。
        """
        mid = await self.reply_card(message_id, content=text or "…", loading=False)
        await self.patch_card(mid, card, text)
        return mid

    async def send_rich_card_to_user(self, open_id: str, card: dict, text: str) -> str:
        mid = await self.send_card_to_user(open_id, content=text or "…", loading=False)
        await self.patch_card(mid, card, text)
        return mid

    # ── CardKit 流式卡片（LARK_CARD_MODE=cardkit 时启用）──────────
    # 语义：建卡片实体 → 用消息 API 发"卡片引用" → card_element.content 传全量文本
    # + 递增 sequence（客户端本地打字机）→ card.settings 关流式恢复交互。
    # 参考 GabrielZhu123456/feishu-claude-code 的实现，适配本仓库的 message_id 路由。

    async def _create_streaming_card(self, open_id: str = "", reply_to: str = "", element_id: str = "md_stream") -> str:
        """建 CardKit 流式卡并发送/回复，登记后返回 message_id。"""
        from lark_oapi.api.cardkit.v1.model import CreateCardRequest, CreateCardRequestBody

        card_json = json.dumps(
            {
                "schema": "2.0",
                "config": {
                    "streaming_mode": True,
                    "streaming_config": {
                        "print_frequency_ms": {"default": 30},
                        "print_step": {"default": 2},
                        "print_strategy": "fast",
                    },
                },
                "body": {"elements": [{"tag": "markdown", "element_id": element_id, "content": "⏳ 思考中..."}]},
            },
            ensure_ascii=False,
        )

        async def _create():
            req = (
                CreateCardRequest.builder()
                .request_body(CreateCardRequestBody.builder().type("card_json").data(card_json).build())
                .build()
            )
            resp = await self.client.cardkit.v1.card.acreate(req)
            if not resp.success():
                raise FeishuApiError("创建流式卡失败", resp.code, resp.msg)
            return resp.data.card_id

        card_id = await self._retry_with_backoff(_create, max_retries=2)
        card_ref = json.dumps({"type": "card", "data": {"card_id": card_id}}, ensure_ascii=False)

        dedup = _dedup_id()
        if reply_to:
            msg_id = await self._retry_with_backoff(
                lambda: self._send_card_entity(card_ref, reply_to=reply_to, dedup=dedup), max_retries=2
            )
        else:
            msg_id = await self._retry_with_backoff(
                lambda: self._send_card_entity(card_ref, open_id=open_id, dedup=dedup), max_retries=2
            )

        self._register_streaming(msg_id, card_id, element_id)
        return msg_id

    async def _send_card_entity(self, card_ref: str, open_id: str = "", reply_to: str = "", dedup: str = "") -> str:
        """把已建好的卡片实体作为消息发出（主动发或回复）。dedup：见 _dedup_id。"""
        dedup = dedup or _dedup_id()
        if reply_to:
            req = (
                ReplyMessageRequest.builder()
                .message_id(reply_to)
                .request_body(
                    ReplyMessageRequestBody.builder().msg_type("interactive").content(card_ref).uuid(dedup).build()
                )
                .build()
            )
            resp = await self.client.im.v1.message.areply(req)
            if not resp.success():
                raise FeishuApiError("回复流式卡实体失败", resp.code, resp.msg)
            return resp.data.message_id
        req = (
            CreateMessageRequest.builder()
            .receive_id_type("open_id")
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(open_id)
                .msg_type("interactive")
                .content(card_ref)
                .uuid(dedup)
                .build()
            )
            .build()
        )
        resp = await self.client.im.v1.message.acreate(req)
        if not resp.success():
            raise FeishuApiError("发送流式卡实体失败", resp.code, resp.msg)
        return resp.data.message_id

    async def _stream_update_text(self, message_id: str, content: str):
        """流式更新文本（全量内容 + 递增 sequence）。"""
        from lark_oapi.api.cardkit.v1.model import ContentCardElementRequest, ContentCardElementRequestBody

        nxt = self._next_seq(message_id)
        if not nxt:
            return
        card_id, element_id, seq = nxt
        content = normalize_lark_md(content)

        async def _update():
            req = (
                ContentCardElementRequest.builder()
                .card_id(card_id)
                .element_id(element_id)
                .request_body(ContentCardElementRequestBody.builder().content(content).sequence(seq).build())
                .build()
            )
            resp = await self.client.cardkit.v1.card_element.acontent(req)
            if not resp.success():
                raise FeishuApiError("流式更新失败", resp.code, resp.msg)

        await self._retry_with_backoff(_update, max_retries=1)

    async def finalize_streaming_card(self, message_id: str, buttons: list[dict] | None = None, flow: bool = False):
        """关闭流式模式（恢复交互/转发），可选追加按钮，然后注销登记。

        非流式卡或未登记的 message_id：no-op。永不抛异常——收尾失败不该影响主流程。
        """
        st = self._streaming_cards.get(message_id)
        if not st:
            return
        card_id = st["card_id"]
        try:
            from lark_oapi.api.cardkit.v1.model import SettingsCardRequest, SettingsCardRequestBody

            st["seq"] += 1
            seq = st["seq"]

            async def _finish():
                req = (
                    SettingsCardRequest.builder()
                    .card_id(card_id)
                    .request_body(
                        SettingsCardRequestBody.builder()
                        .settings(json.dumps({"streaming_mode": False}))
                        .sequence(seq)
                        .build()
                    )
                    .build()
                )
                resp = await self.client.cardkit.v1.card.asettings(req)
                if not resp.success():
                    raise FeishuApiError("关闭流式模式失败", resp.code, resp.msg)

            await self._retry_with_backoff(_finish, max_retries=2)

            if buttons:
                st["seq"] += 1
                await self._streaming_add_buttons(
                    card_id, buttons, flow=flow, sequence=st["seq"], message_id=message_id
                )
        except Exception as e:
            print(f"[cardkit] finalize 失败 msg={message_id[:12]}: {e}", flush=True)
        finally:
            self._streaming_cards.pop(message_id, None)

    async def _streaming_add_buttons(
        self, card_id: str, buttons: list[dict], flow: bool = False, sequence: int = 1, message_id: str = ""
    ):
        """流式结束后给卡片追加按钮元素。sequence 为必填（缺则 99992402 校验失败）。"""
        from lark_oapi.api.cardkit.v1.model import CreateCardElementRequest, CreateCardElementRequestBody

        btn_elements = []
        for i, btn in enumerate(buttons):
            signed_value = self._signed_action_value(btn["value"], message_id)
            btn_elements.append(
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": btn["text"]},
                    "type": "default",
                    "size": "small",
                    "name": f"btn_{i}",
                    "value": signed_value,
                    "behaviors": [{"type": "callback", "value": signed_value}],
                }
            )
        if not btn_elements:
            return
        if len(btn_elements) == 1 and not flow:
            new_elements = [btn_elements[0]]
        else:
            new_elements = [
                {
                    "tag": "column_set",
                    "flex_mode": "flow",
                    "columns": [{"tag": "column", "width": "auto", "elements": [b]} for b in btn_elements],
                }
            ]
        # SDK 1.5.3：elements 是「元素列表的 JSON 字符串」，type=append 追加到卡片末尾
        elements_json = json.dumps(new_elements, ensure_ascii=False)

        async def _add():
            req = (
                CreateCardElementRequest.builder()
                .card_id(card_id)
                .request_body(
                    CreateCardElementRequestBody.builder()
                    .type("append")
                    .elements(elements_json)
                    .sequence(sequence)
                    .build()
                )
                .build()
            )
            resp = await self.client.cardkit.v1.card_element.acreate(req)
            if not resp.success():
                raise FeishuApiError("流式卡追加按钮失败", resp.code, resp.msg)

        await self._retry_with_backoff(_add, max_retries=2)

    async def download_image(self, message_id: str, image_key: str) -> str:
        """下载飞书图片到临时文件，返回本地路径（不阻塞事件循环）"""
        return await asyncio.to_thread(self._download_resource_sync, message_id, image_key, "image", "")

    async def download_file(self, message_id: str, file_key: str, msg_type: str = "file", file_name: str = "") -> str:
        """下载飞书文件/音频/视频到临时文件，返回本地路径。

        msg_type: 原始消息类型（file/audio/media/sticker/image），决定 API 的 type 参数
        file_name: 原始文件名（用于保留后缀和可读性）
        """
        return await asyncio.to_thread(self._download_resource_sync, message_id, file_key, msg_type, file_name)

    def _download_resource_sync(self, message_id: str, resource_key: str, msg_type: str, file_name: str) -> str:
        """同步下载逻辑，在线程池中执行。统一处理 image/file/audio/media。"""
        import ssl
        import urllib.request
        import uuid

        # Feishu /resources 接口 type 只接受 image 或 file
        api_type = "image" if msg_type in ("image", "sticker") else "file"

        ctx = ssl.create_default_context()

        token_body = json.dumps({"app_id": self._app_id, "app_secret": self._app_secret}).encode()
        token_req = urllib.request.Request(
            f"{self._domain}/open-apis/auth/v3/tenant_access_token/internal",
            data=token_body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(token_req, context=ctx, timeout=10) as r:
            token = json.loads(r.read())["tenant_access_token"]

        url = f"{self._domain}/open-apis/im/v1/messages/{message_id}/resources/{resource_key}?type={api_type}"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})

        tmp_dir = tempfile.gettempdir()

        # 组装本地路径：优先用原始文件名保留可读性和后缀
        if file_name:
            safe_name = _sanitize_filename(file_name)
            tmp_path = os.path.join(tmp_dir, f"feishu-{uuid.uuid4().hex[:6]}-{safe_name}")
        else:
            # 无 file_name 时用 msg_type 作前缀；图片后缀根据 Content-Type 确定
            default_ext = ".jpg" if api_type == "image" else ".bin"
            tmp_path = os.path.join(tmp_dir, f"feishu-{msg_type}-{uuid.uuid4().hex[:8]}{default_ext}")

        with urllib.request.urlopen(req, context=ctx, timeout=30) as r:
            if api_type == "image" and not file_name:
                ct = r.headers.get("Content-Type", "")
                if "png" in ct:
                    tmp_path = tmp_path[:-4] + ".png"
                elif "gif" in ct:
                    tmp_path = tmp_path[:-4] + ".gif"
                elif "webp" in ct:
                    tmp_path = tmp_path[:-4] + ".webp"
            with open(tmp_path, "wb") as f:
                f.write(r.read())

        return tmp_path

    async def speech_to_text(self, audio_path: str, file_id: str = "") -> str:
        """调飞书语音识别 API 把语音文件（≤60s）转成文字。

        file_recognize 只接受 16kHz s16le 单声道裸 pcm，所以先用 ffmpeg 把
        Lark 语音消息的 opus 解码成 pcm 再上传。需要 app 具备
        speech_to_text:speech 权限。file_id 要求恰好 16 位字母数字下划线。
        """
        return await asyncio.to_thread(self._speech_to_text_sync, audio_path, file_id)

    @staticmethod
    def _find_ffmpeg() -> str:
        import shutil

        # launchd / systemd 环境的 PATH 往往很窄（没有 homebrew、也可能没有
        # /usr/local/bin），按常见安装位置兜底：前两条 macOS，后两条 Linux 发行版包。
        found = shutil.which("ffmpeg")
        if found:
            return found
        for cand in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg", "/usr/bin/ffmpeg", "/snap/bin/ffmpeg"):
            if os.path.exists(cand):
                return cand
        raise RuntimeError("未找到 ffmpeg（语音转写需要它把 opus 解码成 pcm）")

    def _speech_to_text_sync(self, audio_path: str, file_id: str) -> str:
        import base64
        import re
        import ssl
        import subprocess
        import urllib.request
        import uuid

        proc = subprocess.run(
            [
                self._find_ffmpeg(),
                "-y",
                "-loglevel",
                "error",
                "-i",
                audio_path,
                "-f",
                "s16le",
                "-ar",
                "16000",
                "-ac",
                "1",
                "-",
            ],
            capture_output=True,
            timeout=30,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            raise RuntimeError(f"ffmpeg 解码失败: {proc.stderr.decode(errors='replace')[:200]}")
        speech_b64 = base64.b64encode(proc.stdout).decode()

        ctx = ssl.create_default_context()

        token_body = json.dumps({"app_id": self._app_id, "app_secret": self._app_secret}).encode()
        token_req = urllib.request.Request(
            f"{self._domain}/open-apis/auth/v3/tenant_access_token/internal",
            data=token_body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(token_req, context=ctx, timeout=10) as r:
            token = json.loads(r.read())["tenant_access_token"]

        fid = re.sub(r"[^A-Za-z0-9_]", "", file_id or "")
        if len(fid) < 16:
            fid = (fid + uuid.uuid4().hex)[:16]
        else:
            fid = fid[:16]

        body = json.dumps(
            {"speech": {"speech": speech_b64}, "config": {"file_id": fid, "format": "pcm", "engine_type": "16k_auto"}}
        ).encode()
        req = urllib.request.Request(
            f"{self._domain}/open-apis/speech_to_text/v1/speech/file_recognize",
            data=body,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, context=ctx, timeout=30) as r:
            data = json.loads(r.read())

        if data.get("code") != 0:
            raise RuntimeError(f"语音识别失败 code={data.get('code')} msg={data.get('msg')}")
        return ((data.get("data") or {}).get("recognition_text") or "").strip()

    async def get_message_thread_id(self, message_id: str) -> str:
        """通过 GET /im/v1/messages/{id} 拿这条消息所在的 thread_id（话题群里专用）。
        用于 /spawn 兜底：dispatcher Claude 偶尔会把 anchor 的 message_id 当 thread_id 传过来，
        我们识别出 om_xxx 形式后调本方法换成真正的 omt_xxx。"""

        def _http() -> str:
            import ssl
            import urllib.request

            ctx = ssl.create_default_context()
            token_body = json.dumps({"app_id": self._app_id, "app_secret": self._app_secret}).encode()
            token_req = urllib.request.Request(
                f"{self._domain}/open-apis/auth/v3/tenant_access_token/internal",
                data=token_body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(token_req, context=ctx, timeout=30) as r:
                token = json.loads(r.read())["tenant_access_token"]
            req = urllib.request.Request(
                f"{self._domain}/open-apis/im/v1/messages/{message_id}", headers={"Authorization": f"Bearer {token}"}
            )
            with urllib.request.urlopen(req, context=ctx, timeout=30) as r:
                data = json.loads(r.read())
            items = (data.get("data") or {}).get("items") or []
            if items:
                return items[0].get("thread_id", "") or ""
            return ""

        return await asyncio.to_thread(_http)

    async def is_bot_in_chat(self, chat_id: str) -> tuple[bool, str]:
        """bot 自己是不是该群成员（GET /im/v1/chats/{id}/members/is_in_chat，tenant 身份）。

        返回 (是否在群, 说明)。Lark 回非 0 code（群不存在 / id 非法 / 无权限）按「不在群」
        处理并把 code+msg 带回去 —— 调用方要 fail-closed；网络异常照常抛出。"""

        def _http() -> tuple[bool, str]:
            import ssl
            import urllib.error
            import urllib.parse
            import urllib.request

            ctx = ssl.create_default_context()
            token_body = json.dumps({"app_id": self._app_id, "app_secret": self._app_secret}).encode()
            token_req = urllib.request.Request(
                f"{self._domain}/open-apis/auth/v3/tenant_access_token/internal",
                data=token_body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(token_req, context=ctx, timeout=15) as r:
                token = json.loads(r.read())["tenant_access_token"]
            req = urllib.request.Request(
                f"{self._domain}/open-apis/im/v1/chats/{urllib.parse.quote(chat_id, safe='')}/members/is_in_chat",
                headers={"Authorization": f"Bearer {token}"},
            )
            try:
                with urllib.request.urlopen(req, context=ctx, timeout=15) as r:
                    data = json.loads(r.read())
            except urllib.error.HTTPError as e:
                # Lark 对非法 / 不存在的群回 4xx + JSON 错误体
                try:
                    data = json.loads(e.read())
                except Exception:
                    raise e from None
            if data.get("code") != 0:
                return False, f"lark code={data.get('code')} msg={str(data.get('msg') or '')[:200]}"
            in_chat = bool((data.get("data") or {}).get("is_in_chat"))
            return in_chat, "" if in_chat else "bot is not a member of this chat"

        return await asyncio.to_thread(_http)

    async def _read(self, action: str, call, req):
        """调一个读接口（SDK 的 a* 方法），瞬时错误重试两次，返回成功的 resp。

        以前读接口失败就抛：一次 2200 / 限频，这一轮就当「读不到话题历史」跑了。"""

        async def read():
            resp = await call(req)
            if not resp.success():
                raise FeishuApiError(action, resp.code, resp.msg)
            return resp

        return await self._retry_with_backoff(read, max_retries=2)

    async def list_thread_messages(
        self, thread_id: str, limit: int = 200, tail: bool = False, stop_at: str = ""
    ) -> list:
        """列出话题里的消息，返回 Message 对象列表，按创建时间升序。

        tail=False：取最早的 limit 条（拿话题根消息、读子会话从头开始的脉络）。
        tail=True：取最新的 limit 条——话题上下文要的是「上次处理之后」的消息，
        长话题（超过 limit 条）只取开头的话，最近的消息根本拉不到。
        stop_at：tail 模式下从新往旧翻，翻到这条就不再翻下一页（它本身仍在结果里），
        省掉长话题每条消息都翻满 limit 条的开销。
        """
        messages: list = []
        page_token = ""
        while len(messages) < limit:
            builder = (
                ListMessageRequest.builder()
                .container_id_type("thread")
                .container_id(thread_id)
                .sort_type("ByCreateTimeDesc" if tail else "ByCreateTimeAsc")
                .page_size(min(50, limit - len(messages)))
                .card_msg_content_type(_CARD_CONTENT)
            )
            if page_token:
                builder = builder.page_token(page_token)
            resp = await self._read("list thread messages 失败", self.client.im.v1.message.alist, builder.build())
            items = (resp.data.items or []) if resp.data else []
            messages.extend(items)
            if tail and stop_at and any((m.message_id or "") == stop_at for m in items):
                break
            has_more = bool(resp.data and resp.data.has_more)
            page_token = (resp.data.page_token or "") if resp.data else ""
            if not has_more or not page_token:
                break
        if tail:
            messages.reverse()
        return messages

    async def list_chat_messages(self, chat_id: str, start_time: int, limit: int = 15) -> list:
        """普通群（非话题）里 start_time（Unix 秒）之后最新的 limit 条消息，按创建时间升序。"""
        req = (
            ListMessageRequest.builder()
            .container_id_type("chat")
            .container_id(chat_id)
            .start_time(str(int(start_time)))
            .sort_type("ByCreateTimeDesc")
            .page_size(min(50, max(1, limit)))
            .card_msg_content_type(_CARD_CONTENT)
            .build()
        )
        resp = await self._read("list chat messages 失败", self.client.im.v1.message.alist, req)
        items = list((resp.data.items or []) if resp.data else [])[:limit]
        items.reverse()
        return items

    async def get_message(self, message_id: str):
        """GET /im/v1/messages/{id}，返回 Message 对象；拿不到返回 None。"""
        req = GetMessageRequest.builder().message_id(message_id).card_msg_content_type(_CARD_CONTENT).build()
        resp = await self._read("get message 失败", self.client.im.v1.message.aget, req)
        items = (resp.data.items or []) if resp.data else []
        return items[0] if items else None

    async def batch_resolve_names(self, open_ids: list[str]) -> dict[str, str]:
        """
        把一批 open_id 解析成真实姓名，返回 {open_id: name}。

        - 走 contact.v3.user.batch（需 contact:user.base:readonly，spx bot 已授权）。
        - 内存缓存：命中过的（含解析不到的空串）不再打接口。
        - 缺权限 / 接口失败 时静默返回已知部分，不抛异常——调用方（thread_context）
          会自然回退到 user_<末6位>，不影响主流程。
        """
        ids = [i for i in dict.fromkeys(open_ids) if i]  # 去重保序
        missing = [i for i in ids if i not in self._name_cache]

        for chunk_start in range(0, len(missing), 50):  # 接口单次上限 50
            chunk = missing[chunk_start : chunk_start + 50]

            def _fetch(c=chunk):
                req = BatchUserRequest.builder().user_ids(c).user_id_type("open_id").build()
                return self.client.contact.v3.user.batch(req)

            try:
                resp = await asyncio.to_thread(_fetch)
            except Exception as e:
                print(f"[name] 解析姓名异常: {e}", flush=True)
                for i in chunk:
                    self._name_cache.setdefault(i, "")
                continue

            if not resp.success():
                print(f"[name] 解析姓名失败: {resp.code} {resp.msg}", flush=True)
                for i in chunk:
                    self._name_cache.setdefault(i, "")
                continue

            items = (resp.data.items or []) if resp.data else []
            got = {}
            for it in items:
                uid = getattr(it, "open_id", "") or getattr(it, "user_id", "") or ""
                nm = (getattr(it, "name", "") or "").strip()
                if uid:
                    got[uid] = nm
            for i in chunk:
                self._name_cache[i] = got.get(i, "")

        result = {i: self._name_cache.get(i, "") for i in ids}

        # 简单容量控制：超上限清空重来（名字低频，重建代价小）；本次结果已在 result 里
        if len(self._name_cache) > self._NAME_CACHE_MAX:
            self._name_cache.clear()

        return result

    async def update_card_with_buttons(
        self,
        message_id: str,
        content: str,
        buttons: list[dict],
        flow: bool = False,
        corner: str = "",
        after: str = "",
        *,
        head: dict | None = None,
        summary: str = "",
        body: list[dict] | None = None,
        select: dict | None = None,
        lead: list[dict] | None = None,
        trail: list[dict] | None = None,
    ):
        """更新卡片内容并附加操作按钮。flow=True 时横排自动换行，False 时竖排。

        corner：非空时把 content 第一行当标题，标题右边放这行灰色小字（/all 的刷新时间）。
        after：按钮**下面**再放一段正文（/all 的服务器状态）。
        head / summary：卡片标题栏（card_ui.header）和会话列表预览文字。
        lead：正文**上面**先放的一组元素（任务收尾卡的「过程」折叠面板）。
        trail：正文**下面**、按钮上面放的一组元素（/usage 的柱状图）。
        body：用这组元素代替 content 渲染正文（/server 的指标卡 + 表格）；
              content 仍是纯文字版，进文本快照、流式卡降级时用。
        select：把一组按钮收成下拉框（/model、/effort），见 _select_from_buttons。

        流式卡：先推最终全量文本，再关流式 + 用 CardKit 追加按钮（按钮必须等
        streaming_mode 关掉后才能交互），最后注销登记。流式卡不支持这两样排版，
        after 直接拼到正文后面。
        """
        full_text = f"{content}\n\n{after}" if after else content
        if message_id in self._streaming_cards:
            await self._stream_update_text(message_id, full_text)
            self._remember_card_text(message_id, full_text)
            await self.finalize_streaming_card(message_id, buttons=buttons, flow=flow)
            return

        title_row = None
        if corner:
            title, _, content = content.partition("\n")
            title_row = _corner_title_row(title, corner)
            content = content.lstrip("\n")
        if body is not None:
            base = {"schema": "2.0", "body": {"elements": copy.deepcopy(body)}}
        else:
            base = (
                _card_dict(content)
                if (content.strip() or not title_row)
                else {"schema": "2.0", "body": {"elements": []}}
            )
        if title_row:
            base["body"]["elements"].insert(0, title_row)
        if lead:
            base["body"]["elements"][0:0] = copy.deepcopy(lead)
        if trail:
            base["body"]["elements"].extend(copy.deepcopy(trail))
        if select:
            dropdown, buttons = _select_from_buttons(buttons, select)
            if dropdown is not None:
                base["body"]["elements"].append(dropdown)
        btn_elements = []
        for i, btn in enumerate(buttons):
            signed_value = self._signed_action_value(btn["value"], message_id)
            el = {
                "tag": "button",
                "text": {"tag": "plain_text", "content": btn["text"]},
                "type": btn.get("type", "default"),
                "size": "small",
                "name": f"btn_{i}",
                "value": signed_value,
                "behaviors": [{"type": "callback", "value": signed_value}],
            }
            if btn.get("confirm"):
                el["confirm"] = {
                    "title": {"tag": "plain_text", "content": btn["confirm"][0]},
                    "text": {"tag": "plain_text", "content": btn["confirm"][1]},
                }
            btn_elements.append(el)
        # 按钮可带 `group`（一行 markdown 小标题）：相邻同组的排在一起，换组时另起一段、
        # 先写小标题（/all 的「全局默认模型」那排）。不带 group 的就是老样子。
        groups: list[tuple[str, list[dict]]] = []
        for btn, el in zip(buttons, btn_elements, strict=False):
            label = btn.get("group") or ""
            if not groups or groups[-1][0] != label:
                groups.append((label, []))
            groups[-1][1].append(el)
        for label, els in groups:
            if label:
                base["body"]["elements"].extend(_card_dict(label)["body"]["elements"])
            if flow:
                # 横排: column_set + flex_mode flow
                columns = [{"tag": "column", "width": "auto", "elements": [b]} for b in els]
                base["body"]["elements"].append({"tag": "column_set", "flex_mode": "flow", "columns": columns})
            else:
                # 竖排: 每个按钮独占一行
                base["body"]["elements"].extend(els)
        if after:
            base["body"]["elements"].extend(_card_dict(after)["body"]["elements"])
        if head:
            base["header"] = head
        if summary:
            base["config"] = {"update_multi": True, "summary": {"content": summary[:100]}}
        rich = bool(body is not None or lead or select or trail)

        def _render(card: dict) -> str:
            # 自定义元素里可能还有别的回调（下拉框等），统一签名 + 归一 markdown
            return self._render_rich(message_id, card) if rich else _serialize_card(card)

        card_content = _render(base)

        def _recap():
            nonlocal card_content
            card_content = _render(self._fix_card(message_id, base))

        async def _update():
            req = (
                PatchMessageRequest.builder()
                .message_id(message_id)
                .request_body(PatchMessageRequestBody.builder().content(card_content).build())
                .build()
            )
            resp = await self.client.im.v1.message.apatch(req)
            if not resp.success():
                raise FeishuApiError("patch 卡片失败", resp.code, resp.msg)

        await self._patch_capping_tables(message_id, _update, _recap)
        self._remember_card_text(message_id, full_text)
        # 收尾确认写：这也是一条终态 patch（内容 + 按钮），同样可能被飞书排到最后
        # 一条流式 patch 之前 / 合并丢掉，导致卡片停在流式快照、按钮不出现。补一次。
        # 见 update_card_final 的说明。
        if self._FINAL_CONFIRM_DELAY > 0:
            await asyncio.sleep(self._FINAL_CONFIRM_DELAY)
            try:
                await self._retry_with_backoff(_update, max_retries=1)
            except Exception as e:
                print(f"[card] 按钮卡收尾确认写失败（忽略）: {_err_desc(e)}", flush=True)

    async def update_card_elements(self, message_id: str, elements: list[dict]):
        """用自定义 elements 列表更新卡片（支持 markdown + button 混排）"""
        elements = self._protect_card_elements(elements, message_id)
        for el in elements:
            if isinstance(el, dict) and el.get("tag") == "markdown":
                el["content"] = normalize_lark_md(el.get("content") or "")
        card_content = _serialize_card({"schema": "2.0", "body": {"elements": elements}})

        async def _update():
            req = (
                PatchMessageRequest.builder()
                .message_id(message_id)
                .request_body(PatchMessageRequestBody.builder().content(card_content).build())
                .build()
            )
            resp = await self.client.im.v1.message.apatch(req)
            if not resp.success():
                raise FeishuApiError("patch 卡片失败", resp.code, resp.msg)

        await self._retry_with_backoff(_update, max_retries=3)

        # 从 elements 抽出 markdown / div 内容拼成文本快照（按钮文字忽略）
        chunks = []
        for el in elements:
            if not isinstance(el, dict):
                continue
            tag = el.get("tag", "")
            if tag == "markdown":
                c = (el.get("content") or "").strip()
                if c:
                    chunks.append(c)
            elif tag == "div":
                c = ((el.get("text") or {}).get("content") or "").strip()
                if c:
                    chunks.append(c)
        if chunks:
            self._remember_card_text(message_id, "\n".join(chunks))

    async def reply_text(self, message_id: str, text: str) -> str:
        """回复纯文本消息（触发通知）"""
        dedup = _dedup_id()

        async def _reply():
            req = (
                ReplyMessageRequest.builder()
                .message_id(message_id)
                .request_body(
                    ReplyMessageRequestBody.builder()
                    .msg_type("text")
                    .content(json.dumps({"text": text}))
                    .uuid(dedup)
                    .build()
                )
                .build()
            )
            resp = await self.client.im.v1.message.areply(req)
            if not resp.success():
                raise FeishuApiError("回复文本消息失败", resp.code, resp.msg)
            return resp.data.message_id

        return await self._retry_with_backoff(_reply, max_retries=2)

    async def reply_post(self, message_id: str, title: str, body_text: str) -> str:
        """post（富文本）格式 reply 一条已有消息。同 thread / reply 链下挂。

        用于 inbox case session：同一 case 后续派单都 reply 到首条顶楼下，
        话题群会自动把它聚到同一 thread，dispatcher 拿到的 thread_id 就一致，
        Claude session 自然延续。

        正文和标题里的 <at> 按字面显示（见 literal_at_text），不会 @ 到人。
        """
        line: list[dict] = [{"tag": "text", "text": literal_at_text(body_text)}]
        content_payload = {"zh_cn": {"title": literal_at_text(title), "content": [line]}}

        dedup = _dedup_id()

        async def _do():
            req = (
                ReplyMessageRequest.builder()
                .message_id(message_id)
                .request_body(
                    ReplyMessageRequestBody.builder()
                    .msg_type("post")
                    .content(json.dumps(content_payload, ensure_ascii=False))
                    .uuid(dedup)
                    .build()
                )
                .build()
            )
            resp = await self.client.im.v1.message.areply(req)
            if not resp.success():
                raise FeishuApiError("reply post 失败", resp.code, resp.msg)
            return resp.data.message_id

        return await self._retry_with_backoff(_do, max_retries=2)

    async def send_post_to_chat(self, chat_id: str, title: str, body_text: str, mention_open_id: str = "") -> str:
        """往群里发一条 post（富文本）顶楼消息，可选 @ 一个 user。

        话题群（dispatch group）里把它当 anchor 用：返回的 message_id 是 om_xxx，
        /spawn 服务端会自动 mget 转成 omt_xxx 作 thread_id。

        要 @ 人只能走 mention_open_id：正文和标题里的 <at> 按字面显示（见 literal_at_text），
        贴进来的提示词原文不会把里面提到的人叫起来。
        """
        line: list[dict] = []
        if mention_open_id:
            line.append({"tag": "at", "user_id": mention_open_id})
            line.append({"tag": "text", "text": " "})
        line.append({"tag": "text", "text": literal_at_text(body_text)})

        content_payload = {"zh_cn": {"title": literal_at_text(title), "content": [line]}}
        dedup = _dedup_id()

        async def _post():
            req = (
                CreateMessageRequest.builder()
                .receive_id_type("chat_id")
                .request_body(
                    CreateMessageRequestBody.builder()
                    .receive_id(chat_id)
                    .msg_type("post")
                    .content(json.dumps(content_payload, ensure_ascii=False))
                    .uuid(dedup)
                    .build()
                )
                .build()
            )
            resp = await self.client.im.v1.message.acreate(req)
            if not resp.success():
                raise FeishuApiError("发送 post 消息失败", resp.code, resp.msg)
            return resp.data.message_id

        # 定时任务和派活的话题都靠这一条开出来：以前这里不重试，Lark 一时连不上
        # （ConnectTimeout / 取 token 失败）那一轮定时任务就整个没了，日志里攒了 48 次。
        # 带着去重 id 重试，不会开出两条话题。
        return await self._retry_with_backoff(_post, max_retries=2)

    async def send_text_to_user(self, open_id: str, text: str) -> str:
        """发送纯文本消息（带重试；重试带同一个去重 id，不会发出两条）"""
        dedup = _dedup_id()

        async def _send():
            req = (
                CreateMessageRequest.builder()
                .receive_id_type("open_id")
                .request_body(
                    CreateMessageRequestBody.builder()
                    .receive_id(open_id)
                    .msg_type("text")
                    .content(json.dumps({"text": text}))
                    .uuid(dedup)
                    .build()
                )
                .build()
            )
            resp = await self.client.im.v1.message.acreate(req)
            if not resp.success():
                raise FeishuApiError("发送文本消息失败", resp.code, resp.msg)
            return resp.data.message_id

        return await self._retry_with_backoff(_send, max_retries=2)
