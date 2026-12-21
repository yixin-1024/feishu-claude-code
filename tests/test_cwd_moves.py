"""群的工作目录搬家（CC_LARK_CWD_MOVES）：老话题换目录不换会话，Claude 记录跟着过去。"""

import os
import tempfile

import pytest

import cwd_moves
from session_store import SessionStore

OLD = "/work/onboarding"
NEW = "/work/arb"
GROUP = "oc_sigma"


def _store(path, **kw):
    store = SessionStore(profile="t-cwdmove", default_cwd=OLD, **kw)
    store._sessions_file = path
    store._data = {}
    store._save()
    return store


@pytest.fixture
def sessions_path():
    fd, path = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    yield path
    if os.path.exists(path):
        os.unlink(path)


def test_moves_parses_pairs_and_skips_garbage(monkeypatch):
    monkeypatch.setenv(cwd_moves.ENV_KEY, f"{OLD}=>{NEW}; /a/ => /b ;broken;=>/x;/same=>/same")
    assert cwd_moves.moves() == [(OLD, NEW), ("/a", "/b")]
    assert cwd_moves.is_move(OLD, NEW)
    assert cwd_moves.is_move(OLD + "/", NEW)
    assert not cwd_moves.is_move(NEW, OLD)
    assert cwd_moves.old_cwds_for(NEW) == [OLD]
    assert cwd_moves.old_cwds_for("/elsewhere") == []


def test_moves_empty_when_unset(monkeypatch):
    monkeypatch.delenv(cwd_moves.ENV_KEY, raising=False)
    assert cwd_moves.moves() == []
    assert not cwd_moves.is_move(OLD, NEW)


@pytest.mark.asyncio
async def test_old_thread_follows_the_group_to_its_new_cwd(monkeypatch, sessions_path):
    """话题建在旧目录；群后来配了新目录并登记了搬家 → 目录换掉，会话 id 还在。"""
    monkeypatch.setenv(cwd_moves.ENV_KEY, f"{OLD}=>{NEW}")
    chat_cwd: dict[str, str] = {}
    store = _store(sessions_path, chat_default_cwd=chat_cwd)
    chat = f"{GROUP}:omt_1"
    before = await store.get_current("u1", chat)
    assert before.cwd == OLD
    await store.on_claude_response("u1", chat, "sid-1", "hello")

    chat_cwd[GROUP] = NEW
    after = await store.get_current("u1", chat)
    assert after.cwd == NEW
    assert after.session_id == "sid-1"

    # 落盘了：换一个 store 读同一份文件也是新目录
    again = SessionStore(profile="t-cwdmove", default_cwd=OLD, chat_default_cwd=chat_cwd)
    again._sessions_file = sessions_path
    again._data = again._load()
    assert (await again.get_current("u1", chat)).cwd == NEW


@pytest.mark.asyncio
async def test_no_move_without_registration(monkeypatch, sessions_path):
    """群配了新目录但没登记搬家：老话题留在原目录（原来的行为）。"""
    monkeypatch.delenv(cwd_moves.ENV_KEY, raising=False)
    chat_cwd: dict[str, str] = {}
    store = _store(sessions_path, chat_default_cwd=chat_cwd)
    chat = f"{GROUP}:omt_1"
    await store.get_current("u1", chat)
    chat_cwd[GROUP] = NEW
    assert (await store.get_current("u1", chat)).cwd == OLD


@pytest.mark.asyncio
async def test_other_groups_and_manual_cwd_untouched(monkeypatch, sessions_path):
    monkeypatch.setenv(cwd_moves.ENV_KEY, f"{OLD}=>{NEW}")
    chat_cwd = {GROUP: NEW}
    store = _store(sessions_path, chat_default_cwd=chat_cwd)

    # 别的群没配新目录：还在旧目录
    other = "oc_onboarding:omt_9"
    assert (await store.get_current("u1", other)).cwd == OLD

    # 搬家的群里，手动 /ws 换到别处的话题不动
    manual = f"{GROUP}:omt_2"
    await store.get_current("u1", manual)
    await store.set_cwd("u1", manual, "/somewhere/else")
    assert (await store.get_current("u1", manual)).cwd == "/somewhere/else"


