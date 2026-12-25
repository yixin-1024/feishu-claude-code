"""卡片里 @ 了 Lark 不认的 id：降成纯文字重发，不让整张卡定格。

背景（2026-12-22）：反思轮自己写测试时，一条 Bash 命令里带了示例
`<at user_id="ou_…">西门富贵</at>`。命令显示在卡片过程区的行内代码里，命令自带的反引号把
行内代码提前闭合，后面的 <at> 就被卡片当成真 @。id 无效，Lark 回
230099 / ErrCode 100290 "there is an invalid user resource (at/person) in your card"，
此后这张卡每次更新都带着这一步、每次都被拒：原样重试 4 次 × 十几轮，卡片定格在「运行中」，
结论退回纯文本。
"""

import asyncio
import json
import os
import re
import sys
from unittest import mock

os.environ.setdefault("FEISHU_APP_ID", "test-app-id")
os.environ.setdefault("FEISHU_APP_SECRET", "test-app-secret")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

import card_ui
import feishu_client
from feishu_client import FeishuApiError, defuse_at_text, defuse_card_ats, literal_at_text
from relay import tool_trace

BAD = "ou_…"
BAD2 = "ou_from_another_app"
GOOD = "ou_22399c56976e02ed6dd204b76794b2c2"

# Lark 会当成 @ 的开头
_PARSEABLE = re.compile(r"</?at(?:[\s>/]|$)")
_AT = re.compile(r"""<at\b[^<>]*?\b(?:user_id|open_id|ids?)\s*=\s*["']?([^"'\s>]+)""")


def _client():
    return feishu_client.FeishuClient(mock.MagicMock(), app_id="cli_x", app_secret="secret")


def _reject(bad: str):
    return mock.Mock(
        success=lambda: False,
        code=230099,
        msg="Failed to create card content, ext=ErrCode: 100290; ErrMsg: there is an invalid "
        f"user resource (at/person) in your card; ErrorValue: {bad}; ",
    )


def _lark(valid=(GOOD,)):
    """假 Lark：卡片 markdown 里 @ 了不在 valid 里的 id 就整张拒收，报第一个无效 id。"""
    calls = []

    async def apatch(req):
        card = json.loads(req.request_body.content)
        calls.append(card)
        for el in card_ui.iter_elements(card["body"]["elements"]):
            if el.get("tag") != "markdown":
                continue
            for oid in _AT.findall(el.get("content") or ""):
                if oid not in valid:
                    return _reject(oid)
        return mock.Mock(success=lambda: True)

    return calls, apatch


def _n_tables(card: dict) -> int:
    """卡片里真会渲染成表格的个数（代码块里的不算）。"""
    big = card_ui.TABLE_LIMIT * 10
    return sum(
        big - card_ui.limit_md_tables(el["content"], big)[1]
        for el in card_ui.iter_elements(card["body"]["elements"])
        if el.get("tag") == "markdown"
    )


def _md_of(card: dict) -> str:
    return "\n".join(
        el["content"] for el in card_ui.iter_elements(card["body"]["elements"]) if el.get("tag") == "markdown"
    )


# ── 纯函数 ───────────────────────────────────────────────────────────


def test_defuse_keeps_every_character_but_the_bracket():
    src = f'echo "<at user_id=\\"{BAD}\\">西门富贵</at>" && grep "</at>" x'
    out = defuse_at_text(src)
    assert not _PARSEABLE.search(out)
    assert out.replace("＜", "<") == src
    assert out.count("＜") == 3


@pytest.mark.parametrize("src", ["", "ls -la", "a < b && c > d", "<attr>", "cat <atom.txt", "格式 `@名字`"])
def test_defuse_leaves_other_text_alone(src):
    assert defuse_at_text(src) == src


def test_literal_only_ids_keeps_the_valid_mentions():
    src = f'请 <at id={GOOD}></at> 看；示例 <at user_id="{BAD}">西门富贵</at>；多人 <at ids={GOOD},{BAD}></at>'
    out = literal_at_text(src, {BAD})
    assert f"请 <at id={GOOD}></at> 看" in out  # 有效的 @ 原样留着
    assert "示例 @西门富贵；" in out
    assert f"多人 @{GOOD},{BAD}" in out  # 里面混着无效 id 的整个降掉
    assert literal_at_text(src, {"ou_other"}) == src


def test_defuse_card_ats_returns_a_new_card():
    card = card_ui.card(card_ui.md(f'<at user_id="{BAD}">甲</at>'))
    out = defuse_card_ats(card)
    assert _md_of(out) == "@甲"
    assert BAD in _md_of(card)


# ── 过程区：命令原文里的 <at> 认不出来 ───────────────────────────────


def test_tool_step_cannot_mention_anyone():
    # 命令里自带反引号：行内代码被提前闭合，后面的标签落在代码外面
    cmd = f"cat > t.py <<'EOF' 教子 agent 写 `<at user_id=\"{BAD}\">西门富贵</at>` 被解析 EOF"
    line = tool_trace.format_tool("Bash", {"command": cmd})
    assert not _PARSEABLE.search(line)
    assert "西门富贵" in line and BAD in line  # 原文还看得出来
    assert line.replace("＜", "<") == tool_trace._format_tool_raw("Bash", {"command": cmd})


