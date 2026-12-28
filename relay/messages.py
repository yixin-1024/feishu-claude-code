"""一条消息 → 交给 agent 的正文：下载附件、拼话题 / 群上下文、快捷切换，然后开跑。"""

from __future__ import annotations

import asyncio
import json
import sys
import traceback

import commands
import pending_start
import run_card
import thread_context
from bot_instance import BotInstance
from command_handlers.quick_switch import (
    EFFORT_SHORTCUTS,
    MODEL_SHORTCUTS,
    EffortShortcutUnavailable,
    ModelShortcutUnavailable,
    apply_effort_shortcut,
    apply_model_shortcut,
)
from commands import parse_command
from feishu_client import _err_desc
from feishu_post import extract_post_image_keys, parse_post_content, strip_lark_mentions
from log_util import log
from passthrough import is_builtin_passthrough
from relay import command_cards, restarting, run_entry, run_text, session_commands, shared

NOW_COMMAND = "now"
NOW_USAGE = (
    "ℹ️ 本话题没有在排队的任务。\n"
    "`/now <指令>` — 这条指令不排队、马上执行（机器并发满了也照跑）。\n"
    "已经在排队的那条：在它的话题里发 `/now`，它就不等了。"
)


async def process_message(bot: BotInstance, user_id: str, chat_id: str, is_group: bool, thread_id: str, msg):
    """实际处理消息的逻辑，在 per-chat lock 保护下执行"""
    tag = bot.profile.name
    log(
        tag,
        "process",
        "info",
        f"user={user_id[:8]}... chat={chat_id[:10]}... "
        f"thread={thread_id[:10] if thread_id else '-'} is_group={is_group}",
    )
    read = await _read_message(bot, user_id, is_group, thread_id, msg)
    if read is None:
        return
    text, preview_text, urgent = read

    # ── 斜杠命令 ──────────────────────────────────────────────
    parsed = parse_command(text)
    if (
        parsed
        and not is_builtin_passthrough(text)
        and not (
            (parsed[1] or "").strip()
            and (parsed[0] == "btw" or parsed[0] in MODEL_SHORTCUTS or parsed[0] in EFFORT_SHORTCUTS)
        )
    ):
        # 命令当场执行完，重启后不重放（/fork 会多建话题，/restart 会没完没了）
        pending_start.done()

    # /rewind /fork：在锁里做（这个话题没有任务在跑），改的是下一次 resume 的参数
    if parsed and parsed[0] in ("rewind", "fork"):
        cmd, args = parsed
        log(tag, "cmd", "info", f"执行 {cmd} args={args!r}")
        try:
            if cmd == "rewind":
                reply = await session_commands.handle_rewind(bot, user_id, chat_id, args)
            else:
                reply = await session_commands.handle_fork(bot, user_id, chat_id, is_group, thread_id, args)
        except Exception as e:
            log(tag, "cmd", "error", f"/{cmd} 失败: {_err_desc(e)}")
            reply = f"❌ /{cmd} 失败：{_err_desc(e)}"
        await command_cards.send_command_reply(bot, user_id, is_group, msg.message_id, reply)
        return

    # /btw 没赶上运行中的进程（任务已结束 / 后端不支持旁路提问）：当普通消息跑
    if parsed and parsed[0] == "btw" and parsed[1].strip():
        text = parsed[1].strip()
        _pp = parse_command(preview_text or "")
        preview_text = _pp[1] if _pp and _pp[0] == "btw" and _pp[1] else text
        parsed = None

    # `/fable xxx` `/opus xxx` `/sonnet xxx` `/haiku xxx`（agy 上是 `/flash xxx`）：一条
    # 消息完成「切模型 + 执行」；`/low` … `/max xxx` 同理，换的是推理强度。切完不回"已切换"卡片，把
    # 后面的指令当普通消息落到下面的 agent 分支去跑（沿用当前 session，上下文不丢）。
    # 裸 `/opus` `/max` 不在这里处理，仍走 handle_command 只切换。当前 runner/模型
    # 用不了（Claude 四个只给 claude、`/flash` 只给 agy；档位要当前 runner 有这一档），明确告知且不执行，
    # 绝不静默按错的模型 / 档位跑。
    if parsed and parsed[1] and (parsed[0] in MODEL_SHORTCUTS or parsed[0] in EFFORT_SHORTCUTS):
        cmd, args = parsed
        is_effort = cmd in EFFORT_SHORTCUTS
        what = "推理强度" if is_effort else "模型"
        try:
            if is_effort:
                applied = await apply_effort_shortcut(cmd, user_id, chat_id, bot.store)
            else:
                applied = await apply_model_shortcut(cmd, user_id, chat_id, bot.store)
        except (ModelShortcutUnavailable, EffortShortcutUnavailable) as e:
            log(tag, "cmd", "warn", f"/{cmd} 快捷切{what}不可用: {e}")
            err = f"❌ {e}"
            if is_group:
                try:
                    await bot.feishu.reply_card(msg.message_id, content=err, loading=False)
                except Exception:
                    pass
            else:
                await bot.feishu.send_card_to_user(user_id, content=err, loading=False)
            return
        except Exception as e:
            log(tag, "cmd", "error", f"/{cmd} 快捷切{what}失败: {e}")
            err = f"❌ 切换{what}失败：{e}（这条指令没有执行）"
            if is_group:
                try:
                    await bot.feishu.reply_card(msg.message_id, content=err, loading=False)
                except Exception:
                    pass
            else:
                await bot.feishu.send_card_to_user(user_id, content=err, loading=False)
            return
        log(tag, "cmd", "info", f"/{cmd} 快捷切{what} → {applied}（沿用当前 session），直接执行后续指令")
        text = args
        # 带图富文本时 args 是整段「[用户发送了富文本消息…]」包装，预览只要用户那句话
        _pp = parse_command(preview_text or "")
        preview_text = _pp[1] if _pp and _pp[0] == cmd and _pp[1] else args
        parsed = None  # 命令部分已消费，剩下的按普通消息处理

    if parsed:
        cmd, args = parsed
        # 富文本或带参数的 /restart 不会命中 handle_message_async 的精确文本快路径，
        # 仍必须走同一套“先提醒、再中断、后重拉”编排，不能落到 commands 旧路径。
        if cmd == "restart":
            _rmode = restarting.restart_mode_arg(args)
            await restarting.handle_restart_request(
                bot, user_id, is_group, msg.message_id, **({"mode": _rmode} if _rmode else {})
            )
            return
        if cmd == "verify":
            log(tag, "cmd", "info", f"执行 /verify args={args!r}")
            await session_commands.handle_verify_command(bot, user_id, chat_id, is_group, thread_id, msg, args)
            return
        log(tag, "cmd", "info", f"执行 {cmd}")
        reply = await commands.handle_command(cmd, args, user_id, chat_id, bot.store, bot=bot)
        if reply is not None:
            card_id = await command_cards.send_command_reply(bot, user_id, is_group, msg.message_id, reply)
            command_cards.track_all_card(bot, user_id, is_group, cmd, card_id)
            return

    # ── 普通消息 → 调用当前 profile 的 agent ─────────────────
    session = await bot.store.get_current(user_id, chat_id)
    log(tag, "agent", "info", f"runner={session.runner} session={session.session_id} model={session.model}")

    # 透传给 claude 内置的控制命令（如 /compact）：绝不能在前面拼话题上下文，否则
    # 消息不再以 /compact 开头，_escape_for_pty 不透传、claude 当普通文本，内置命令
    # 不触发 = 没效果。同时跳过 set_last_seen——这条命令并没有真正"读"话题内容，
    # 把未读上下文留给下一条真实消息。
    card = None
    try:
        if is_builtin_passthrough(text):
            log(tag, "thread", "info", "透传内置命令，跳过话题/群聊上下文注入")
        elif thread_id:
            card = run_card.open_early(bot, user_id, is_group, msg.message_id)
            text = await pending_start.stoppable(
                attach_thread_context(bot, user_id, chat_id, thread_id, msg, text, card=card)
            )
            if text is None:
                return
        elif is_group:
            card = run_card.open_early(bot, user_id, is_group, msg.message_id)
            text = await pending_start.stoppable(attach_chat_context(bot, chat_id, msg, text))
    except pending_start.Stopped:
        await run_card.show_stopped(bot, card)
        return

    await start_agent_run(
        bot, user_id, chat_id, is_group, thread_id, msg, text, preview_text, session=session, card=card, urgent=urgent
    )


