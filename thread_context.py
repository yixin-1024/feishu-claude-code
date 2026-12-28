"""
话题群上下文构建：从飞书 thread 消息列表生成给 Claude 的上下文块。

用于 PM 在话题评论里 @bot 时，把话题正文和所有前置评论（含附件）作为上下文
喂给 Claude，使 Claude 能读取整个话题脉络。
"""

import asyncio
import json
import os
import time
from datetime import datetime
from typing import Optional

from card_reader import card_text, is_loading
from feishu_client import FeishuClient
from feishu_post import extract_post_image_keys, parse_post_content, strip_lark_mentions

# app_id → 群内显示名。运行时的 bot（app token）拿不到别的 bot 的名字
# （contact 只认自然人；application.get 跨 app 返回 210508；chat members 用 app
# token 又过滤掉 bot），所以只能靠这张静态表把 sender 的 app_id 翻成人看得懂的名字。
# 名字取"群里实际显示名"（用 lark-cli 用户身份拉 chat-members 得到），不是 .env 的
# profile 名——例如 cli_a95585cf0563deea 在 .env 叫 regtank，但群里显示 GPT。
# 需要加新 bot：直接改这里，或用 env KNOWN_BOT_NAMES 传 JSON（app_id→名字）覆盖/补充。
_KNOWN_BOTS: dict[str, str] = {
    "cli_a94d647cc978ded1": "Lark CLI",
    "cli_a95585cf0563deea": "GPT",
    "cli_aa999bbb6978deef": "hermes",
    "cli_aabffb3a03385ed4": "mimo",
}


def _bot_names() -> dict[str, str]:
    """静态表 + 环境变量 KNOWN_BOT_NAMES(JSON) 合并，env 优先。"""
    names = dict(_KNOWN_BOTS)
    raw = os.getenv("KNOWN_BOT_NAMES", "").strip()
    if raw:
        try:
            override = json.loads(raw)
            if isinstance(override, dict):
                names.update({str(k): str(v) for k, v in override.items()})
        except Exception:
            pass
    return names


def _fmt_time(create_time: str | None) -> str:
    """飞书 create_time 是毫秒字符串"""
    if not create_time:
        return ""
    try:
        ts = int(create_time) / 1000
        return datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")
    except Exception:
        return ""


# 借 user 身份补捞卡片正文的几条闸门：单批 id 数（mget 上限 50）、一次最多补捞
# 多少条（防止 /new 后全量重扫时把几十份长报告一股脑灌进上下文）、单条正文上限。
_CARD_FETCH_BATCH = 50
_CARD_FETCH_MAX = 20
_CARD_FETCH_CHARS = 4000
_CARD_FETCH_TIMEOUT = 20

# 这个 lark-cli profile 压根没做过 user 授权 → 记一笔，这段时间内不再为它起 lark-cli。
# 2026-12-20 盘点：main 以外的 bot（larkgpt / compliance / research / wufeng…）都没授权，
# 每轮照样起一次进程、往日志倒 9 行 JSON，一次也没捞到过。授权得人去做，十分钟复查一次
# 就够（期间补了授权，最多晚十分钟生效）。
_NO_USER_AUTH_TTL = 600
_no_user_auth_until: dict[str, float] = {}


def _user_auth_missing(stderr_text: str) -> bool:
    return "need_user_authorization" in stderr_text or "token_missing" in stderr_text


def _unwrap_card(content: str) -> str:
    """lark-cli 把卡片正文渲染成 `<card>…</card>`，剥掉外壳。"""
    text = (content or "").strip()
    if text.startswith("<card>"):
        text = text[len("<card>") :]
        if text.rstrip().endswith("</card>"):
            text = text.rstrip()[: -len("</card>")]
    return text.strip()


