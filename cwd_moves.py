"""工作目录搬家：一个群的工作目录从 A 换到 B 时，让老话题带着会话一起过去。

背景：话题的工作目录是建话题那一刻落进 sessions.json 的，之后改 <PREFIX>_CHAT_CWD_<群>
只影响新话题；而 Claude Code 按 cwd 分目录存会话记录
（~/.claude/projects/<cwd 换成横线>/<sid>.jsonl），换了目录再 --resume 同一个 sid 会报
「No conversation found」，上下文就丢了。codex / agy 的会话不按目录存，换目录直接能续。

用法（.env，改完要 /restart）：

    CC_LARK_CWD_MOVES=/旧/目录=>/新/目录[;/旧2=>/新2]
    <PREFIX>_CHAT_CWD_<群>=/新/目录

只对「登记了 旧=>新、且群现在配的就是新目录」的话题生效，两处各管一件事：

1. session_store._migrate_moved_cwd：话题存的目录还是旧的 → 改成新的，会话 id 不动。
2. claude_runner.run_claude：在新目录下 --resume 之前调 sync_claude_session，把这条会话的
   记录从旧项目目录同步到新项目目录（旧的比新的新才覆盖）。

为什么不在改目录那一刻就搬记录：那一刻话题可能正有一轮在旧目录里跑，记录还在往旧文件
里追加。同一个话题的两轮不会同时跑，所以放到「下一轮开跑前」再同步，拿到的一定是写完的。
"""

from __future__ import annotations

import os
import re
import shutil
from typing import Optional

ENV_KEY = "CC_LARK_CWD_MOVES"
_SID_RE = re.compile(r"[A-Za-z0-9._-]+")


def _norm(path: str) -> str:
    return os.path.abspath(os.path.expanduser((path or "").strip()))


def moves(raw: Optional[str] = None) -> list[tuple[str, str]]:
    """登记的搬家记录 [(旧, 新), ...]。写法不对的项直接跳过。"""
    raw = os.getenv(ENV_KEY, "") if raw is None else raw
    out: list[tuple[str, str]] = []
    for item in raw.split(";"):
        old, sep, new = item.partition("=>")
        if not sep or not old.strip() or not new.strip():
            continue
        pair = (_norm(old), _norm(new))
        if pair[0] != pair[1] and pair not in out:
            out.append(pair)
    return out


def is_move(old_cwd: str, new_cwd: str) -> bool:
    """旧目录 → 新目录 这一对有没有登记过。"""
    if not old_cwd or not new_cwd:
        return False
    return (_norm(old_cwd), _norm(new_cwd)) in moves()


def old_cwds_for(new_cwd: str) -> list[str]:
    """搬到 new_cwd 之前可能待过的旧目录。"""
    if not new_cwd:
        return []
    target = _norm(new_cwd)
    return [old for old, new in moves() if new == target]


def claude_project_dir(cwd: str, claude_home: Optional[str] = None) -> str:
    """Claude Code 存这个 cwd 的会话记录的目录。"""
    from claude_context import claude_project_slug

    home = os.path.expanduser(claude_home) if claude_home else os.path.expanduser("~/.claude")
    return os.path.join(home, "projects", claude_project_slug(cwd))


def _copy_if_newer(src: str, dst: str) -> bool:
    """dst 不存在或比 src 旧就复制（先写临时文件再改名，不留半个文件）。返回有没有复制。"""
    try:
        src_stat = os.stat(src)
    except OSError:
        return False
    try:
        dst_stat = os.stat(dst)
        if dst_stat.st_mtime >= src_stat.st_mtime:
            return False
    except OSError:
        pass
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = f"{dst}.cwdmove.{os.getpid()}.tmp"
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return True


def sync_claude_session(session_id: str, cwd: str, claude_home: Optional[str] = None) -> str:
    """在 cwd 下 --resume 之前：会话记录还在旧项目目录里就同步过来。

    返回同步自哪个旧目录；没登记搬家 / 旧目录里没有这条会话 / 新的已经不比旧的旧，返回空串。
    连同 <sid>/ 子目录（子 agent 记录、落盘的工具输出）一起同步。
    """
    sid = (session_id or "").strip()
    if not sid or not cwd or not _SID_RE.fullmatch(sid):
        return ""
    olds = old_cwds_for(cwd)
    if not olds:
        return ""
    new_dir = claude_project_dir(cwd, claude_home)
    for old in olds:
        old_dir = claude_project_dir(old, claude_home)
        src = os.path.join(old_dir, f"{sid}.jsonl")
        if not os.path.isfile(src):
            continue
        copied = _copy_if_newer(src, os.path.join(new_dir, f"{sid}.jsonl"))
        sub = os.path.join(old_dir, sid)
        if os.path.isdir(sub):
            for root, _dirs, files in os.walk(sub):
                rel = os.path.relpath(root, old_dir)
                for name in files:
                    if _copy_if_newer(os.path.join(root, name), os.path.join(new_dir, rel, name)):
                        copied = True
        return old if copied else ""
    return ""