async def _read_message(
    bot: BotInstance, user_id: str, is_group: bool, thread_id: str, msg
) -> tuple[str, str, bool] | None:
    """消息 → (正文, 预览, 是否不排队)。None = 不用再处理（空消息、已报过错、或裸 `/now`）。

    `/now xxx`：后面这条不排全局并发的队、马上执行。它只是个前缀，剩下的照常解析
    （`/now /opus xxx` 也行）。裸 `/now` 是让排队中的那条别等了，dispatcher 在锁外就处理掉了；
    走到这里说明本话题没有在排队的，回一句用法。
    """
    extracted = await extract_message_text(bot, user_id, is_group, thread_id, msg)
    if extracted is None:
        return None
    text, preview_text = extracted
    parsed = parse_command(text)
    if not parsed or parsed[0] != NOW_COMMAND:
        return text, preview_text, False
    if not parsed[1].strip():
        pending_start.done()
        await command_cards.send_command_reply(bot, user_id, is_group, msg.message_id, NOW_USAGE)
        return None
    shown = parse_command(preview_text or "")
    preview_text = shown[1] if shown and shown[0] == NOW_COMMAND and shown[1] else parsed[1].strip()
    log(bot.profile.name, "cmd", "info", "/now：这条不排并发的队")
    return parsed[1].strip(), preview_text, True


