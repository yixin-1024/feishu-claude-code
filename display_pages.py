"""Lossless terminal-card pagination for long agent transcripts."""

import json


def split_display_pages(text: str, budget: int = 12000) -> list[str]:
    """Bound escaped UTF-8 size, leaving room for card JSON and buttons.

    Prefer line boundaries; never strip whitespace or discard a prefix. The
    escaped budget also covers quotes/backslashes when card JSON is nested in
    the message request's content string.
    """
    pages = []
    while text:
        lo, hi = 1, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            size = len(json.dumps(text[:mid], ensure_ascii=False).encode("utf-8"))
            if size <= budget:
                lo = mid
            else:
                hi = mid - 1
        end = lo
        if end < len(text):
            newline = text.rfind("\n", end // 2, end)
            if newline >= 0:
                end = newline + 1
        pages.append(text[:end])
        text = text[end:]
    return pages or [""]


async def _into_original(client, card_id, body, stopped, gone) -> bool:
    """第一页写进原卡。False = 没写上，该另发一张；卡没了 / 这期间被停了，照旧抛给外层。"""
    try:
        await client.update_card_final(card_id, body)
        return True
    except Exception as exc:
        if stopped() or gone(exc):
            raise
        print(f"[card] 完整记录写不进原卡，另发一张 msg={str(card_id)[:16]}: {exc}", flush=True)
        return False


async def publish_full_display(
    client, content, *, card_id, reply_to, user_id, stopped, buttons=None, gone=lambda err: False
):
    """Update the original card then append numbered cards in the same thread.

    Caller holds the run's card lock and has stopped its heartbeat. A failed
    continuation is preserved in outbox; no completion acknowledgement follows.

    原卡写不上（Lark 一时不放行）时第一页也另发一张卡：以前直接落 outbox，而 outbox 没人补发，
    用户只看到一张停在「运行中」的卡和一句「发送未完成」（12-31 飞书 Gemini 的一轮核对就这样没了）。
    卡片 / 话题已经没了的（gone(err) 为真，由调用方给判定）不换地方发，照旧只落 outbox。
    """
    pages = split_display_pages(content)
    for index, page in enumerate(pages):
        if stopped():
            return False
        label = f"**（完整记录 {index + 1}/{len(pages)}）**\n\n" if len(pages) > 1 else ""
        body = label + page
        try:
            if index == 0 and await _into_original(client, card_id, body, stopped, gone):
                target = card_id
            elif reply_to:
                target = await client.reply_card(reply_to, content=body, loading=False)
            else:
                target = await client.send_card_to_user(user_id, content=body, loading=False)
            if stopped():
                return False
            if index == len(pages) - 1 and buttons:
                await client.update_card_with_buttons(
                    target, body, buttons, flow=all(len(b["text"]) <= 10 for b in buttons)
                )
        except Exception as exc:
            if stopped():
                return False
            saved = client.save_outbox(
                "".join(pages[index:]),
                kind="result",
                error=str(exc),
                meta={"card_msg_id": card_id, "reply_to": reply_to, "user": user_id},
            )
            # outbox 只是本机留底，没有谁会自动补发，别说「待补发」
            notice = "⚠️ 完整记录发送未完成。" + (
                "没发出去的部分已存在本机，不会自动补发；回一句「把刚才的结果再发一遍」就能拿到。"
                if saved
                else "记录保存也失败，请重试。"
            )
            try:
                if reply_to:
                    await client.reply_text(reply_to, notice)
                else:
                    await client.send_text_to_user(user_id, notice)
            except Exception:
                pass
            return False
    return True