def _project(home, cwd):
    return cwd_moves.claude_project_dir(cwd, str(home))


def _write(path, text, mtime=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(text)
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def test_sync_copies_transcript_and_subdir(monkeypatch, tmp_path):
    monkeypatch.setenv(cwd_moves.ENV_KEY, f"{OLD}=>{NEW}")
    old_dir, new_dir = _project(tmp_path, OLD), _project(tmp_path, NEW)
    _write(os.path.join(old_dir, "sid-1.jsonl"), "old transcript\n", mtime=1_000)
    _write(os.path.join(old_dir, "sid-1", "subagents", "a.jsonl"), "sub\n", mtime=1_000)
    _write(os.path.join(old_dir, "other.jsonl"), "someone else\n", mtime=1_000)

    assert cwd_moves.sync_claude_session("sid-1", NEW, str(tmp_path)) == OLD
    assert open(os.path.join(new_dir, "sid-1.jsonl")).read() == "old transcript\n"
    assert open(os.path.join(new_dir, "sid-1", "subagents", "a.jsonl")).read() == "sub\n"
    # 时间戳保留（Claude 的过期清理按 mtime 算），别人的会话不碰，原件还在
    assert os.path.getmtime(os.path.join(new_dir, "sid-1.jsonl")) == 1_000
    assert not os.path.exists(os.path.join(new_dir, "other.jsonl"))
    assert os.path.exists(os.path.join(old_dir, "sid-1.jsonl"))
    # 第二次调用：已经一样新，不再复制
    assert cwd_moves.sync_claude_session("sid-1", NEW, str(tmp_path)) == ""


def test_sync_refreshes_stale_copy_but_never_clobbers_newer(monkeypatch, tmp_path):
    monkeypatch.setenv(cwd_moves.ENV_KEY, f"{OLD}=>{NEW}")
    old_dir, new_dir = _project(tmp_path, OLD), _project(tmp_path, NEW)
    src, dst = os.path.join(old_dir, "sid-1.jsonl"), os.path.join(new_dir, "sid-1.jsonl")

    # 提前批量复制过一份，之后旧目录里那一轮又写了几行 → 用旧目录的覆盖
    _write(dst, "stale\n", mtime=1_000)
    _write(src, "stale\nfinal lines\n", mtime=2_000)
    assert cwd_moves.sync_claude_session("sid-1", NEW, str(tmp_path)) == OLD
    assert open(dst).read() == "stale\nfinal lines\n"

    # 之后在新目录跑过了（新的更新）→ 绝不拿旧的盖回去
    _write(dst, "stale\nfinal lines\nnew turn\n", mtime=3_000)
    assert cwd_moves.sync_claude_session("sid-1", NEW, str(tmp_path)) == ""
    assert open(dst).read() == "stale\nfinal lines\nnew turn\n"


def test_sync_is_a_noop_when_not_applicable(monkeypatch, tmp_path):
    monkeypatch.setenv(cwd_moves.ENV_KEY, f"{OLD}=>{NEW}")
    old_dir = _project(tmp_path, OLD)
    _write(os.path.join(old_dir, "sid-1.jsonl"), "x\n")
    # 目录没登记搬家 / 旧目录里没有这条会话 / 会话 id 不像话
    assert cwd_moves.sync_claude_session("sid-1", "/elsewhere", str(tmp_path)) == ""
    assert cwd_moves.sync_claude_session("sid-404", NEW, str(tmp_path)) == ""
    assert cwd_moves.sync_claude_session("../sid-1", NEW, str(tmp_path)) == ""
    assert cwd_moves.sync_claude_session("", NEW, str(tmp_path)) == ""
    monkeypatch.delenv(cwd_moves.ENV_KEY)
    assert cwd_moves.sync_claude_session("sid-1", NEW, str(tmp_path)) == ""
