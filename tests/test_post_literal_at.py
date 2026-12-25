"""帖子正文里的 <at> 按字面显示：贴提示词 / 指令原文不会把里面提到的人叫起来。

背景（2026-12-22）：派活顶楼贴「完整任务提示词」，提示词里教子 agent 怎么 @ 审稿 bot 的
`<at user_id="ou_…">西门富贵</at>` 被 Lark 解析成真 @，审稿 bot 提前被叫起来白跑一轮。
实测 Lark 对 post 的 text 元素很宽松：user_id= / open_id= / id=、带不带引号、属性前后有空格
都认，缺 `</at>` 的开标签会吞到后面第一个 `</at>`；大写 <AT> 不认。
"""

import asyncio
import json
import re
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import lark_oapi as lark
import pytest

from feishu_client import FeishuClient, literal_at_text

OID = "ou_379619a588a8f5062fb9e1101fbf014e"

# Lark 会当成 @ 的开头：`<at` 后面跟空白 / `>` / `/`，以及 `</at>`
_PARSEABLE = re.compile(r"</?at(?:[\s>/]|$)")


@pytest.mark.parametrize(
    "src, want",
    [
        (f'用真实 mention <at user_id="{OID}">西门富贵</at> 请他审', "用真实 mention @西门富贵 请他审"),
        (f"卡片写法 <at id={OID}></at> 也算", f"卡片写法 @{OID} 也算"),
        (f'<at open_id="{OID}">V3</at>', "@V3"),
        (f"<at user_id={OID}>不带引号</at>", "@不带引号"),
        (f'<at  user_id = "{OID}" >前后有空格</at>', "@前后有空格"),
        ('<at user_id="all">所有人</at> 注意', "@所有人 注意"),
        ('<at user_id="all"></at>', "@all"),
        ('<at email="a@b.co"></at>', "@a@b.co"),
    ],
)
def test_at_tags_become_plain_names(src, want):
    assert literal_at_text(src) == want


def test_unclosed_open_tag_does_not_swallow_the_next_one():
    src = f'A <at user_id="{OID}"> 没闭合 | B <at user_id={OID}>名字</at> 完'
    out = literal_at_text(src)
    assert out == f"A @{OID} 没闭合 | B @名字 完"
    assert not _PARSEABLE.search(out)


@pytest.mark.parametrize(
    "src",
    [
        f'标题被截断 <at user_id="{OID}',  # 截在属性中间，没有 `>`
        "结尾只剩 <at",
        "落单的闭标签 </at> 在这",
        "截断的闭标签 </at",
        "<at></at>",
        "look <at this> thing",  # 不像在 @ 人：内容留着，只是认不出来
    ],
)
def test_leftovers_are_not_parseable(src):
    out = literal_at_text(src)
    assert not _PARSEABLE.search(out)
    assert "＜" in out
    # 除了那个尖括号，别的字一个不少
    assert out.replace("＜", "<") == src


@pytest.mark.parametrize(
    "src",
    [
        "",
        "没有标签的普通提示词",
        "a < b 而且 c > d",
        "<attr x=1>",
        "<atom>",
        '<AT user_id="x">大写 Lark 不认</AT>',
        "看 https://x.y/at?id=1 这个链接",
        "格式 `@西门富贵`",
    ],
)
def test_text_without_at_tags_is_untouched(src):
    assert literal_at_text(src) == src


def test_idempotent():
    src = f'<at user_id="{OID}">甲</at> 和 <at id={OID}></at> 和 </at> 和 <at user_id="x'
    once = literal_at_text(src)
    assert literal_at_text(once) == once


# ── 两个发帖入口：正文、标题都过一遍，mention_open_id 仍是真 @ ──────────


def _client_capturing(sent: list) -> FeishuClient:
    lc = lark.Client.builder().app_id("x").app_secret("y").build()
    client = FeishuClient(lc, app_id="cli_app_123456", app_secret="y", label="spx")

    async def _ok(req):
        sent.append(req)
        return NS(success=lambda: True, data=NS(message_id="om_new"), code=0, msg="")

    client.client = NS(im=NS(v1=NS(message=NS(acreate=AsyncMock(side_effect=_ok), areply=AsyncMock(side_effect=_ok)))))
    return client


def _post_of(req) -> dict:
    return json.loads(req.request_body.content)["zh_cn"]


def test_send_post_to_chat_keeps_real_mention_and_defuses_body():
    sent: list = []
    client = _client_capturing(sent)
    prompt = f'【完整任务提示词】\n在本话题用 <at user_id="{OID}">西门富贵</at> 请他审'
    mid = asyncio.run(
        client.send_post_to_chat(
            "oc_g", title=f'🤖 <at user_id="{OID}">西门富贵</at> 审稿', body_text=prompt, mention_open_id="ou_owner"
        )
    )
    assert mid == "om_new"
    post = _post_of(sent[0])
    line = post["content"][0]
    # 只有 mention_open_id 那一个真 @
    assert [el for el in line if el["tag"] == "at"] == [{"tag": "at", "user_id": "ou_owner"}]
    body = "".join(el.get("text", "") for el in line if el["tag"] == "text")
    assert "@西门富贵 请他审" in body
    assert not _PARSEABLE.search(body)
    assert post["title"] == "🤖 @西门富贵 审稿"


def test_reply_post_defuses_body():
    sent: list = []
    client = _client_capturing(sent)
    asyncio.run(
        client.reply_post("om_anchor", title="➕ 追加指令", body_text=f"【完整指令】\n改完 <at id={OID}></at> 再送一轮")
    )
    post = _post_of(sent[0])
    line = post["content"][0]
    assert all(el["tag"] == "text" for el in line)
    assert line[0]["text"] == f"【完整指令】\n改完 @{OID} 再送一轮"
