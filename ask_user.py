"""Claude 的 AskUserQuestion → Lark 提问卡片 → 用户点选 → 答案回给同一轮的模型。

链路（只在 claude print 后端 + stream-json 输入 + 全自动模式下打开，见
claude_runner.ask_user_supported）：

  1. spawn claude 时加 `--permission-prompt-tool stdio`。模型调 AskUserQuestion，CLI
     不再干等，而是往 stdout 发一条 control_request（subtype=can_use_tool,
     tool_name=AskUserQuestion, input={questions:[…]}）。
  2. runner 把 input 交给 dispatcher 的 on_ask_user：这里建一个 PendingAsk，
     dispatcher 把 question_card() 作为一条新消息发进话题（会推送通知）。
  3. 用户点按钮 / 提交表单 → card.action.trigger → answers_from_*() 拼出答案 →
     resolve() 把 future 置位。用户也可以直接在话题里打字回答（answers_from_text）。
  4. on_ask_user 拿到答案返回，runner 回 control_response：
     {"behavior":"allow","updatedInput":{...input,"answers":{问题: 答案}}}
     模型在同一轮里收到「Your questions have been answered …」接着干。
     超时（CC_LARK_ASK_TIMEOUT，默认 30 分钟）/ 卡片发不出去 → 回 deny，让模型把问题
     写进最终回复、结束本轮。

答案格式跟 Claude Code 自己的 UI 一致：单选是选项的 label，多选是 label 用 ", " 连起来；
「其他」里写的字原样当答案（和选项一起给时拼成「选项（补充：…）」）。
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import card_ui


def ask_timeout() -> float:
    try:
        return max(30.0, float(os.getenv("CC_LARK_ASK_TIMEOUT", "1800")))
    except ValueError:
        return 1800.0


@dataclass
class PendingAsk:
    ask_id: str
    questions: list[dict]
    user_id: str
    chat_id: str
    profile: str
    loop: asyncio.AbstractEventLoop
    future: asyncio.Future
    card_msg_id: str = ""
    created: float = field(default_factory=time.time)
    # 已经有人答了（卡片点选 / 打字）：防止两路同时进来答两次
    answered: dict | None = None
    answered_via: str = ""


_PENDING: dict[str, PendingAsk] = {}


def normalize_questions(inp: Any) -> list[dict]:
    """AskUserQuestion 的 input → [{"question","header","multi","options":[{"label","description"}]}]。"""
    qs = inp.get("questions") if isinstance(inp, dict) else None
    out: list[dict] = []
    if not isinstance(qs, list):
        return out
    for q in qs[:4]:
        if not isinstance(q, dict):
            continue
        text = str(q.get("question") or "").strip()
        if not text:
            continue
        opts = []
        for o in (q.get("options") or [])[:10]:
            if isinstance(o, dict) and str(o.get("label") or "").strip():
                opts.append({"label": str(o["label"]).strip(), "description": str(o.get("description") or "").strip()})
            elif isinstance(o, str) and o.strip():
                opts.append({"label": o.strip(), "description": ""})
        out.append(
            {
                "question": text,
                "header": str(q.get("header") or "").strip(),
                "multi": bool(q.get("multiSelect")),
                "options": opts,
            }
        )
    return out


def create(questions: list[dict], *, user_id: str, chat_id: str, profile: str) -> PendingAsk:
    loop = asyncio.get_running_loop()
    ask = PendingAsk(
        ask_id=uuid.uuid4().hex[:16],
        questions=questions,
        user_id=user_id,
        chat_id=chat_id,
        profile=profile,
        loop=loop,
        future=loop.create_future(),
    )
    _PENDING[ask.ask_id] = ask
    return ask


def get(ask_id: str) -> PendingAsk | None:
    return _PENDING.get(ask_id or "")


def discard(ask_id: str) -> None:
    _PENDING.pop(ask_id or "", None)


def _compose(labels: list[str], other: str) -> str:
    base = ", ".join(labels)
    if base and other:
        return f"{base}（补充：{other}）"
    return base or other


def answers_from_form(ask: PendingAsk, form_value: dict | None) -> tuple[dict | None, str]:
    """表单提交 → (答案, 错误提示)。每道题要么选了选项、要么「其他」里写了字。"""
    form_value = form_value if isinstance(form_value, dict) else {}
    answers: dict[str, str] = {}
    multi_q = len(ask.questions) > 1
    for i, q in enumerate(ask.questions):
        picked = form_value.get(f"q{i}")
        if isinstance(picked, list):
            raw = picked
        elif picked in (None, ""):
            raw = []
        else:
            raw = [picked]
        labels = []
        for v in raw:
            try:
                labels.append(q["options"][int(v)]["label"])
            except (ValueError, TypeError, IndexError):
                continue
        other = str(form_value.get(f"q{i}_other") or "").strip()
        ans = _compose(labels, other)
        if not ans:
            where = f"第 {i + 1} 题" if multi_q else "这道题"
            return None, f"{where}还没选（或者在「其他」里写一句）"
        answers[q["question"]] = ans
    return answers, ""


def answers_from_option(ask: PendingAsk, opt: Any) -> dict | None:
    """单题单选的一键按钮。"""
    if len(ask.questions) != 1:
        return None
    q = ask.questions[0]
    try:
        label = q["options"][int(opt)]["label"]
    except (ValueError, TypeError, IndexError):
        return None
    return {q["question"]: label}


def answers_from_text(ask: PendingAsk, text: str) -> dict:
    """用户直接在话题里打字回答：同一句话当作每道题的答案。"""
    text = (text or "").strip()
    return {q["question"]: text for q in ask.questions}


def resolve(ask: PendingAsk, answers: dict, *, via: str) -> bool:
    """把答案交给等着的那一轮。可以从回调线程调。已经答过 / 已失效返回 False。"""
    if ask.answered is not None or ask.future.done() or ask.ask_id not in _PENDING:
        return False
    ask.answered = answers
    ask.answered_via = via

    def _set():
        if not ask.future.done():
            ask.future.set_result(answers)

    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is ask.loop:
        _set()
    else:
        ask.loop.call_soon_threadsafe(_set)
    return True


# ── 卡片 ───────────────────────────────────────────────────────


def _question_block(q: dict, idx: int, total: int, *, on_card: bool = False) -> str:
    """题目 + 选项说明。on_card=True 时：没说明的选项不再列一遍（按钮 / 下拉框里就有），
    「可多选」也不写（下拉框占位字写了）。"""
    num = f"{idx + 1}. " if total > 1 else ""
    chip = f"<text_tag color='orange'>{q['header']}</text_tag> " if q["header"] else ""
    lines = [f"{chip}**{num}{q['question']}**"]
    if any(o["description"] for o in q["options"]):
        for o in q["options"]:
            if on_card and not o["description"]:
                continue
            desc = f"：{o['description']}" if o["description"] else ""
            lines.append(f"- **{o['label']}**{desc}")
    if q["multi"] and not on_card:
        lines.append("<font color='grey'>（可多选）</font>")
    return "\n".join(lines)


def _base_value(ask: PendingAsk) -> dict:
    return {
        "action": "ask_answer",
        "ask_id": ask.ask_id,
        "cid": ask.chat_id,
        "profile": ask.profile,
        "_cc_uid": ask.user_id,
    }


def _other_input(i: int) -> dict:
    return {
        "tag": "input",
        "name": f"q{i}_other",
        "placeholder": card_ui.plain("都不合适？写你的回答"),
        "width": "fill",
    }


def question_card(ask: PendingAsk) -> dict:
    """提问卡：单题单选（≤6 个选项）给一排按钮点一下就提交；其余走表单。"""
    base = _base_value(ask)
    qs = ask.questions
    quick = len(qs) == 1 and not qs[0]["multi"] and 1 <= len(qs[0]["options"]) <= 6
    els: list[dict] = []
    form_els: list[dict] = []
    for i, q in enumerate(qs):
        block = card_ui.md(_question_block(q, i, len(qs), on_card=True))
        if quick:
            els += block
            els.append(
                card_ui.button_row(
                    [
                        card_ui.button(
                            o["label"][:40], {**base, "opt": j}, type="primary" if j == 0 else "default", size="medium"
                        )
                        for j, o in enumerate(q["options"])
                    ]
                )
            )
            form_els.append(_other_input(i))
            continue
        form_els += block
        if q["options"]:
            form_els.append(
                {
                    "tag": "multi_select_static" if q["multi"] else "select_static",
                    "name": f"q{i}",
                    "placeholder": card_ui.plain("可多选" if q["multi"] else "选一个"),
                    "width": "fill",
                    "options": [
                        {"text": card_ui.plain(o["label"][:60]), "value": str(j)} for j, o in enumerate(q["options"])
                    ],
                }
            )
        form_els.append(_other_input(i))
    submit = {
        "tag": "button",
        "name": "ask_submit",
        "text": card_ui.plain("发送" if quick else "提交"),
        "type": "default" if quick else "primary_filled",
        "form_action_type": "submit",
        "behaviors": [{"type": "callback", "value": {**base, "form": 1}}],
    }
    if quick:
        # 一键按钮那种：表单只给「自己写」用，输入框和发送钮放一行，别比选项还显眼
        form_els = [
            {
                "tag": "column_set",
                "flex_mode": "none",
                "horizontal_spacing": "8px",
                "columns": [
                    {
                        "tag": "column",
                        "width": "weighted",
                        "weight": 1,
                        "vertical_align": "center",
                        "elements": form_els,
                    },
                    {"tag": "column", "width": "auto", "vertical_align": "center", "elements": [submit]},
                ],
            }
        ]
    else:
        form_els.append(submit)
    els.append({"tag": "form", "name": "ask_form", "elements": form_els})
    mins = int(ask_timeout() // 60)
    els.append(card_ui.note(f"也可以直接在话题里回复 · {mins} 分钟内有效"))
    first = qs[0]["question"] if qs else ""
    return card_ui.card(els, head=card_ui.header("ask", force=True), summary="❓ " + card_ui.summary_text(first, 50))


def question_text(ask: PendingAsk) -> str:
    """提问卡的纯文字版（文本快照 / 降级用）。"""
    parts = ["❓ **等你回答**"]
    for i, q in enumerate(ask.questions):
        parts.append(_question_block(q, i, len(ask.questions)))
        if q["options"] and not any(o["description"] for o in q["options"]):
            parts.append("\n".join(f"- {o['label']}" for o in q["options"]))
    return "\n\n".join(parts)


def answers_brief(answers: dict, limit: int = 80) -> str:
    vals = [str(v) for v in answers.values()]
    text = "；".join(dict.fromkeys(vals))
    return text if len(text) <= limit else text[: limit - 1] + "…"


def answered_card(ask: PendingAsk, answers: dict) -> tuple[dict, str]:
    lines = []
    for q in ask.questions:
        lines.append(f"**{q['question']}**\n→ {answers.get(q['question'], '（没回答）')}")
    via = "（在话题里打字回答）" if ask.answered_via == "text" else ""
    text = "\n\n".join(lines)
    card = card_ui.card(
        card_ui.md(text) + ([card_ui.note(via)] if via else []),
        head=card_ui.header("answered", force=True),
        summary="✅ 已回答：" + answers_brief(answers, 40),
    )
    return card, "✅ **已回答**\n\n" + text


def expired_card(ask: PendingAsk, reason: str) -> tuple[dict, str]:
    lines = [f"~~{q['question']}~~" for q in ask.questions]
    text = "\n".join(lines) + f"\n\n{reason}"
    card = card_ui.card(
        card_ui.md(text), head=card_ui.header("expired", force=True), summary=card_ui.with_icon("⌛", reason[:40])
    )
    return card, "⌛ " + text
