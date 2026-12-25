"""读回来的卡片 JSON → 文字（card_reader），以及它怎么进话题上下文。

形状取自 2026-12-25 用 card_msg_content_type=user_card_content 读到的真实卡片（14 个群 1129 张）。
"""

import json
from types import SimpleNamespace as NS
from unittest import mock

import lark_oapi as lark
import pytest

import card_ui
import thread_context
from card_reader import card_text
from feishu_client import FeishuClient, _card_dict
from lark_md import normalize_lark_md


def _md(content, **kw):
    return {"tag": "markdown", "element_id": "_1", "content": content, **kw}


def _msg(card, mid="om_1", sender="app"):
    return NS(
        msg_type="interactive",
        body=NS(content=json.dumps(card, ensure_ascii=False)),
        mentions=[],
        message_id=mid,
        create_time="1798199835996",
        sender=NS(sender_type=sender, id="cli_other"),
    )


_PLACEHOLDER = {"title": None, "elements": [[{"tag": "img", "image_key": "img_v3_x"}, {"tag": "text", "text": " "}]]}


def test_finished_run_card_reads_as_title_and_conclusion():
    card = card_ui.card(
        [
            card_ui.panel("🔍 过程 · 2 步（点开看）", [_md("🔧 **执行命令：** `ls`"), card_ui.hr(), _md("中间叙述")]),
            *card_ui.md("结论：改好了"),
            card_ui.note("5k tokens"),
        ],
        head=card_ui.header("done", "✅ 已完成 · 9s", tags=["opus", "high"], force=True),
        summary="✅",
    )
    assert card_text(card) == "【✅ 已完成 · 9s】\n结论：改好了\n5k tokens"


def test_progress_of_a_stopped_run_is_kept():
    """停止 / 报错的卡片，跑出来的东西就在面板里，不能当「过程」跳过。"""
    card = card_ui.card([card_ui.text_panel("🔍 停止前的进度（点开看）", "查到一半：A 表没问题"), _md("⏹ 已停止")])
    assert "查到一半：A 表没问题" in card_text(card)


def test_text_comes_back_without_what_sending_added():
    """分段标签、<font>、躲网关用的不可见字符都是发送时加的，agent 抄走的命令必须原样能跑。"""
    sent = normalize_lark_md("先 `sleep 30` 再看")
    assert "\u2060" in sent, "用例前提：这一句发送时会插不可见字符"
    long = _card_dict("第一段" + "字" * 2790 + "\n" + "第二段")
    assert card_text({"elements": [_md(sent), _md("<font color='grey'>灰字</font>")]}) == "先 `sleep 30` 再看\n灰字"
    assert "（续" not in card_text(long) and card_text(long).endswith("\n第二段")


def test_schema_1_card():
    """别的系统的告警 / 转发进来的卡片多半是 1.0：div + fields + note + action。"""
    card = {
        "config": {"wide_screen_mode": True},
        "header": {"title": {"tag": "plain_text", "content": "打款提醒"}},
        "elements": [
            {
                "tag": "div",
                "text": {"tag": "lark_md", "content": "**PO-12**"},
                "fields": [{"is_short": True, "text": {"tag": "lark_md", "content": "金额：100"}}],
            },
            {"tag": "action", "actions": [{"tag": "button", "text": {"tag": "plain_text", "content": "同意"}}]},
            {"tag": "note", "elements": [{"tag": "plain_text", "content": "来自财务"}]},
        ],
    }
    assert card_text(card) == "【打款提醒】\n**PO-12**\n金额：100\n来自财务"


def test_nested_columns_and_tables():
    table = card_ui.table([card_ui.col("k", "名称"), card_ui.col("v", "状态")], [{"k": "A", "v": [{"text": "好"}]}])
    card = {
        "schema": "2.0",
        "body": {
            "elements": [
                {"tag": "column_set", "columns": [{"tag": "column", "elements": [_md("左")]}, {"tag": "column"}]},
                table,
            ]
        },
    }
    assert card_text(card) == "左\n- 名称：A　状态：好"


@pytest.mark.parametrize("junk", [None, [], "x", {}, {"body": None}, {"elements": "x"}, _PLACEHOLDER])
def test_unreadable_shapes_give_nothing(junk):
    assert card_text(junk) == ""


# ── 进话题上下文 ─────────────────────────────────────────────


async def test_readable_cards_never_start_lark_cli(monkeypatch, capsys):
    spawn = mock.AsyncMock(side_effect=AssertionError("不该再起 lark-cli"))
    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)
    feishu = NS(get_card_text=lambda mid: "自己的原文" if mid == "om_own" else "")
    msgs = [
        _msg({"schema": "2.0", "body": {"elements": [_md("别的 bot 的结论")]}}, "om_a"),
        _msg(_card_dict("", loading=True), "om_loading"),
        _msg({"schema": "2.0", "body": {"elements": [_md("被截过的")]}}, "om_own"),
    ]
    got = await thread_context.fetch_unreadable_cards(msgs, feishu, "main")
    assert got == {} and spawn.await_count == 0
    texts = [thread_context._extract(m, feishu, got)[0] for m in msgs]
    assert texts == ["别的 bot 的结论", "", "自己的原文"]
    assert "补捞" not in capsys.readouterr().out


async def test_unreadable_card_still_falls_back_and_says_so(monkeypatch, capsys):
    monkeypatch.setattr(thread_context, "_fetch_card_texts_as_user", mock.AsyncMock(return_value={"om_x": "捞回来的"}))
    feishu = NS(get_card_text=lambda mid: "")
    bad = _msg(_PLACEHOLDER, "om_x")
    got = await thread_context.fetch_unreadable_cards([bad], feishu, "main")
    assert thread_context._extract(bad, feishu, got)[0] == "捞回来的"
    assert "卡片正文补捞: 需要 1 条，捞到 1 条" in capsys.readouterr().out
    assert "没捞回来" in thread_context._extract(bad, feishu, {})[0]


def test_card_without_any_text_leaves_a_trace():
    img = _msg({"schema": "2.0", "body": {"elements": [{"tag": "img", "img_key": "k"}]}})
    assert thread_context._extract(img)[0] == "[卡片，没有文字]"


def test_long_card_from_someone_else_is_capped():
    text = thread_context._extract(_msg({"elements": [_md("字" * 9000)]}))[0]
    assert len(text) < 4100 and text.endswith("（正文过长已截断）")


async def test_every_message_read_asks_for_the_card_content():
    """少带一处，那条路读到的卡片又只剩占位图。"""
    seen = []

    async def call(req):
        seen.append(dict(req.queries))
        return NS(success=lambda: True, data=NS(items=[], has_more=False, page_token=""))

    c = FeishuClient(lark.Client.builder().app_id("x").app_secret("y").build(), app_id="cli_x", app_secret="y")
    c.client = NS(im=NS(v1=NS(message=NS(alist=call, aget=call))))
    await c.list_thread_messages("omt_1")
    await c.list_chat_messages("oc_1", 0)
    await c.get_message("om_1")
    assert [q["card_msg_content_type"] for q in seen] == ["user_card_content"] * 3