def _split_run_shortcut(user_text: str) -> tuple[str, str]:
    """用户文字以 `/low` `/opus` 这类「切换 + 执行」快捷命令开头时，拆成 ("/low ", 剩下的话)。

    带图富文本、带说明的文件会被包成「[用户发送了…] 文字内容：…」再交给 parse_command，
    命令就不在开头了、认不出来，结果按默认档位/模型跑（11-05 `/low` + 截图实测踩到）。
    把命令前缀留在包装外面，后面照常走快捷命令分支。不是快捷命令就返回 ("", 原文)。
    """
    parsed = parse_command(user_text or "")
    if parsed and parsed[0] == NOW_COMMAND and parsed[1]:  # `/now` 可以叠在别的快捷命令前面
        prefix, rest = _split_run_shortcut(parsed[1])
        return f"/{NOW_COMMAND} {prefix}", rest
    if parsed and (parsed[0] in MODEL_SHORTCUTS or parsed[0] in EFFORT_SHORTCUTS):
        return f"/{parsed[0]} ", parsed[1]
    return "", user_text


async def extract_message_text(
    bot: BotInstance, user_id: str, is_group: bool, thread_id: str, msg
) -> tuple[str, str] | None:
    """把一条飞书消息转成给 agent 的正文：下载图片 / 文件、语音转写、富文本拆图。

    返回 (text, preview_text)；None = 不用处理（空消息，或已经向用户报过错）。
    群聊里只 @ 没正文时返回空 text：话题里由话题上下文补齐，普通群由群里最近的
    消息补齐（attach_chat_context）。
    """
    if msg.message_type == "text":
        return _read_text(bot, is_group, msg)
    if msg.message_type == "post":
        return await _read_post(bot, is_group, msg)
    if msg.message_type not in _ATTACHMENTS:
        return None
    read, doing = _ATTACHMENTS[msg.message_type]
    try:
        return await read(bot, msg)
    except Exception as e:
        log(bot.profile.name, msg.message_type, "error", f"{doing}失败: {e}")
        if is_group:
            try:
                await bot.feishu.reply_card(msg.message_id, content=f"❌ {doing}失败：{e}", loading=False)
            except Exception:
                pass
        else:
            await bot.feishu.send_text_to_user(user_id, f"❌ {doing}失败：{e}")
        return None


def _read_text(bot: BotInstance, is_group: bool, msg) -> tuple[str, str] | None:
    try:
        text = json.loads(msg.content).get("text", "").strip()
    except Exception:
        return None
    if not text:
        return None
    if is_group:
        text = strip_lark_mentions(text, getattr(msg, "mentions", None))
    log(bot.profile.name, "text", "info", f"{text[:50] if text else '(空)'}")
    return text, text