async def _fetch_card_texts_as_user(message_ids: list[str], cli_profile: str) -> dict[str, str]:
    """借 owner 的 user 身份把卡片正文捞回来，返回 message_id → 正文。

    2026-12-25 起只是兜底：读消息时带 card_msg_content_type，bot 身份自己就读得到正文
    （见 card_reader）。以前以为读不到，才借 lark-cli 走一趟 user 身份的 mget（凭证在它的
    keychain 里）。日志「卡片正文补捞: 需要」长期是 0 就可以整段删掉。

    尽力而为：lark-cli 不在 / user 授权过期 / 超时 / 消息已删 → 静默返回已拿到的
    部分，caller 对没捞到的退回占位提示。
    """
    if not message_ids or not cli_profile:
        return {}
    if time.monotonic() < _no_user_auth_until.get(cli_profile, 0.0):
        return {}

    out: dict[str, str] = {}
    targets = message_ids[-_CARD_FETCH_MAX:]  # 超量时保最近的
    for i in range(0, len(targets), _CARD_FETCH_BATCH):
        batch = targets[i : i + _CARD_FETCH_BATCH]
        cmd = [
            "lark-cli",
            "--profile",
            cli_profile,
            "im",
            "+messages-mget",
            "--as",
            "user",
            "--message-ids",
            ",".join(batch),
            "--no-reactions",
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=_CARD_FETCH_TIMEOUT)
            except TimeoutError:
                proc.kill()
                print(f"[thread] user 身份补捞卡片正文超时（{len(batch)} 条）", flush=True)
                continue
            if proc.returncode != 0:
                raw_err = stderr.decode("utf-8", errors="replace")
                if _user_auth_missing(raw_err):
                    _no_user_auth_until[cli_profile] = time.monotonic() + _NO_USER_AUTH_TTL
                    print(
                        f"[thread] lark-cli profile {cli_profile} 没有 user 授权，别人卡片的正文"
                        f"读不到；{_NO_USER_AUTH_TTL // 60} 分钟内不再试"
                        f"（补授权：lark-cli --profile {cli_profile} auth login）",
                        flush=True,
                    )
                    break
                err = " ".join(raw_err.split())[:200]  # 压成一行，别把整段 JSON 倒进日志
                print(f"[thread] 补捞卡片正文失败 rc={proc.returncode}: {err}", flush=True)
                continue
            payload = json.loads(stdout.decode("utf-8", errors="replace"))
        except Exception as e:
            print(f"[thread] 补捞卡片正文异常: {e}", flush=True)
            continue

        for item in (payload.get("data") or {}).get("messages") or []:
            mid = item.get("message_id") or ""
            body = _unwrap_card(item.get("content") or "")
            if not mid or not body:
                continue
            if len(body) > _CARD_FETCH_CHARS:
                body = body[:_CARD_FETCH_CHARS] + "…（正文过长已截断）"
            out[mid] = body

    return out


def _read_card(msg) -> tuple[str, bool]:
    """消息里带的卡片正文，和「是不是还没内容的占位卡」。读不出来返回 ("", False)。"""
    try:
        text = card_text(json.loads(msg.body.content if msg.body else ""))
    except Exception:
        return "", False
    if is_loading(text):
        return "", True
    if len(text) > _CARD_FETCH_CHARS:
        text = text[:_CARD_FETCH_CHARS] + "…（正文过长已截断）"
    return text, False


def _needs_user_fetch(msg, feishu: Optional["FeishuClient"] = None) -> bool:
    """这条卡片的正文 bot 身份没读到、缓存里也没有 → 值得借 user 身份补捞。"""
    if (msg.msg_type or "") != "interactive" or not (msg.message_id or ""):
        return False
    if feishu is not None and feishu.get_card_text(msg.message_id):
        return False  # bot 自己发的卡片，缓存里有真身
    text, loading = _read_card(msg)
    return not text and not loading


async def fetch_unreadable_cards(msgs: list, feishu, cli_profile: str) -> dict[str, str]:
    """bot 身份没读到正文的卡片，借 user 身份补捞。返回 message_id → 正文，交给 _extract。"""
    need = [m.message_id for m in msgs if _needs_user_fetch(m, feishu)]
    direct = sum(
        1 for m in msgs if (m.msg_type or "") == "interactive" and not feishu.get_card_text(m.message_id or "")
    ) - len(need)
    if direct:
        print(f"[thread] 卡片正文: bot 身份直接读到 {direct} 条", flush=True)
    if not need:
        return {}
    got = await _fetch_card_texts_as_user(need, cli_profile) if cli_profile else {}
    print(f"[thread] 卡片正文补捞: 需要 {len(need)} 条，捞到 {len(got)} 条", flush=True)
    return got


