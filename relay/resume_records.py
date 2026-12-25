"""在跑的任务对应的续跑记录（resume_store）：开跑时落、收尾时删、被重启打断时留下。"""

from __future__ import annotations

import resume_store
from bot_instance import BotInstance
from log_util import log
from run_control import ActiveRun


def record_resume(bot: BotInstance, active_run: ActiveRun, *, reason: str = "", interrupted: bool = False) -> str:
    """给一个 run 落 / 更新一条续跑记录（见 resume_store）。

    interrupted=True 时同时打断点标记 + 把中断前卡片上的进度存下来，并置
    keep_resume 让 run 的 finally 别把记录删掉（留给下一个进程续跑）。
    整个函数 best-effort：续跑是增强能力，绝不能反过来把正常 run 弄挂。
    """
    try:
        key = resume_store.record(
            profile=bot.profile.name,
            user_id=getattr(active_run, "user_id", ""),
            chat_id=getattr(active_run, "chat_id", ""),
            is_group=bool(getattr(active_run, "is_group", False)),
            thread_id=getattr(active_run, "thread_id", ""),
            anchor=getattr(active_run, "anchor_msg_id", ""),
            card_msg_id=getattr(active_run, "card_msg_id", ""),
            prompt=getattr(active_run, "prompt", ""),
            reason=reason,
        )
        active_run.resume_key = key
        if key and interrupted:
            active_run.keep_resume = True
            resume_store.mark_interrupted(key, reason=reason or "crash", progress=getattr(active_run, "last_body", ""))
        return key
    except Exception as e:
        log(bot.profile.name, "resume", "warn", f"落盘续跑记录失败: {type(e).__name__}: {e}")
        return ""


def drop_resume(bot: BotInstance, active_run: ActiveRun) -> None:
    """run 收尾（跑完 / 报错 / 被 /stop）→ 删掉续跑记录。

    keep_resume=True（重启中断）时保留：磁盘上残留的记录就是"上个进程没跑完"的
    唯一凭据，删了就等于放弃续跑。
    """
    if not getattr(active_run, "resume_key", "") or getattr(active_run, "keep_resume", False):
        return
    try:
        resume_store.drop(active_run.resume_key)
    except Exception as e:
        log(bot.profile.name, "resume", "warn", f"清理续跑记录失败: {type(e).__name__}: {e}")