async def _read_image(bot: BotInstance, msg) -> tuple[str, str] | None:
    image_key = json.loads(msg.content).get("image_key", "")
    if not image_key:
        return None
    img_path = await bot.feishu.download_image(msg.message_id, image_key)
    return f"[用户发送了一张图片，路径：{img_path}，请读取并分析这张图片，直接回复用中文]", "[图片]"


async def _read_audio(bot: BotInstance, msg) -> tuple[str, str] | None:
    content_obj = json.loads(msg.content)
    file_key = content_obj.get("file_key", "")
    if not file_key:
        return None
    duration_ms = int(content_obj.get("duration") or 0)
    audio_path = await bot.feishu.download_file(msg.message_id, file_key, msg_type="audio", file_name="voice.opus")
    transcript = await bot.feishu.speech_to_text(audio_path, file_id=msg.message_id)
    if not transcript:
        raise RuntimeError("识别结果为空（可能没说话或环境噪音过大）")
    text = (
        f"[用户发送了一条语音消息（{duration_ms // 1000}s），以下为自动转写，"
        f"可能存在同音字/分词误差，请按口语理解]\n{transcript}"
    )
    log(bot.profile.name, "audio", "info", f"转写 {duration_ms}ms → {transcript[:50]}")
    return text, f"🎤 {transcript[:40]}"


async def _read_file(bot: BotInstance, msg) -> tuple[str, str] | None:
    content_obj = json.loads(msg.content)
    file_key = content_obj.get("file_key", "")
    file_name = content_obj.get("file_name", "") or "file"
    if not file_key:
        return None
    fpath = await bot.feishu.download_file(msg.message_id, file_key, msg_type="file", file_name=file_name)
    text = f"[用户发送了文件：{file_name}，本地路径：{fpath}。请根据需要读取该文件并分析，用中文回复。]"
    # Telegram 的文件/视频可以带一句说明（caption），Lark 的 file 消息没有
    # 这个字段，所以这里读到就带上、读不到就照旧。
    prefix, caption = _split_run_shortcut((content_obj.get("caption") or "").strip())
    if caption:
        text += f"\n用户对这个文件的说明：{caption}"
    return prefix + text, f"{prefix}[文件 {file_name}]"


# 消息类型 → (怎么读, 读不出来时说「…失败」)
_ATTACHMENTS = {
    "image": (_read_image, "下载图片"),
    "audio": (_read_audio, "语音转写"),
    "file": (_read_file, "下载文件"),
}


async def _read_post(bot: BotInstance, is_group: bool, msg) -> tuple[str, str] | None:
    """富文本。图片下载失败的那几张跳过，文字照常处理。"""
    tag = bot.profile.name
    post_text = parse_post_content(msg.content).strip()
    image_keys = extract_post_image_keys(msg.content)
    if is_group:
        post_text = strip_lark_mentions(post_text, getattr(msg, "mentions", None))
    img_paths: list[str] = []
    for ik in image_keys:
        try:
            img_paths.append(await bot.feishu.download_image(msg.message_id, ik))
        except Exception as e:
            log(tag, "post", "warn", f"下载 post 图片失败 key={ik[:8]}...: {e}")
    if not post_text and not img_paths and not is_group:
        log(tag, "post", "info", "空内容，忽略")
        return None
    log(tag, "post", "info", f"text_len={len(post_text)} imgs={len(img_paths)}")
    if not img_paths:
        return post_text, post_text
    paths_list = "\n".join(f"  - {p}" for p in img_paths)
    prefix, user_words = _split_run_shortcut(post_text)
    text = prefix + (
        f"[用户发送了富文本消息，含 {len(img_paths)} 张图片]\n"
        f"文字内容：{user_words or '（无文字说明）'}\n"
        f"图片路径：\n{paths_list}\n"
        f"请读取并分析这些图片，结合文字回复（中文）。"
    )
    return text, prefix + (user_words[:40] if user_words else f"[富文本 + {len(img_paths)} 图]")