def _degraded_card_text(obj: dict, msg) -> str:
    """正文取不到的卡片 → 一行痕迹。不是这种退化形态则返回 ""。

    读消息时没带 card_msg_content_type（或者平台不认它）时，interactive 的正文（markdown、
    表格、按钮）一律不给，content 退化成 post 式的二维数组：
        {"title": null, "elements": [[{"tag":"img","image_key":"img_v3_..."},
                                      {"tag":"text","text":" "}]]}
    那个 image_key 不是卡片截图，是 Lark 的通用占位插图——多条毫不相干的消息共用
    同一个 key，下下来只是一张火箭图，零信息，所以不当附件抓。它也确实下不动：bot
    身份 GET messages/{id}/resources 返回 400 / 234043 Unsupported message type，
    只有 user 身份取得到。

    这行痕迹是最后的兜底：缓存、bot 身份直接读、借 user 身份补捞三条都落空才走到这里。sender 是自然人时必然是转发进来的——人只能转发
    卡片，发不出卡片。
    """
    elements = obj.get("elements")
    if not isinstance(elements, list) or not any(isinstance(row, list) for row in elements):
        return ""

    hit = False
    texts: list[str] = []
    for row in elements:
        if not isinstance(row, list):
            continue
        for node in row:
            if not isinstance(node, dict):
                continue
            tag = node.get("tag", "")
            if tag == "img" and node.get("image_key"):
                hit = True
            elif tag == "text":
                t = str(node.get("text") or "").strip()
                if t:
                    texts.append(t)
                    hit = True

    if not hit:
        return ""

    sender_type = (msg.sender.sender_type or "") if getattr(msg, "sender", None) else ""
    who = "转发进来的卡片" if sender_type == "user" else "卡片"
    hint = f"[{who} · Lark 不回传正文，user 身份也没捞回来——需要内容就让用户补一句文字/截图，或按关键词搜原消息]"

    title = obj.get("title")
    parts = [str(title).strip()] if isinstance(title, str) and title.strip() else []
    parts.extend(texts)
    parts.append(hint)
    return " ".join(parts)


def _extract(msg, feishu: Optional["FeishuClient"] = None, card_texts: dict | None = None) -> tuple[str, list[dict]]:
    """
    从消息体提取纯文本和附件描述。
    attachments: [{"kind": "image"|"file"|"audio"|"media", "key": "...", "name": "..."}]

    feishu: 传入则本 bot 发过的卡片优先用它维护的文本缓存。
    card_texts: message_id → 正文，fetch_unreadable_cards 补捞回来的，前两条都落空时用。
    """
    msg_type = msg.msg_type or ""
    body = msg.body
    content = body.content if body else ""
    if not content:
        return "", []
    try:
        obj = json.loads(content)
    except Exception:
        return "", []

    if msg_type == "text":
        text = strip_lark_mentions(obj.get("text", ""), msg.mentions)
        return text, []

    if msg_type == "post":
        text = strip_lark_mentions(parse_post_content(content), msg.mentions)
        image_keys = extract_post_image_keys(content)
        atts = [{"kind": "image", "key": k, "name": ""} for k in image_keys]
        return text, atts

    if msg_type == "image":
        key = obj.get("image_key", "")
        return "", ([{"kind": "image", "key": key, "name": ""}] if key else [])

    if msg_type == "file":
        key = obj.get("file_key", "")
        name = obj.get("file_name", "") or "file"
        return f"[文件: {name}]", ([{"kind": "file", "key": key, "name": name}] if key else [])

    if msg_type == "audio":
        key = obj.get("file_key", "")
        return "[语音]", ([{"kind": "audio", "key": key, "name": ""}] if key else [])

    if msg_type == "media":
        key = obj.get("file_key", "")
        name = obj.get("file_name", "") or "video"
        return f"[视频: {name}]", ([{"kind": "media", "key": key, "name": name}] if key else [])

    if msg_type == "sticker":
        return "[表情]", []

    if msg_type == "interactive":
        # 本 bot 自己发的先用缓存：那是发送时的原文，没截断
        cached = feishu.get_card_text(msg.message_id or "") if feishu is not None else ""
        if cached:
            return cached, []
        text, loading = _read_card(msg)
        if text or loading:
            return text, []
        # 都读不到也要留一行痕迹，别让这条消息在上下文里凭空消失
        return (card_texts or {}).get(msg.message_id or "") or _degraded_card_text(obj, msg) or "[卡片，没有文字]", []

    return f"[{msg_type}]", []