def test_tool_step_without_at_is_unchanged():
    for name, inp in [("Bash", {"command": "ls -la | grep a"}), ("Read", {"file_path": "/tmp/x"})]:
        assert tool_trace.format_tool(name, inp) == tool_trace._format_tool_raw(name, inp)


# ── 被拒之后：降成纯文字重发 ─────────────────────────────────────────


def _run_card(process_md: str, body_md: str) -> dict:
    return card_ui.card(
        [card_ui.panel("🔍 过程", card_ui.md(process_md))] + card_ui.md(body_md), head=card_ui.header("running")
    )


async def test_patch_card_defuses_the_reported_id_and_resends(capsys):
    c = _client()
    calls, c.client.im.v1.message.apatch = _lark()
    card = _run_card(f'🔧 **执行命令：** `cat ` <at user_id="{BAD}">西门富贵</at> `x`', f"做完了 <at id={GOOD}></at>")
    await c.patch_card("om_1", card, "text")
    # 被拒那次不原样重试（以前是 4 次）；改完一次就过
    assert len(calls) == 2
    md = _md_of(calls[1])
    assert "@西门富贵" in md and BAD not in md
    assert f"<at id={GOOD}></at>" in md  # 结论里有效的 @ 不受牵连
    out = capsys.readouterr().out
    assert "原样重发没用" in out and "降成纯文字后重发" in out
    # 同一张卡之后的更新（心跳、收尾）直接发改过的，不再每次先撞一回
    await c.patch_card("om_1", card, "text")
    assert len(calls) == 3 and BAD not in _md_of(calls[2])
    # 别的卡不受影响
    await c.patch_card("om_2", card_ui.card(card_ui.md(f"<at id={GOOD}></at> 好")), "t")
    assert len(calls) == 4 and _md_of(calls[3]) == f"<at id={GOOD}></at> 好"


async def test_two_invalid_ids_are_fixed_one_by_one():
    c = _client()
    calls, c.client.im.v1.message.apatch = _lark()
    card = _run_card(f'<at user_id="{BAD}">甲</at>', f"<at id={BAD2}></at> 和 <at id={GOOD}></at>")
    await c.patch_card("om_1", card, "text")
    assert len(calls) == 3
    md = _md_of(calls[2])
    assert "@甲" in md and f"@{BAD2} 和" in md and f"<at id={GOOD}></at>" in md


async def test_gives_up_when_the_card_is_still_rejected():
    """报的不是 <at>（比如 person 组件）：降完全部 @ 还被拒就照旧抛出去，不能死循环。"""
    c = _client()
    calls = []

    async def apatch(req):
        calls.append(json.loads(req.request_body.content))
        return _reject("ou_person_component")

    c.client.im.v1.message.apatch = apatch
    with pytest.raises(FeishuApiError):
        await c.patch_card("om_1", _run_card("步骤", f"<at id={GOOD}></at>"), "text")
    assert len(calls) == 3  # 原样 → 降这个 id → 全降，然后放弃
    assert f"<at id={GOOD}></at>" not in _md_of(calls[2])


async def test_buttons_card_and_final_confirm_write_also_recover():
    c = _client()
    c._FINAL_CONFIRM_DELAY = 0.01
    calls, c.client.im.v1.message.apatch = _lark()
    card = _run_card(f'<at user_id="{BAD}">甲</at>', "结论")
    await c.update_card_final("om_1", "text", card=card)
    await asyncio.sleep(0.05)  # 确认写在后台
    assert len(calls) == 3 and all(BAD not in _md_of(x) for x in calls[1:])


async def test_table_limit_and_invalid_at_on_the_same_card():
    tbl = "| a | b |\n|---|---:|\n| 1 | 2 |"
    c = _client()
    calls = []

    async def apatch(req):
        card = json.loads(req.request_body.content)
        calls.append(card)
        md = _md_of(card)
        if _n_tables(card) > card_ui.TABLE_LIMIT:
            return mock.Mock(
                success=lambda: False,
                code=230099,
                msg="Failed to create card content, ext=ErrCode: 11310; "
                "ErrMsg: card table number over limit; ErrorValue: table; ",
            )
        if BAD in md:
            return _reject(BAD)
        return mock.Mock(success=lambda: True)

    c.client.im.v1.message.apatch = apatch
    card = _run_card("\n\n".join([tbl] * 4) + f'\n\n<at user_id="{BAD}">甲</at>', "\n\n".join([tbl] * 4))
    await c.patch_card("om_1", card, "text")
    assert len(calls) == 3
    assert BAD not in _md_of(calls[2]) and _n_tables(calls[2]) == card_ui.TABLE_LIMIT


async def test_plain_update_card_recovers_too(capsys):
    c = _client()
    calls, c.client.im.v1.message.apatch = _lark()
    await c.update_card("om_1", f'示例 <at user_id="{BAD}">甲</at> 完')
    assert len(calls) == 2
    assert "@甲" in _md_of(calls[1]) and BAD not in _md_of(calls[1])
    assert "降成纯文字后重发" in capsys.readouterr().out