async def report_crash(bot: BotInstance, user_id: str, is_group: bool, msg, err: Exception) -> None:
    """处理这条消息时炸了。可能在建卡片之前就抛了（路由层 / store / 权限检查等），
    此时没有卡片可改，直接回复用户的原消息，让出错可见。"""
    log(bot.profile.name, "msg", "error", f"消息处理异常: {type(err).__name__}: {err}")
    traceback.print_exception(err, file=sys.stdout)
    sys.stdout.flush()
    try:
        err_text = f"❌ 异常退出：{type(err).__name__}: {err}"
        if is_group:
            await bot.feishu.reply_text(msg.message_id, err_text)
        else:
            await bot.feishu.send_text_to_user(user_id, err_text)
    except Exception:
        pass


async def _peer_work_block(bot: BotInstance, user_id: str, chat_id: str) -> str:
    """同一话题里本机别的 bot 干过的活 → 给本 bot 的提示词块（见 peer_transcripts）。

    本会话第一次开工给全部，之后只给对方有新进展的；出任何错都只记日志、返回空串。
    """
    tag = bot.profile.name
    try:
        import peer_transcripts

        cur = await bot.store.get_current_raw(user_id, chat_id)
        fresh = not cur.get("session_id")
        seen = await bot.store.get_peer_seen(user_id, chat_id)
        snaps = peer_transcripts.snapshot(chat_id, tag, list(shared.bots.values()))
        if not snaps:
            return ""
        block, new_seen = await asyncio.to_thread(
            peer_transcripts.collect, chat_id, snaps, self_cwd=cur.get("cwd") or "", seen=seen, fresh=fresh
        )
        if new_seen != seen:
            await bot.store.set_peer_seen(user_id, chat_id, new_seen)
        if block:
            log(tag, "thread", "info", f"转交其他 bot 的工作过程（{'新会话' if fresh else '有更新'}）")
        return block
    except Exception as e:
        log(tag, "thread", "warn", f"整理其他 bot 的工作过程失败（不影响本轮）: {e}")
        return ""


async def attach_thread_context(
    bot: BotInstance,
    user_id: str,
    chat_id: str,
    thread_id: str,
    msg,
    text: str,
    *,
    card: asyncio.Task[str] | None = None,
    said: list[str] | None = None,
) -> str | None:
    """把上次读到之后的话题消息（含先发的图片 / 文件）拼到 text 前面，并推进 last_seen。
    card = 已经在发的占位卡（run_card.open_early），不跑时提示写在它上面。
    said = 空列表，会装上这些消息里人说的话（见 thread_context.build_thread_context）。

    返回拼好的正文；None = 已经回了用户提示（拉历史失败又没有正文），不用再跑。
    """
    tag = bot.profile.name
    try:
        last_seen = await bot.store.get_last_seen(user_id, chat_id)
        context_block, ctx_paths, ctx_err = await thread_context.build_thread_context(
            bot.feishu,
            thread_id,
            last_seen,
            msg.message_id,
            cli_profile=bot.profile.lark_cli_profile or bot.profile.name,
            said=said,
        )
        if ctx_err:
            # 拉历史失败（多半缺 im:message.group_msg 权限）。不再静默吞掉：
            # 结构化告警 + 告诉用户读不到历史。失败时【不推进 last_seen】，
            # 权限修好后下次仍能补全这段 backlog。
            log(tag, "thread", "warn", f"拉取话题历史失败: {ctx_err}")
            hint = run_text.thread_ctx_error_hint(ctx_err)
            if text.strip():
                text = f"{hint}\n\n【用户说】\n{text}"
            else:
                # 只 @ 没正文，本来就指望历史 → 直接回提示，不浪费一次 runner 调用
                await run_card.tell_instead(bot, msg.message_id, card, hint)
                return None
        else:
            peer_block = await _peer_work_block(bot, user_id, chat_id)
            if peer_block:
                context_block = f"{context_block}\n\n{peer_block}" if context_block else peer_block
            if context_block:
                log(
                    tag,
                    "thread",
                    "info",
                    f"注入上下文 last_seen={last_seen[:12] if last_seen else '-'}, 附件={len(ctx_paths)}",
                )
                if text.strip():
                    text = f"{context_block}\n\n【用户刚刚 @ 你并说】\n{text}"
                else:
                    text = f"{context_block}\n\n【用户刚刚 @ 你，没有新正文，请基于上方内容回复】"
            pending_start.set_prompt(text)  # 游标一推进，这段历史重启后就拼不回来了
            await bot.store.set_last_seen(user_id, chat_id, msg.message_id)
    except Exception as e:
        log(tag, "thread", "warn", f"构建上下文失败（继续处理当前消息）: {e}")
    return text