def _sender_label(msg, name_map: dict | None = None, bot_names: dict | None = None, self_app_id: str = "") -> str:
    """给消息发送者取一个可读 label。

    bot（sender_type=="app"，id 是 app_id）：
      查 bot_names 表 → 显示名；本 bot 自己额外加 "(自己)" 后缀，免得模型把
      别的 bot（如 GPT）的发言当成自己的历史；表里没有 → bot_<app_id末6>。
    人类（sender_type=="user"，id 是 open_id）：
      contact 解析出的真名 > mention 里同 id 的 name > user_<open_id末6>。"""
    sender = msg.sender
    if not sender:
        return "unknown"
    sid = sender.id or ""

    if (sender.sender_type or "") == "app":
        nm = (bot_names or {}).get(sid, "")
        if self_app_id and sid == self_app_id:
            return f"{nm}(自己)" if nm else "bot(自己)"
        if nm:
            return nm
        return f"bot_{sid[-6:]}" if sid else "bot"

    # 1) contact.v3.user.batch 解析出的真实姓名（build_thread_context 预先批量解析）
    resolved = (name_map or {}).get(sid, "")
    if resolved:
        return resolved
    # 2) 该 sender 若在某条消息里被 @ 过，mention 里带 name，可直接用
    for m in msg.mentions or []:
        mid = getattr(m, "id", "") or ""
        mname = getattr(m, "name", "") or ""
        if mid and mid == sid and mname:
            return mname
    # 3) 兜底：open_id 末 6 位
    if sid:
        return f"user_{sid[-6:]}"
    return "unknown"


async def _render_messages(
    feishu: FeishuClient, msgs: list, cli_profile: str = "", marks: dict | None = None
) -> tuple[list[str], list[str]]:
    """把一组消息渲染成「[序号] 发送者 (时间): 正文」，顺带下载其中的附件。

    marks: message_id → 跟在发送者后面的标注（如「被引用」）。
    返回 (lines, downloaded_paths)。
    """
    # 批量把 sender open_id 解析成真实姓名（bot 自己的消息不需要解析）。
    # 一次接口拿完，_sender_label 直接查表，失败自动回退 user_<末6位>。
    sender_ids = [
        (m.sender.id or "") for m in msgs if m.sender and (m.sender.sender_type or "") != "app" and (m.sender.id or "")
    ]
    try:
        name_map = await feishu.batch_resolve_names(sender_ids) if sender_ids else {}
    except Exception as e:
        print(f"[thread] 批量解析姓名失败（回退末6位）: {e}", flush=True)
        name_map = {}

    # bot（app_id）名字走静态表；本 bot 自己的 app_id 用于标 "(自己)"
    bot_names = _bot_names()
    self_app_id = getattr(feishu, "_app_id", "") or ""

    card_texts = await fetch_unreadable_cards(msgs, feishu, cli_profile)

    # 并发下载所有附件
    download_tasks = []
    download_meta = []  # [(kind, display_name), ...]
    per_msg_indices: list[list[int]] = []  # 每条消息对应 download_tasks 的下标列表

    for m in msgs:
        att_indices = []
        _text, atts = _extract(m, feishu, card_texts)
        for att in atts:
            if not att["key"]:
                continue
            task = feishu.download_file(m.message_id, att["key"], msg_type=att["kind"], file_name=att["name"])
            att_indices.append(len(download_tasks))
            download_tasks.append(task)
            download_meta.append((att["kind"], att["name"] or att["key"][:8]))
        per_msg_indices.append(att_indices)

    if download_tasks:
        results = await asyncio.gather(*download_tasks, return_exceptions=True)
    else:
        results = []

    # 组装上下文文本
    lines = []
    all_paths = []
    for seq, m in enumerate(msgs, 1):
        text, _atts = _extract(m, feishu, card_texts)
        sender = _sender_label(m, name_map, bot_names, self_app_id)
        time_str = _fmt_time(m.create_time)
        header = f"[{seq}] {sender}"
        mark = (marks or {}).get(m.message_id or "", "")
        if mark:
            header += f"（{mark}）"
        if time_str:
            header += f" ({time_str})"

        if text:
            lines.append(f"{header}: {text}")
        else:
            lines.append(f"{header}:")

        for ai in per_msg_indices[seq - 1]:
            kind, display_name = download_meta[ai]
            result = results[ai]
            if isinstance(result, Exception):
                lines.append(f"    · [{kind} 下载失败: {display_name}]")
            else:
                lines.append(f"    · 附件({kind}): {result}")
                all_paths.append(result)

    return lines, all_paths


# 话题上下文每次最多从话题末尾往回拉多少条；last_seen 不在这段里时只带最近
# THREAD_FALLBACK_TAIL 条。
THREAD_FETCH_LIMIT = 200
THREAD_FALLBACK_TAIL = 30


def _drop_placeholders(msgs: list, feishu) -> list:
    """去掉还停在「思考中」的占位卡：没有内容可给，还会占名额、让「没有新消息」变成「有 1 条」。
    本条任务自己的占位卡和拉历史是同时发的，这里就能看到它。"""

    def empty(m) -> bool:
        if (m.msg_type or "") != "interactive" or feishu.get_card_text(m.message_id or ""):
            return False
        return _read_card(m)[1]

    return [m for m in msgs if not empty(m)]


_KIND_LABELS = {"image": "[图片]", "interactive": "[卡片]"}


def _human_words(msgs: list) -> list[str]:
    """这些消息里人说的话，一条一项（图片这类没有文字的写成 [图片]）。bot 发的不算。"""
    words = []
    for m in msgs:
        if m.sender is None or (m.sender.sender_type or "") == "app":
            continue
        kind = m.msg_type or ""
        if kind in _KIND_LABELS:
            words.append(_KIND_LABELS[kind])
            continue
        text, atts = _extract(m)
        if kind == "post" and atts:
            text = f"[图片] {text}"
        if text.strip():
            words.append(text.strip())
    return words


def _since_last_bot(msgs: list) -> list:
    """最后一条 bot 消息之后的那几条。"""
    for i in range(len(msgs) - 1, -1, -1):
        if msgs[i].sender is not None and (msgs[i].sender.sender_type or "") == "app":
            return msgs[i + 1 :]
    return msgs


async def build_thread_context(
    feishu: FeishuClient,
    thread_id: str,
    last_seen_message_id: str,
    current_message_id: str,
    cli_profile: str = "",
    said: list[str] | None = None,
) -> tuple[str, list[str], str | None]:
    """
    构建话题上下文文本块，并下载历史消息里的附件。

    cli_profile: lark-cli 的 profile 名，用于借 user 身份补捞 bot 读不到的卡片正文
    （转发进来的卡片、本 bot 重启前发的旧卡片）。空则跳过补捞，退回占位提示。
    said: 传一个空列表进来，会装上这些消息里人说的话（只 @ 没写字时，卡片上拿它当这条消息的内容）。

    Returns:
        (context_text, downloaded_paths, error)
        context_text: 空字符串表示没有新增未见过的消息
        downloaded_paths: 历史消息里附件下载到本地的路径列表
        error: None 表示拉取成功（无论是否有新消息）；非空字符串表示拉取
               话题历史失败的原因（如缺权限），调用方据此区分"真没历史"与
               "读不到历史"，避免静默把缺权限当成没内容。
    """
    # 取话题最新的一段（不是最早的一段）：超过 THREAD_FETCH_LIMIT 条的长话题以前只拉
    # 开头那些，last_seen 落在拉取范围之外，于是「上次之后的消息」一条都认不出来——
    # 先发几条再单独 @ 的那一下就只剩空正文，回「读不到前面的消息」。
    try:
        msgs = await feishu.list_thread_messages(
            thread_id, limit=THREAD_FETCH_LIMIT, tail=True, stop_at=last_seen_message_id
        )
    except Exception as e:
        print(f"[thread] 拉取话题消息失败 thread={thread_id[:12]}...: {e}", flush=True)
        return "", [], str(e)

    if not msgs:
        return "", [], None

    # 注意：保留 bot (sender_type=="app") 自己的卡片消息，便于 /new 后让新 session
    # 能看到 bot 之前的回复脉络。loading 占位卡和无正文的卡片会在 _extract 里被过滤。
    # last_seen 要在含当前这条的完整列表里找：定时唤醒 / 续跑锚定的消息常常就是
    # 上次处理到的那条（last_seen == current），那是「没有新消息」，不是「找不到」。
    ids = [m.message_id or "" for m in msgs]
    pool = [m for m in msgs if (m.message_id or "") != current_message_id]
    if not last_seen_message_id:
        # 第一次在这个话题里处理消息 → 带上整段（最近 THREAD_FETCH_LIMIT 条）
        unseen = pool
        note = "按时间顺序"
        if len(msgs) >= THREAD_FETCH_LIMIT:
            note += f"；话题较长，只取最近 {THREAD_FETCH_LIMIT} 条"
        head = "话题历史"
    elif last_seen_message_id in ids:
        after = msgs[ids.index(last_seen_message_id) + 1 :]
        unseen = [m for m in after if (m.message_id or "") != current_message_id]
        head, note = "话题新增", "距上次处理后"
    else:
        # 上次处理的那条不在最近这段里（这期间又来了很多消息，或那条被撤回了）：
        # 只带最近 THREAD_FALLBACK_TAIL 条，不把整段重灌一遍，也不静默什么都不给。
        unseen = pool[-THREAD_FALLBACK_TAIL:]
        head, note = "话题最近", "上次处理的位置已不在可读范围，只带最近这些"
        print(
            f"[thread] last_seen 不在最近 {len(msgs)} 条里 thread={thread_id[:12]}...，退回最近 {len(unseen)} 条",
            flush=True,
        )

    unseen = _drop_placeholders(unseen, feishu)
    if not unseen:
        return "", [], None

    if said is not None:
        said.extend(_human_words(unseen))
    lines, all_paths = await _render_messages(feishu, unseen, cli_profile)

    prefix = f"【{head} · {len(unseen)} 条（{note}）】"
    context = prefix + "\n" + "\n".join(lines)
    return context, all_paths, None