async def attach_chat_context(bot: BotInstance, chat_id: str, msg, text: str, *, said: list[str] | None = None) -> str:
    """普通群（非话题）里的 @：只 @ 没正文 → 拼上群里最近的消息；引用回复某条 → 拼上被引用的那条。

    以前普通群里单独补的一条 @、或引用回复只写 @，都被当空消息直接丢掉，发的人等不到任何回应。
    拉不到上下文时原样返回，空正文由 start_agent_run 回一句提示，不再静默。
    """
    tag = bot.profile.name
    parent_id = getattr(msg, "parent_id", None)
    parent_id = parent_id if isinstance(parent_id, str) else ""
    if text.strip() and not parent_id:
        return text
    cli_profile = bot.profile.lark_cli_profile or bot.profile.name
    msg_chat_id = getattr(msg, "chat_id", None)
    try:
        if text.strip():
            block, paths, err = await thread_context.build_quoted_context(
                bot.feishu, parent_id, cli_profile=cli_profile
            )
        else:
            block, paths, err = await thread_context.build_chat_context(
                bot.feishu,
                msg_chat_id if isinstance(msg_chat_id, str) and msg_chat_id else chat_id,
                msg.message_id,
                parent_id=parent_id,
                cli_profile=cli_profile,
                said=said,
            )
    except Exception as e:
        log(tag, "chat", "warn", f"构建群上下文失败（继续处理当前消息）: {e}")
        return text
    if err:
        log(tag, "chat", "warn", f"拉取群消息失败: {err}")
        return text
    if not block:
        return text
    log(tag, "chat", "info", f"注入群上下文 {'引用' if text.strip() else '最近消息'} 附件={len(paths)}")
    if text.strip():
        return f"{block}\n\n【用户引用回复上面这条消息，@ 你并说】\n{text}"
    return (
        f"{block}\n\n【用户刚刚 @ 你，没有写正文。请结合上方的消息判断要你做什么"
        f"（通常是最近一条还没人回答的问题，或被引用的那条），直接回复】"
    )


async def start_agent_run(
    bot: BotInstance,
    user_id: str,
    chat_id: str,
    is_group: bool,
    thread_id: str,
    msg,
    text: str,
    preview_text: str,
    *,
    session=None,
    card: asyncio.Task[str] | None = None,
    urgent: bool = False,
):
    """开占位卡片（card = 已经在发的那张）、拼系统提示，交给 run_entry.run_and_display 跑。
    调用方须已持有 per-chat lock。urgent = `/now`：不排全局并发的队。"""
    tag = bot.profile.name
    if session is None:
        session = await bot.store.get_current(user_id, chat_id)
    if not text.strip():
        await run_card.tell_instead(
            bot, msg.message_id, card, "ℹ️ 只 @ 了我但没有正文，也读不到前面的消息。请补一句说明你想做什么。"
        )
        return

    pending_start.set_prompt(text)
    try:
        card_msg_id = await (card or run_card.open_for(bot, user_id, is_group, msg.message_id))
    except Exception as e:
        log(tag, "card", "error", f"发送占位卡片失败: {e}")
        if is_group:
            try:
                await bot.feishu.reply_card(msg.message_id, content=f"❌ 发送消息失败：{e}", loading=False)
            except Exception:
                pass
        else:
            await bot.feishu.send_text_to_user(user_id, f"❌ 发送消息失败：{e}")
        return

    raw_chat_id = chat_id.split(":", 1)[0] if ":" in chat_id else chat_id
    lark_sys = run_entry.build_lark_system_prompt(
        bot.profile,
        raw_chat_id,
        thread_id,
        msg.message_id,
        is_group,
        asker_open_id=user_id,
        runner=session.runner,
        bot_username=getattr(bot.feishu, "bot_username", ""),
    )

    await run_entry.run_and_display(
        bot,
        user_id,
        chat_id,
        is_group,
        text,
        card_msg_id,
        session,
        msg.message_id,
        preview_text=preview_text,
        append_system_prompt=lark_sys,
        lane=run_entry.gate_lane_of(msg, preview_text),
        urgent=urgent,
    )