# 普通群（非话题）只 @ 不写字时，往回看多久、最多几条。
CHAT_CONTEXT_WINDOW_SEC = 30 * 60
CHAT_CONTEXT_LIMIT = 15


async def build_chat_context(
    feishu: FeishuClient,
    chat_id: str,
    current_message_id: str,
    parent_id: str = "",
    cli_profile: str = "",
    now: float | None = None,
    said: list[str] | None = None,
) -> tuple[str, list[str], str | None]:
    """普通群里有人只 @ bot 不写字：把群里最近的消息（含附件）拼成上下文。

    常见的发法是先发图、再发问题、最后单独补一条 @；或者引用回复某条消息、只写 @。
    话题里有话题上下文兜底，普通群没有，于是这种 @ 以前被直接丢掉。

    取最近 CHAT_CONTEXT_WINDOW_SEC 内最新的 CHAT_CONTEXT_LIMIT 条（不含当前这条）；
    引用的那条（parent_id）不在里面就补到最前面，并标「被引用」。
    返回值同 build_thread_context。said 也同它，但这里拿到的多半是早就处理过的消息，
    所以只装被引用的那条；没引用就装最后一条 bot 消息之后人说的话。
    """
    start = int((now if now is not None else time.time()) - CHAT_CONTEXT_WINDOW_SEC)
    try:
        msgs = await feishu.list_chat_messages(chat_id, start, limit=CHAT_CONTEXT_LIMIT + 2)  # 多拿的是当前这条和占位卡
    except Exception as e:
        print(f"[chat] 拉取群消息失败 chat={chat_id[:12]}...: {e}", flush=True)
        return "", [], str(e)
    recent = _drop_placeholders([m for m in msgs if (m.message_id or "") != current_message_id], feishu)
    recent = recent[-CHAT_CONTEXT_LIMIT:]

    marks: dict[str, str] = {}
    if parent_id:
        marks[parent_id] = "被引用"
        if not any((m.message_id or "") == parent_id for m in recent):
            try:
                parent = await feishu.get_message(parent_id)
            except Exception as e:
                print(f"[chat] 拉取被引用消息失败 id={parent_id[:12]}...: {e}", flush=True)
                parent = None
            if parent is not None:
                recent.insert(0, parent)

    if not recent:
        return "", [], None

    if said is not None:
        quoted = [m for m in recent if (m.message_id or "") in marks]
        said.extend(_human_words(quoted or _since_last_bot(recent)))
    lines, all_paths = await _render_messages(feishu, recent, cli_profile, marks)
    context = f"【群里最近的消息 · {len(recent)} 条（按时间顺序）】\n" + "\n".join(lines)
    return context, all_paths, None


async def build_quoted_context(
    feishu: FeishuClient, parent_id: str, cli_profile: str = ""
) -> tuple[str, list[str], str | None]:
    """普通群里引用回复某条消息并 @ bot：把被引用的那条（含附件）拼成上下文。"""
    try:
        parent = await feishu.get_message(parent_id)
    except Exception as e:
        print(f"[chat] 拉取被引用消息失败 id={parent_id[:12]}...: {e}", flush=True)
        return "", [], str(e)
    if parent is None:
        return "", [], None
    lines, all_paths = await _render_messages(feishu, [parent], cli_profile)
    return "【用户引用的消息】\n" + "\n".join(lines), all_paths, None
