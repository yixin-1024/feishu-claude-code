import asyncio
import copy
import glob
import json
import os
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
import weakref
from collections.abc import Callable
from datetime import datetime, timedelta

from bg_tasks import spawn
from bot_config import (
    DEFAULT_CWD,
    DEFAULT_MODEL,
    DEFAULT_RUNNER,
    PERMISSION_MODE,
    RUNNERS,
    SESSIONS_DIR,
    SWITCHABLE_RUNNERS,
    THREAD_SHARED_SESSION,
)
from log_util import log
from session_journal import SNAPSHOT_KEY, SessionJournal

# 话题群共享 session 的哨兵用户桶：thread 复合 chat_id（"oc_xxx:omt_yyy"）
# 在共享模式下统一记到这个桶下，让同一话题里所有人共享同一个 session。
SHARED_THREAD_UID = "__thread__"

CLAUDE_PROJECTS_DIR = os.path.expanduser("~/.claude/projects")

# 无缝衔接：claude_session_mirror 的守护进程把"被镜像的本机终端 session"对应的
# Lark thread 落成 ~/.claude/session_mirror/threads/<thread_id>.json。get_current
# 读它，把"在 Lark 这个 thread 里回复"绑到终端 session_id + cwd（--resume）。
_MIRROR_THREADS_DIR = os.path.expanduser("~/.claude/session_mirror/threads")


_MIRROR_ACTIVE_DIR = os.path.expanduser("~/.claude/session_mirror/active")


def _lookup_mirror_thread(thread_id: str) -> dict | None:
    """查 thread_id 是否对应一个被镜像的本机终端 session。返回 {session_id,cwd,...}
    或 None。任何异常都吞掉，回落到原有行为。"""
    if not thread_id:
        return None
    try:
        with open(os.path.join(_MIRROR_THREADS_DIR, f"{thread_id}.json"), encoding="utf-8") as f:
            d = json.load(f)
        return d if d.get("session_id") else None
    except (OSError, json.JSONDecodeError):
        return None


def _release_mirror_session(session_id: str, thread_id: str) -> None:
    """交接完成：让镜像守护进程停止跟踪这个 session（删 active marker），并清掉
    一次性的 thread link。否则 bot resume 后自己回复，镜像会把同一 session 的新
    事件又推一遍，thread 里出现重复卡片。全 best-effort。"""
    for path in (
        os.path.join(_MIRROR_ACTIVE_DIR, f"{session_id}.json"),
        os.path.join(_MIRROR_THREADS_DIR, f"{thread_id}.json"),
    ):
        try:
            os.remove(path)
        except OSError:
            pass


def scan_cli_sessions(limit: int = 30) -> list[dict]:
    """
    扫描 ~/.claude/projects/ 下所有 session .jsonl 文件。
    返回列表，每项：{session_id, started_at, cwd, preview, source="terminal"}
    按最近修改时间倒序，最多返回 limit 条。
    """
    results = []
    if not os.path.isdir(CLAUDE_PROJECTS_DIR):
        return results

    for project_dir in os.listdir(CLAUDE_PROJECTS_DIR):
        project_path = os.path.join(CLAUDE_PROJECTS_DIR, project_dir)
        if not os.path.isdir(project_path):
            continue
        for fname in os.listdir(project_path):
            if not fname.endswith(".jsonl"):
                continue
            session_id = fname[:-6]  # 去掉 .jsonl
            fpath = os.path.join(project_path, fname)
            mtime = os.path.getmtime(fpath)
            results.append((mtime, session_id, fpath))

    # 按最近修改时间倒序
    results.sort(key=lambda x: x[0], reverse=True)
    results = results[:limit]

    sessions = []
    for mtime, session_id, fpath in results:
        info = _parse_session_file(fpath, session_id, mtime)
        sessions.append(info)
    return sessions


def _clean_preview(text: str) -> str:
    """清洗 preview 文本，去掉系统注入内容"""
    # 去掉 [环境：...] 前缀
    text = re.sub(r"^\[环境：[^\]]*\]\s*", "", text)
    # 去掉 <local-command-caveat>...</local-command-caveat> 及其后的系统文本
    text = re.sub(r"<local-command-caveat>.*?</local-command-caveat>\s*", "", text, flags=re.DOTALL)
    # 去掉 <system-reminder>...</system-reminder>
    text = re.sub(r"<system-reminder>.*?</system-reminder>\s*", "", text, flags=re.DOTALL)
    # 去掉其他 XML-like 系统标签
    text = re.sub(r"<[a-z_-]+>.*?</[a-z_-]+>\s*", "", text, flags=re.DOTALL)
    return text.strip()


def _parse_session_file(fpath: str, session_id: str, mtime: float) -> dict:
    """从 .jsonl 文件提取首条用户消息（作为 preview）、cwd、时间戳"""
    preview = ""
    cwd = ""
    started_at = datetime.fromtimestamp(mtime).isoformat()

    try:
        with open(fpath, encoding="utf-8", errors="replace") as f:
            for raw in f:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    d = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if d.get("type") != "user":
                    continue
                # 取 cwd
                if not cwd and d.get("cwd"):
                    cwd = d["cwd"]
                # 取 timestamp
                if d.get("timestamp"):
                    started_at = d["timestamp"][:19].replace("T", " ")
                # 取用户消息文本
                msg = d.get("message", {})
                content = msg.get("content", "")
                if isinstance(content, list):
                    text = " ".join(b.get("text", "") for b in content if b.get("type") == "text").strip()
                else:
                    text = str(content).strip()
                if text:
                    text = _clean_preview(text)
                    if text:
                        preview = text[:50]
                        break
    except OSError:
        pass

    return {"session_id": session_id, "started_at": started_at, "cwd": cwd, "preview": preview, "source": "terminal"}


# qoder 的会话也是 <projects>/<cwd-slug>/<sid>.jsonl，行格式与 Claude 相同（type=user/
# assistant + message.content）。不一起找的话，后台摘要会把 qoder 会话全标成「已被清理」。
QODER_PROJECTS_DIR = os.path.expanduser("~/.qoder/projects")


def _find_session_file(session_id: str) -> str | None:
    """在 ~/.claude/projects/（以及 qoder 的 ~/.qoder/projects/）下找到 session 对应的 .jsonl 文件"""
    for root in (CLAUDE_PROJECTS_DIR, QODER_PROJECTS_DIR):
        if not os.path.isdir(root):
            continue
        for project_dir in os.listdir(root):
            project_path = os.path.join(root, project_dir)
            if not os.path.isdir(project_path):
                continue
            fpath = os.path.join(project_path, f"{session_id}.jsonl")
            if os.path.isfile(fpath):
                return fpath
    return None


def _extract_conversation_context(fpath: str, max_chars: int = 2000) -> str:
    """从 .jsonl 提取前几轮对话文本，用于生成摘要"""
    parts = []
    total = 0
    try:
        with open(fpath, encoding="utf-8", errors="replace") as f:
            for raw in f:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    d = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if d.get("type") not in ("user", "assistant"):
                    continue
                if d.get("isMeta"):
                    continue
                msg = d.get("message", {})
                content = msg.get("content", "")
                if isinstance(content, list):
                    text = " ".join(b.get("text", "") for b in content if b.get("type") == "text").strip()
                else:
                    text = str(content).strip()
                if not text:
                    continue
                text = _clean_preview(text)
                if not text:
                    continue
                role = "用户" if d["type"] == "user" else "助手"
                part = f"{role}: {text}"
                parts.append(part)
                total += len(part)
                if total >= max_chars:
                    break
    except OSError:
        pass
    return "\n".join(parts)


def _token_if_valid(creds: dict) -> str | None:
    """从 credentials dict 取未过期的 accessToken；过期或缺失返回 None"""
    oauth = creds.get("claudeAiOauth", {})
    token = oauth.get("accessToken")
    if not token:
        return None
    exp = oauth.get("expiresAt")
    # 留 60s 余量；无 expiresAt 时保守认为可用
    if exp and exp < int(datetime.now().timestamp() * 1000) + 60_000:
        return None
    return token


def _get_api_token() -> str | None:
    """获取 Claude API token：未过期的凭证文件 → env token 池 / CLAUDE_CODE_OAUTH_TOKEN → Mac keychain"""
    # 1) credentials 文件（可能是过期的陈旧残留，需校验 expiresAt）
    try:
        creds_path = os.path.expanduser("~/.claude/.credentials.json")
        if os.path.isfile(creds_path):
            with open(creds_path) as f:
                token = _token_if_valid(json.load(f))
            if token:
                return token
    except Exception:
        pass
    # 2) env token 池（服务器：CLI 走 CLAUDE_CODE_OAUTH_TOKEN，凭证文件早过期、也没有
    #    keychain——12-13~12-20 后台摘要因此 0 成功、积压 1744 个）。setup-token 只有
    #    user:inference，调 /v1/messages 生成摘要够用。
    try:
        from account_switcher import _load_env_tokens

        pool = _load_env_tokens()
        token = pool["tokens"].get(pool["active"])
        if token:
            return token
    except Exception:
        pass
    env_token = (os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or "").strip()
    if env_token:
        return env_token
    if sys.platform != "darwin":
        return None
    # 3) keychain（Mac：文件缺失或 token 过期时回落）
    # ⚠️ 必须走 account_switcher._read_keychain_blob：它按 `-a <用户名>` 精确取条目。
    # 新版 CLI 把凭证写在 acct=<macOS 用户名> 上，不带 -a 的 `security` 会随机命中
    # 同 service 名的历史死条目 → 拿到过期 token → 这里返回 None → 后台摘要 7 天 0 成功
    # 且不报错（/usage 的同款坑在 89b54bb 修过，这里当时漏了）。
    try:
        from account_switcher import _read_keychain_blob, ensure_keychain_intact

        ensure_keychain_intact()  # keychain 被外部进程写丢时自愈
        blob = _read_keychain_blob()
        if not blob:
            return None
        return _token_if_valid(json.loads(blob))
    except Exception:
        return None


def generate_summary(session_id: str, token: str | None = None) -> str:
    """为指定 session 调用 haiku 生成一句话摘要"""
    fpath = _find_session_file(session_id)
    if not fpath:
        return ""
    context = _extract_conversation_context(fpath)
    if not context:
        return ""
    if token is None:
        token = _get_api_token()
    if not token:
        return ""

    body = json.dumps(
        {
            "model": "claude-haiku-4-5-20251001",
            "max_tokens": 40,
            "messages": [
                {
                    "role": "user",
                    "content": (
                        "用10-20个中文字总结这段对话的主题。直接返回摘要，不加引号不加标点。\n\n" + context[:2000]
                    ),
                }
            ],
        }
    ).encode()

    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "anthropic-beta": "oauth-2025-04-20",
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    try:
        ctx = ssl.create_default_context()
        with urllib.request.urlopen(req, context=ctx, timeout=15) as resp:
            result = json.loads(resp.read())
            blocks = result.get("content", [])
            if blocks and blocks[0].get("type") == "text":
                return blocks[0]["text"].strip()
    except urllib.error.HTTPError as e:
        print(f"[摘要API] {session_id[:8]} HTTP {e.code}: {e.read().decode()[:100]}", flush=True)
    except Exception as e:
        print(f"[摘要API] {session_id[:8]} {type(e).__name__}: {e}", flush=True)
    return ""


def _write_custom_title(session_id: str, title: str):
    """将摘要作为 custom-title 写入 .jsonl，让 CLI 终端也能显示"""
    fpath = _find_session_file(session_id)
    if not fpath:
        return
    # 检查是否已有 custom-title 行，幂等
    try:
        with open(fpath, encoding="utf-8", errors="replace") as f:
            for raw in f:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    d = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if d.get("type") == "custom-title":
                    return  # 已存在，跳过
    except OSError:
        return
    # 追加 custom-title 行
    entry = json.dumps({"type": "custom-title", "customTitle": title, "sessionId": session_id}, ensure_ascii=False)
    try:
        with open(fpath, "a", encoding="utf-8") as f:
            f.write(entry + "\n")
    except OSError:
        pass


LEGACY_SESSIONS_FILE = os.path.join(SESSIONS_DIR, "sessions.json")


def _sessions_file_for(profile: str) -> str:
    """每个 profile 一份独立的 sessions json。"""
    return os.path.join(SESSIONS_DIR, f"sessions-{profile}.json")


# ── 话题归档：久不活跃的话题移出主文件 ─────────────────────────────
# 12-20 实测 sessions-main.json 11MB、__thread__ 下 9771 个话题，6661 个 30 天没动；
# 每次保存整份 indent=2 重写 350ms，且在所有 bot 共用的事件循环里同步做，每轮至少
# 存 3 次 ≈ 卡住全部 bot 1 秒。启动时把久不活跃的话题挪进 *.archive.json；
# 有人回到老话题时按需从归档取回，对调用方透明。
THREAD_ARCHIVE_DAYS = int(os.getenv("CC_LARK_THREAD_ARCHIVE_DAYS", "30") or "30")


# 改一个会话只追加一行日志（见 session_journal），主文件隔这么久才整份写一次。
# 0 = 每次改动都整份重写（老行为）。
CHECKPOINT_SEC = float(os.getenv("CC_LARK_SESSION_CHECKPOINT_SEC", "300") or "300")


def _archive_file_for(sessions_file: str) -> str:
    base, ext = os.path.splitext(sessions_file)
    return f"{base}.archive{ext or '.json'}"


def _write_atomic(path: str, payload: str) -> None:
    # 临时文件按「进程 + 线程」起名，同时在写的两方各写各的。以前全都写 <path>.tmp：
    # 后台摘要线程和事件循环的保存撞上时，两边往同一个文件里写，先 replace 的把它搬走，
    # 后 replace 的抛 FileNotFoundError，谁在调用谁那件事就丢了（2026-09 ~ 12 共 6 次：
    # 派活 2、唤醒 1、用户消息 1、摘要 2），两份内容还可能混着落盘。
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(payload)
        os.replace(tmp, path)  # 原子操作，崩溃时不会截断原文件
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _sweep_stale_tmp(path: str, max_age_s: float = 3600.0) -> None:
    """清掉写到一半就被杀掉的进程留下的临时文件（一个最大几 MB）。只碰一小时前的，
    别的进程正在写的不动。"""
    cutoff = time.time() - max_age_s
    for tmp in glob.glob(glob.escape(path) + ".*.tmp"):
        try:
            if os.path.getmtime(tmp) < cutoff:
                os.unlink(tmp)
        except OSError:
            pass


def _dump_compact(data) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


class _ArchivedThreadBucket(dict):
    """SHARED_THREAD_UID 桶：本身只装活跃话题，查不到的话题 key 去归档文件里找，
    找到就搬回来（之后随主文件一起保存）。归档文件第一次用到才读，读一次常驻。

    只拦截按 key 的访问（in / [] / get / setdefault）；遍历只看得到活跃话题——
    归档的都是一个月没人碰的，/resume 列表、扫描类功能看不到它们可以接受。
    """

    def __init__(self, *args, archive_path: str = "", **kwargs):
        super().__init__(*args, **kwargs)
        self._archive_path = archive_path
        self._archive: dict | None = None

    def _archived(self) -> dict:
        if self._archive is None:
            self._archive = {}
            if self._archive_path and os.path.exists(self._archive_path):
                try:
                    with open(self._archive_path, encoding="utf-8") as f:
                        loaded = json.load(f)
                    if isinstance(loaded, dict):
                        self._archive = loaded
                except Exception:
                    pass
        return self._archive

    def _restore(self, key) -> bool:
        if not isinstance(key, str) or ":" not in key or dict.__contains__(self, key):
            return False
        entry = self._archived().get(key)
        if not isinstance(entry, dict):
            return False
        dict.__setitem__(self, key, entry)
        return True

    def __contains__(self, key):
        return dict.__contains__(self, key) or self._restore(key)

    def __getitem__(self, key):
        if not dict.__contains__(self, key):
            self._restore(key)
        return dict.__getitem__(self, key)

    def get(self, key, default=None):
        if not dict.__contains__(self, key):
            self._restore(key)
        return dict.get(self, key, default)

    def setdefault(self, key, default=None):
        if not dict.__contains__(self, key):
            self._restore(key)
        return dict.setdefault(self, key, default)

    def __deepcopy__(self, memo):
        clone = _ArchivedThreadBucket(copy.deepcopy(dict(self), memo), archive_path=self._archive_path)
        clone._archive = self._archive
        return clone


def _thread_last_active(entry: dict) -> str:
    """话题最后活跃时间（ISO 字符串，可直接比大小）。老数据没有 last_active_at，
    退回当前 / 历史会话的 started_at 里最新的那个。"""
    ts = str(entry.get("last_active_at") or "")
    cur = entry.get("current")
    if isinstance(cur, dict):
        ts = max(ts, str(cur.get("started_at") or ""))
    for h in entry.get("history") or []:
        if isinstance(h, dict):
            ts = max(ts, str(h.get("started_at") or ""))
    return ts


_STORES: "weakref.WeakSet[SessionStore]" = weakref.WeakSet()


def flush_all() -> None:
    """热重启换代码前：每个 bot 把欠着的整份写盘补上。

    不补也不丢（新进程会从日志重放），补上是为了换成不认识日志的老版本时也能读到最新的。"""
    for store in list(_STORES):
        try:
            store.flush()
        except Exception as e:
            print(f"[session] {store.profile} 重启前保存失败（改动在日志里，启动时补）: {e}", flush=True)


class Session:
    def __init__(
        self,
        session_id: str | None,
        model: str,
        cwd: str,
        permission_mode: str,
        workspace: str = "",
        runner: str = "claude",
        effort: str | None = None,
    ):
        self.session_id = session_id
        self.model = model
        self.cwd = cwd
        self.permission_mode = permission_mode
        self.workspace = workspace
        self.runner = runner
        self.effort = effort


class SessionStore:
    def __init__(
        self,
        profile: str = "default",
        default_cwd: str | None = None,
        chat_default_cwd: dict[str, str] | None = None,
        user_default_cwd: dict[str, str] | None = None,
        default_runner: str | None = None,
        default_model: str | None = None,
        shared_thread_sessions: bool | None = None,
        chat_default_model: dict[str, str] | None = None,
        chat_default_effort: dict[str, str] | None = None,
        env_refresh: Callable[[], None] | None = None,
    ):
        """
        每个 profile 独占一个 SessionStore 实例和一份 json 文件。
        env_refresh：取默认模型 / 强度前先调它，让 .env 里改的模型配置不用重启就生效
        （BotInstance 传 user_acl.refresh(profile)；没变时只是一次 stat）。
        default_cwd 给新用户的初始 cwd（覆盖全局 DEFAULT_CWD）。
        chat_default_cwd 给指定 chat_id 的初始 cwd（仅在新建 chat 数据时生效，
        不会覆盖 sessions.json 里已有的 chat）。键用 normalized chat_key：
        私聊用 "private"，群聊用 chat_id 原值。
        """
        os.makedirs(SESSIONS_DIR, exist_ok=True)
        self.profile = profile
        self._shared_threads = THREAD_SHARED_SESSION if shared_thread_sessions is None else shared_thread_sessions
        self._default_cwd = default_cwd or DEFAULT_CWD
        self._default_runner = (default_runner or DEFAULT_RUNNER or "claude").strip().lower()
        if self._default_runner not in RUNNERS:
            self._default_runner = "claude"
        self._default_model = default_model or DEFAULT_MODEL
        # 必须持有 profile 的同一个 dict（空 dict 也一样，不能 `or {}` 换成新对象）：
        # /group add 和外部 API 的 /api/v1/chats 都是实时往 profile.chat_default_cwd 里加映射，
        # 换了对象这里就永远看不到，新群的话题会落回 default_cwd。
        self._chat_default_cwd = chat_default_cwd if chat_default_cwd is not None else {}
        # 按人隔离：open_id -> cwd（<PREFIX>_USER_CWD_<open_id>）。优先级高于 chat_default_cwd。
        # 只在会话按发送人分桶时生效（私聊 / 非话题群）；话题群共享桶（哨兵 uid）匹配不到，
        # 自动回退到 chat_default_cwd / default_cwd。实时持有 profile 的 dict，和上面同理。
        self._user_default_cwd = user_default_cwd if user_default_cwd is not None else {}
        # 群级默认模型（<PREFIX>_CHAT_MODEL_<chat_id>），同样持有 profile 的那个 dict。
        self._chat_default_model = chat_default_model if chat_default_model is not None else {}
        # 群级默认推理强度（<PREFIX>_CHAT_EFFORT_<chat_id>），同上持有 profile 的 dict。
        self._chat_default_effort = chat_default_effort if chat_default_effort is not None else {}
        self._env_refresh = env_refresh
        self._sessions_file = _sessions_file_for(profile)
        self._archive_file = _archive_file_for(self._sessions_file)
        self._save_lock = asyncio.Lock()  # 保护 _save() 的全局锁
        self._journal = SessionJournal(self._sessions_file)
        # 整份写盘可能同时有两份在路上（线程里那份 + 换代码前 flush 的那份）：按序号只许新的盖旧的
        self._write_lock = threading.Lock()
        self._written_seq = 0
        self._checkpoint_timer: asyncio.TimerHandle | None = None
        self._checkpoint_loop: asyncio.AbstractEventLoop | None = None
        # 跑 _save_async 的那个事件循环，别的线程要保存时排到它上面去（save_threadsafe）
        self._loop: asyncio.AbstractEventLoop | None = None
        for _f in (self._sessions_file, self._archive_file, self._journal.path):
            _sweep_stale_tmp(_f)
        self._data: dict = self._load()
        replayed = self._journal.replay(self._data, lambda uid: self._data.setdefault(uid, {}))
        if replayed:
            print(f"[session] {profile} 从日志补回 {replayed} 次改动（上次没来得及整份写盘）", flush=True)
        if SHARED_THREAD_UID in self._data:
            self._data[SHARED_THREAD_UID] = self._wrap_thread_bucket(self._data[SHARED_THREAD_UID])
        self._dedup_all_histories()
        try:
            self.archive_stale_threads()
        except Exception as e:
            print(f"[session] {profile} 话题归档失败（不影响运行）: {e}", flush=True)
        _STORES.add(self)

    def _load(self) -> dict:
        # 优先读 profile 专属文件
        if os.path.exists(self._sessions_file):
            try:
                with open(self._sessions_file) as f:
                    return json.load(f)
            except Exception:
                pass
        # 向后兼容：profile=default 且旧的 sessions.json 存在时读一次，下次 save 会写新文件
        if self.profile == "default" and os.path.exists(LEGACY_SESSIONS_FILE):
            try:
                with open(LEGACY_SESSIONS_FILE) as f:
                    return json.load(f)
            except Exception:
                pass
        return {}

    def _wrap_thread_bucket(self, bucket) -> "_ArchivedThreadBucket":
        if isinstance(bucket, _ArchivedThreadBucket):
            return bucket
        return _ArchivedThreadBucket(bucket if isinstance(bucket, dict) else {}, archive_path=self._archive_file)

    def archive_stale_threads(self, days: int | None = None, now: datetime | None = None) -> int:
        """把超过 days 天没活跃的话题挪进归档文件，返回挪了几个。先写归档再删主文件
        里的，中途崩了最多两边都有（主文件优先），不会丢。"""
        days = THREAD_ARCHIVE_DAYS if days is None else days
        bucket = self._data.get(SHARED_THREAD_UID)
        if days <= 0 or not isinstance(bucket, dict):
            return 0
        cutoff = ((now or datetime.now()) - timedelta(days=days)).isoformat()
        stale = [
            k
            for k, v in dict.items(bucket)
            if isinstance(k, str) and ":" in k and isinstance(v, dict) and _thread_last_active(v) < cutoff
        ]
        if not stale:
            return 0
        bucket = self._wrap_thread_bucket(bucket)
        self._data[SHARED_THREAD_UID] = bucket
        archive = bucket._archived()
        for k in stale:
            archive[k] = dict.__getitem__(bucket, k)
        _write_atomic(self._archive_file, _dump_compact(archive))
        for k in stale:
            dict.pop(bucket, k, None)
        self._save()
        print(
            f"[session] {self.profile} 归档 {len(stale)} 个超过 {days} 天没动的话题 → "
            f"{os.path.basename(self._archive_file)}（剩 {len(bucket)} 个）",
            flush=True,
        )
        return len(stale)

    def _touch_thread(self, chat_data: dict) -> None:
        chat_data["last_active_at"] = datetime.now().isoformat(timespec="seconds")

    def _snapshot(self) -> tuple[str, int]:
        """整份序列化，返回（内容, 序号）。要在改数据的那个线程里调。"""
        seq = self._journal.next_seq()
        # 紧凑格式：11MB 的文件 indent=2 序列化 350ms，紧凑 100ms
        return _dump_compact({**self._data, SNAPSHOT_KEY: {"seq": seq}}), seq

    def _write_snapshot(self, payload: str, seq: int) -> None:
        with self._write_lock:
            if seq <= self._written_seq:
                return  # 更新的一份已经落盘了
            _write_atomic(self._sessions_file, payload)
            self._written_seq = seq
        self._journal.trim(seq, _write_atomic)

    def _save(self):
        self._write_snapshot(*self._snapshot())

    async def _save_async(self):
        """整份保存：序列化在事件循环里做（数据同时在被改，不能拿到线程里遍历），
        写盘放到线程里，不让慢盘卡住所有 bot。"""
        self._loop = asyncio.get_running_loop()
        async with self._save_lock:
            if self._checkpoint_timer is not None:
                self._checkpoint_timer.cancel()  # 欠着的改动这一份都带上了
                self._checkpoint_timer = None
            await asyncio.to_thread(self._write_snapshot, *self._snapshot())

    async def _save_chat(self, user_id: str, chat_id: str) -> None:
        """只改了一个会话时用：返回时这个会话已经在磁盘上（日志里），整份的稍后再写。

        别的改动（摘要、工作空间、跨会话的搬动）日志里表达不了，用 _save_async。"""
        uid = self._effective_uid(user_id, chat_id)
        chat_key = self._normalize_chat_key(uid, chat_id)
        if CHECKPOINT_SEC <= 0:
            await self._save_async()
            return
        try:
            self._journal.append(uid, chat_key, self._data[uid][chat_key])
        except OSError as e:
            print(f"[session] {self.profile} 日志写不进，改为整份保存: {e}", flush=True)
            await self._save_async()
            return
        self._arm_checkpoint()

    def _arm_checkpoint(self) -> None:
        loop = asyncio.get_running_loop()
        self._loop = loop
        if self._checkpoint_timer is not None and self._checkpoint_loop is loop:
            return
        self._checkpoint_loop = loop
        self._checkpoint_timer = loop.call_later(CHECKPOINT_SEC, self._checkpoint_due)

    def _checkpoint_due(self) -> None:
        self._checkpoint_timer = None
        spawn(self._checkpoint(), name=f"session-checkpoint-{self.profile}")

    async def _checkpoint(self) -> None:
        try:
            await self._save_async()
        except OSError as e:
            # 改动都还在日志里，没丢；过一会儿再整份写
            print(f"[session] {self.profile} 整份保存失败，稍后再试: {e}", flush=True)
            self._arm_checkpoint()

    def flush(self) -> None:
        """有没写进主文件的改动就现在整份写掉（同步）。换代码之前用。"""
        if self._journal.pending(self._written_seq):
            self._save()

    def save_threadsafe(self, timeout: float = 30.0) -> None:
        """给事件循环之外的线程用（后台摘要线程）。

        那边直接调 _save() 有两个问题：一是在别的线程里遍历事件循环正在改的数据；
        二是它序列化得早、落盘得晚时，会用旧快照盖掉事件循环刚存的新内容，重启后那
        一点改动（比如话题刚换的 session_id）就没了。所以排到事件循环上，和别的保存
        走同一把锁、按先后顺序写。事件循环还没起来（启动阶段）才直接存。"""
        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                here = asyncio.get_running_loop()
            except RuntimeError:
                here = None
            if here is not loop:
                asyncio.run_coroutine_threadsafe(self._save_async(), loop).result(timeout)
                return
        self._save()

    async def _bg_generate_summary(self, user_id: str, session_id: str):
        """后台生成会话摘要，不阻塞消息流"""
        try:
            summary = await asyncio.to_thread(generate_summary, session_id)
            if summary:
                self._data.setdefault(user_id, {}).setdefault("summaries", {})[session_id] = summary
                await asyncio.to_thread(_write_custom_title, session_id, summary)
                await self._save_async()
        except Exception:
            pass

    def _dedup_all_histories(self):
        """启动时清理所有用户 history 中的重复 session_id"""
        changed = False
        for user in self._data.values():
            for chat_data in user.values():
                if not isinstance(chat_data, dict) or "history" not in chat_data:
                    continue
                history = chat_data.get("history", [])
                seen = set()
                cleaned = []
                # 倒序遍历，保留每个 session_id 最后出现的那条
                for h in reversed(history):
                    sid = h.get("session_id")
                    if sid and sid not in seen:
                        seen.add(sid)
                        cleaned.append(h)
                cleaned.reverse()
                if len(cleaned) != len(history):
                    chat_data["history"] = cleaned
                    changed = True
        if changed:
            self._save()

    def _user(self, user_id: str) -> dict:
        if user_id == SHARED_THREAD_UID and user_id not in self._data:
            self._data[user_id] = self._wrap_thread_bucket({})
        return self._data.setdefault(user_id, {})

    def _effective_uid(self, user_id: str, chat_id: str | None) -> str:
        """话题群共享模式下，thread 复合 chat_id（"oc_xxx:omt_yyy"）统一归到
        哨兵桶 SHARED_THREAD_UID —— 同一话题里所有人共享同一个 session。
        私聊（chat_id == user_id）和非话题群聊（无 ":"）保持按发送人分桶。
        幂等：传入哨兵 uid 再映射一次仍是哨兵。"""
        if self._shared_threads and chat_id and ":" in chat_id and chat_id != user_id:
            return SHARED_THREAD_UID
        return user_id

    def _adopt_thread_data(self, chat_key: str) -> dict | None:
        """共享模式下首次访问某话题时，从旧的按用户分桶数据里收养最近的会话，
        让开启共享前已有的话题能无缝续上原 session。取 started_at 最新的一份，
        连带把相关摘要复制到哨兵桶（/resume 列表显示标题用）。"""
        best_uid = None
        best_data = None
        best_ts = ""
        for uid, user_data in self._data.items():
            if uid == SHARED_THREAD_UID or not isinstance(user_data, dict):
                continue
            chat_data = user_data.get(chat_key)
            if not isinstance(chat_data, dict) or not isinstance(chat_data.get("current"), dict):
                continue
            ts = str(chat_data["current"].get("started_at", "") or "")
            if best_data is None or ts > best_ts:
                best_uid, best_data, best_ts = uid, chat_data, ts
        if best_data is None:
            return None
        adopted = copy.deepcopy(best_data)
        src_summaries = self._data.get(best_uid, {}).get("summaries", {})
        if src_summaries:
            sids = {adopted.get("current", {}).get("session_id")}
            sids.update(h.get("session_id") for h in adopted.get("history", []))
            picked = {s: src_summaries[s] for s in sids if s and s in src_summaries}
            if picked:
                self._user(SHARED_THREAD_UID).setdefault("summaries", {}).update(picked)
        return adopted

    def _default_current(self, chat_key: str | None = None, user_id: str | None = None) -> dict:
        # cwd 优先级：按人（USER_CWD）> 按群（CHAT_CWD）> default_cwd。
        # 按人隔离（user_id 命中 _user_default_cwd）优先：私聊 / 非话题群里 user_id 是真实
        # 发送人，命中就落到此人专属目录；话题群共享桶传进来的是哨兵 uid，匹配不到，继续往下。
        cwd = None
        if user_id:
            cwd = self._user_default_cwd.get(user_id)
        if cwd is None:
            # chat_key 在话题群里是 "oc_xxx:omt_yyy" 复合形式，env 里配置的 CHAT_CWD_<id>
            # 用的是裸 chat_id，所以先按完整 key 查，未命中再剥掉 thread 后缀查一次。
            cwd = self._default_cwd
            if chat_key:
                cwd = self._chat_default_cwd.get(chat_key)
                if cwd is None:
                    raw_chat_id = chat_key.split(":", 1)[0]
                    cwd = self._chat_default_cwd.get(raw_chat_id, self._default_cwd)
        return {
            "session_id": None,
            "runner": self._default_runner,
            # model 不再钉死在 session 里。实际用的模型 = model_override（用户用
            # /model 显式选的，缺省 None）or profile 默认（运行时实时取）。这样改
            # config 的默认模型 + 重启，新旧 session 都跟随，不用动代码。
            "model_override": None,
            # /effort 显式选择的话题级覆盖。None 表示继续跟随 profile/CLI 默认；
            # 默认值不落盘，避免配置变化后旧会话被钉死。
            "effort_override": None,
            "cwd": cwd,
            "permission_mode": PERMISSION_MODE,
            "started_at": datetime.now().isoformat(),
            "preview": "",
            "workspace": "",
            # 话题群：上一次处理过的 thread 消息 id，用于增量拉取新评论
            "last_seen_message_id": "",
            "last_usage": {},
        }

    def _normalize_chat_key(self, user_id: str, chat_id: str) -> str:
        return "private" if chat_id == user_id else chat_id

    def _ensure_current_defaults(self, current: dict, chat_key: str | None = None, user_id: str | None = None) -> bool:
        changed = False
        defaults = self._default_current(chat_key=chat_key, user_id=user_id)
        stored_runner = current.get("runner")
        # /runner 显式切过的话题（runner_pinned）不动：那是用户选的，不是配置漂移。
        # 以前没有这个标记，/runner 切完下一条消息就被这里打回 profile runner，等于没切。
        pinned = bool(current.get("runner_pinned")) and stored_runner in SWITCHABLE_RUNNERS
        if stored_runner != self._default_runner and not pinned:
            if stored_runner and stored_runner not in RUNNERS:
                log(
                    self.profile,
                    "session",
                    "warn",
                    f"会话记的 runner {stored_runner!r} 已经没有了，改用 {self._default_runner} chat={(chat_key or '')[:24]}",
                )
            # runner 跟 profile 配置不一致（多为改了配置）：回到 profile 默认 runner，
            # 并清掉为旧 runner 选的模型 override，让模型回落到 profile 默认。
            current["runner"] = self._default_runner
            current.pop("runner_pinned", None)
            current["model_override"] = None
            current["effort_override"] = None
            current["session_id"] = None
            current["preview"] = ""
            current["started_at"] = datetime.now().isoformat()
            changed = True

        # 模型 override 与当前 runner 不兼容时（如 agy 话题被误写 opus[1m]）：自动清除，自愈回落
        override = current.get("model_override")
        active_runner = current.get("runner", self._default_runner)
        if override:
            try:
                from bot_config import is_model_compatible_with_runner

                if not is_model_compatible_with_runner(override, active_runner):
                    current["model_override"] = None
                    changed = True
            except Exception:
                pass

        for key, value in defaults.items():
            if key not in current:
                current[key] = value
                changed = True
        return changed

    def _migrate_to_user_cwd(self, user_id: str, chat_key: str, chat_data: dict) -> bool:
        """USER_CWD 配上之前就有的老会话：等同于替此人发一次 /new。

        触发条件：此人配了 USER_CWD，且当前会话还停在 profile 的 default_cwd 上（即建于
        配置之前、也没被 /ws 换到别处）。做法和 reset_current_to_defaults 一样：旧会话进
        history（/resume 能找回），current 换成新会话、cwd 落到此人目录。不然老会话会一直
        带着共享目录和旧上下文，隔离形同虚设，又没法从外面替他重置（运行中改 sessions
        json 会被内存整份写回覆盖）。话题群共享桶的 user_id 是哨兵，匹配不到，不受影响。
        """
        user_cwd = self._user_default_cwd.get(user_id) if user_id else None
        cur = chat_data.get("current")
        if not user_cwd or not isinstance(cur, dict):
            return False
        if cur.get("cwd") != self._default_cwd or user_cwd == self._default_cwd:
            return False
        old_id = cur.get("session_id")
        if old_id:
            history = [h for h in chat_data.get("history", []) if h.get("session_id") != old_id]
            history.append(
                {
                    "session_id": old_id,
                    "runner": cur.get("runner", self._default_runner),
                    "started_at": cur.get("started_at", ""),
                    "preview": cur.get("preview", ""),
                }
            )
            chat_data["history"] = history[-20:]
            if not self._data.get(user_id, {}).get("summaries", {}).get(old_id):
                try:
                    asyncio.get_running_loop().create_task(self._bg_generate_summary(user_id, old_id))
                except RuntimeError:
                    pass  # 没有事件循环（同步调用/测试）：摘要以后由批量补摘要兜底
        chat_data["current"] = self._default_current(chat_key=chat_key, user_id=user_id)
        try:
            log(
                self.profile,
                "session",
                "info",
                f"USER_CWD 迁移 user={user_id[:12]} chat={chat_key[:24]} "
                f"old_session={str(old_id)[:13]} cwd {self._default_cwd} -> {user_cwd}",
            )
        except Exception:
            pass
        return True

    def _migrate_moved_cwd(self, user_id: str, chat_key: str, chat_data: dict) -> bool:
        """群的工作目录搬了家：老话题存的目录跟着换过去，会话 id 不动（上下文接着用）。

        触发条件：CC_LARK_CWD_MOVES 里登记了「旧=>新」，这个群现在配的 CHAT_CWD 就是新目录，
        而话题存的还是那个旧目录。/ws 手动换到别处的话题不动；按人钉了 USER_CWD 的走
        _migrate_to_user_cwd。Claude 的会话记录由 claude_runner 在下一轮开跑前同步到新目录
        （见 cwd_moves.py，那里也写了为什么不在这一刻搬）。
        """
        cur = chat_data.get("current")
        if not isinstance(cur, dict) or not chat_key:
            return False
        if user_id and self._user_default_cwd.get(user_id):
            return False
        target = self._chat_default_cwd.get(chat_key)
        if target is None:
            target = self._chat_default_cwd.get(chat_key.split(":", 1)[0])
        old = cur.get("cwd")
        if not target or not old or old == target:
            return False
        import cwd_moves

        if not cwd_moves.is_move(old, target):
            return False
        cur["cwd"] = target
        try:
            log(
                self.profile,
                "session",
                "info",
                f"工作目录搬家 chat={chat_key[:40]} session={str(cur.get('session_id'))[:13]} cwd {old} -> {target}",
            )
        except Exception:
            pass
        return True

    async def _ensure_chat_data(self, user_id: str, chat_id: str) -> dict:
        user_id = self._effective_uid(user_id, chat_id)
        user = self._user(user_id)
        chat_key = self._normalize_chat_key(user_id, chat_id)
        changed = False
        whole = False  # 动到了这个会话以外的数据：只记这一个会话不够，要整份存

        if chat_key not in user:
            # 兼容旧结构：首次访问私聊时把顶层 current/history 迁入 private。
            if chat_key == "private" and isinstance(user.get("current"), dict):
                whole = True
                user[chat_key] = {"current": user.pop("current"), "history": user.pop("history", [])}
            else:
                # 共享话题桶首次访问：先尝试收养旧的按用户分桶数据（无缝续 session）
                adopted = self._adopt_thread_data(chat_key) if user_id == SHARED_THREAD_UID else None
                whole = adopted is not None  # 摘要也跟着搬了
                user[chat_key] = adopted or {
                    "current": self._default_current(chat_key=chat_key, user_id=user_id),
                    "history": [],
                }
            changed = True

        chat_data = user[chat_key]
        if self._ensure_current_defaults(
            chat_data.setdefault("current", self._default_current(chat_key=chat_key, user_id=user_id)),
            chat_key=chat_key,
            user_id=user_id,
        ):
            changed = True
        if self._migrate_to_user_cwd(user_id, chat_key, chat_data):
            changed = True
        if self._migrate_moved_cwd(user_id, chat_key, chat_data):
            changed = True
        if "history" not in chat_data:
            chat_data["history"] = []
            changed = True

        if whole:
            await self._save_async()
        elif changed:
            await self._save_chat(user_id, chat_id)

        return chat_data

    def thread_owner(self, chat_id: str) -> str | None:
        """Read-only legacy ownership lookup, including sessions still awaiting an ID.

        Never adopt another user's bucket or create a default session during routing.
        Multiple non-shared owners are ambiguous and must not be guessed.
        """
        owners = [
            uid
            for uid, data in self._data.items()
            if isinstance(data, dict)
            and isinstance(data.get(chat_id), dict)
            and isinstance(data[chat_id].get("current"), dict)
        ]
        if self._shared_threads and owners:
            return self.find_primary_user() or None
        if len(owners) == 1 and owners[0] != SHARED_THREAD_UID:
            return owners[0]
        if owners and not self._shared_threads:
            raise ValueError("目标话题存在多个或不兼容的用户归属，不能选择默认用户")
        return None

    def has_chat_record(self, user_id: str, chat_id: str) -> bool:
        """只读检查：这个 chat（含话题复合 key "oc_xxx:omt_yyy"）是否已有会话记录。
        不创建任何数据。扫所有桶——共享话题模式的哨兵桶和旧的按用户分桶都算，
        与 _adopt_thread_data 的收养语义保持一致。"""
        uid = self._effective_uid(user_id, chat_id)
        chat_key = self._normalize_chat_key(uid, chat_id)
        for user_data in self._data.values():
            if not isinstance(user_data, dict):
                continue
            chat_data = user_data.get(chat_key)
            if not isinstance(chat_data, dict):
                continue
            cur = chat_data.get("current") or {}
            if cur.get("session_id") or chat_data.get("history"):
                return True
        return False

    def get_summary(self, user_id: str, session_id: str) -> str:
        """获取缓存的摘要。共享话题模式下回落查哨兵桶（调用方常拿真实
        sender uid 来查，而共享话题的摘要存在 SHARED_THREAD_UID 下）。"""
        summary = self._user(user_id).get("summaries", {}).get(session_id, "")
        if not summary and self._shared_threads and user_id != SHARED_THREAD_UID:
            summary = self._data.get(SHARED_THREAD_UID, {}).get("summaries", {}).get(session_id, "")
        return summary

    def get_all_unsummarized(self) -> list[tuple[str, str]]:
        """返回所有缺摘要的 (user_id, session_id) 列表"""
        results = []
        for user_id, user_data in self._data.items():
            summaries = user_data.get("summaries", {})
            for _chat_key, chat_data in user_data.items():
                if not isinstance(chat_data, dict) or "history" not in chat_data:
                    continue
                cur_sid = chat_data.get("current", {}).get("session_id")
                if cur_sid and not summaries.get(cur_sid):
                    results.append((user_id, cur_sid))
                for h in chat_data.get("history", []):
                    sid = h.get("session_id", "")
                    if sid and not summaries.get(sid):
                        results.append((user_id, sid))
        return results

    async def batch_set_summaries(self, user_id: str, summaries: dict):
        """批量缓存摘要并保存"""
        user = self._user(user_id)
        user.setdefault("summaries", {}).update(summaries)
        await self._save_async()

    def _refresh_env(self) -> None:
        fn = self._env_refresh
        if fn is None:
            return
        try:
            fn()
        except Exception as e:
            print(f"[env] {self.profile} 重读 .env 失败，沿用旧配置: {e}", flush=True)

    @property
    def default_model(self) -> str:
        """profile 当前默认模型（启动时来自 config；.env 改了热重读 / /all 改全局默认时运行时更新）"""
        self._refresh_env()
        return self._default_model

    def set_default_model(self, model: str) -> None:
        """运行时换 profile 默认模型（/all 卡上的「全局默认模型」按钮）。

        和群级默认一样不落进 sessions.json：没有 /model 覆盖的会话（新话题、老话题、
        派进来的子会话、cron）下一条消息起就用它。持久化靠调用方写 .env。
        """
        model = (model or "").strip()
        if model:
            self._default_model = model

    def default_model_for(self, chat_id: str | None = None, runner: str | None = None) -> str:
        """这个会话没有 /model 覆盖时该用的模型：群级默认优先，否则 profile 默认。

        chat_id 在话题群里是 "oc_xxx:omt_yyy" 复合形式，配置里写的是裸 chat_id，
        所以先按完整 key 查，未命中再剥掉话题后缀查（同 _default_current 的 cwd）。
        群级默认只在它属于该会话的 runner 时才用——话题被 /runner 切到别的后端后，
        不能把 opus 塞给 codex。
        """
        self._refresh_env()
        if chat_id:
            model = self._chat_value(self._chat_default_model, chat_id)
            if model:
                try:
                    from bot_config import is_model_compatible_with_runner, normalize_model

                    if is_model_compatible_with_runner(model, runner or self._default_runner):
                        return normalize_model(model) or self._default_model
                except Exception:
                    pass
        return self._default_model

    @staticmethod
    def _chat_value(mapping: dict, chat_id: str | None) -> str | None:
        """群级配置按完整 key 查，未命中再剥掉话题后缀（oc_xxx:omt_yyy → oc_xxx）查。"""
        if not chat_id:
            return None
        value = mapping.get(chat_id)
        if value is None and ":" in chat_id:
            value = mapping.get(chat_id.split(":", 1)[0])
        return value

    def default_effort_for(self, chat_id: str | None = None, runner: str | None = None) -> str | None:
        """这个会话没有 /effort 覆盖时的群级默认推理强度；没配 / 不适用返回 None
        （由 runner 再落到 profile env 文件 / 全局 CLAUDE_EFFORT / CLI 默认）。

        档位是 Claude 的 low~max，所以只对 claude runner 生效——话题被 /runner 切到
        别的后端后不能把 max 塞给它。
        """
        self._refresh_env()
        if (runner or self._default_runner).lower() != "claude":
            return None
        value = (self._chat_value(self._chat_default_effort, chat_id) or "").strip().lower()
        from bot_config import CLAUDE_EFFORT_LEVELS

        return value if value in CLAUDE_EFFORT_LEVELS else None

    async def get_current(self, user_id: str, chat_id: str) -> Session:
        """Get current session config for a specific chat"""
        cur = await self.get_current_raw(user_id, chat_id)
        # 无缝衔接：thread 还没绑定 session 时，若它对应一个被镜像的本机终端会话，
        # 就把它绑到那个 session_id + cwd——于是在 Lark 这个 thread 里回复会直接
        # --resume 终端会话。只绑一次（绑完落盘 session_id+cwd，之后正常续）。
        if not cur.get("session_id") and chat_id and ":" in chat_id:
            try:
                thread_id = chat_id.split(":", 1)[1]
                bound = _lookup_mirror_thread(thread_id)
                if bound:
                    cur["session_id"] = bound["session_id"]
                    if bound.get("cwd"):
                        cur["cwd"] = bound["cwd"]
                    if not cur.get("preview"):
                        cur["preview"] = (bound.get("preview") or "")[:40]
                    await self._save_chat(user_id, chat_id)
                    # 交接给 cc-lark 后，停掉镜像对该 session 的跟踪，避免重复卡片
                    _release_mirror_session(bound["session_id"], thread_id)
            except Exception:
                pass
        return Session(
            session_id=cur.get("session_id"),
            # 没有显式 override 就用群级默认 / profile 默认（实时取，配置变了即生效）
            model=cur.get("model_override") or self.default_model_for(chat_id, cur.get("runner", self._default_runner)),
            cwd=cur.get("cwd", self._default_cwd),
            permission_mode=cur.get("permission_mode", PERMISSION_MODE),
            workspace=cur.get("workspace", ""),
            runner=cur.get("runner", self._default_runner),
            # 没有 /effort 覆盖就用群级默认（实时取）；都没有是 None，runner 再落到全局
            effort=cur.get("effort_override")
            or self.default_effort_for(chat_id, cur.get("runner", self._default_runner)),
        )

    async def on_claude_response(
        self, user_id: str, chat_id: str, new_session_id: str, first_message: str, usage: dict | None = None
    ):
        """Claude 回复后用返回的 session_id 更新状态"""
        user_id = self._effective_uid(user_id, chat_id)
        chat_data = await self._ensure_chat_data(user_id, chat_id)
        self._touch_thread(chat_data)
        cur = chat_data["current"]
        old_id = cur.get("session_id")

        if old_id and old_id != new_session_id:
            # 归档旧 session（先去重，避免同一 session_id 重复出现）
            chat_data["history"] = [h for h in chat_data["history"] if h["session_id"] != old_id]
            chat_data["history"].append(
                {
                    "session_id": old_id,
                    "runner": cur.get("runner", self._default_runner),
                    "started_at": cur.get("started_at", ""),
                    "preview": cur.get("preview", ""),
                }
            )
            chat_data["history"] = chat_data["history"][-20:]
            cur["started_at"] = datetime.now().isoformat()
            # 异步生成摘要，不阻塞消息流
            summaries = self._data[user_id].get("summaries", {})
            if not summaries.get(old_id):
                spawn(self._bg_generate_summary(user_id, old_id), name="session-summary")

        cur["session_id"] = new_session_id
        if usage:
            cur["last_usage"] = usage
        if not cur.get("preview"):
            cur["preview"] = _clean_preview(first_message)[:40]
        await self._save_chat(user_id, chat_id)

    async def on_agent_response(
        self, user_id: str, chat_id: str, new_session_id: str, first_message: str, usage: dict | None = None
    ):
        """Agent 回复后用返回的 session/thread id 更新状态。"""
        await self.on_claude_response(user_id, chat_id, new_session_id, first_message, usage=usage)

    async def new_session(self, user_id: str, chat_id: str) -> str:
        """Start a new session for a specific chat, return old session title"""
        user_id = self._effective_uid(user_id, chat_id)
        chat_data = await self._ensure_chat_data(user_id, chat_id)
        cur = chat_data["current"]
        old_title = ""

        if cur.get("session_id"):
            old_id = cur["session_id"]
            # Archive current session (dedup first)
            chat_data["history"] = [h for h in chat_data.get("history", []) if h["session_id"] != old_id]
            chat_data["history"].append(
                {
                    "session_id": old_id,
                    "runner": cur.get("runner", self._default_runner),
                    "started_at": cur.get("started_at", ""),
                    "preview": cur.get("preview", ""),
                }
            )
            chat_data["history"] = chat_data["history"][-20:]

            # 摘要：有缓存就用，没有就后台生成（不阻塞 /new 响应）
            summaries = self._data[user_id].get("summaries", {})
            old_title = summaries.get(old_id, "")
            if not old_title:
                spawn(self._bg_generate_summary(user_id, old_id), name="session-summary")

        # Create new session
        chat_data["current"] = {
            "session_id": None,
            "runner": cur.get("runner", self._default_runner),
            # /runner 显式切过的后端，/new 之后继续用
            "runner_pinned": bool(cur.get("runner_pinned")),
            # 沿用显式 override（若有）；没有就继续跟随 profile 默认
            "model_override": cur.get("model_override"),
            # effort 是话题配置，/new 只换 CLI session，继续沿用当前覆盖。
            "effort_override": cur.get("effort_override"),
            "cwd": cur.get("cwd", self._default_cwd),
            "permission_mode": cur.get("permission_mode", PERMISSION_MODE),
            "started_at": datetime.now().isoformat(),
            "preview": "",
            "workspace": cur.get("workspace", ""),
            "last_seen_message_id": "",
            "last_usage": {},
        }
        await self._save_chat(user_id, chat_id)
        return old_title

    async def reset_current_to_defaults(self, user_id: str, chat_id: str) -> str:
        """Start a fresh session and reset current chat config to profile defaults."""
        user_id = self._effective_uid(user_id, chat_id)
        chat_data = await self._ensure_chat_data(user_id, chat_id)
        cur = chat_data["current"]
        old_title = ""

        if cur.get("session_id"):
            old_id = cur["session_id"]
            chat_data["history"] = [h for h in chat_data.get("history", []) if h["session_id"] != old_id]
            chat_data["history"].append(
                {
                    "session_id": old_id,
                    "runner": cur.get("runner", self._default_runner),
                    "started_at": cur.get("started_at", ""),
                    "preview": cur.get("preview", ""),
                }
            )
            chat_data["history"] = chat_data["history"][-20:]
            summaries = self._data[user_id].get("summaries", {})
            old_title = summaries.get(old_id, "")
            if not old_title:
                spawn(self._bg_generate_summary(user_id, old_id), name="session-summary")

        chat_key = self._normalize_chat_key(user_id, chat_id)
        chat_data["current"] = self._default_current(chat_key=chat_key, user_id=user_id)
        await self._save_chat(user_id, chat_id)
        return old_title

    async def set_model(self, user_id: str, chat_id: str, model: str):
        """Set model for a specific chat"""
        chat_data = await self._ensure_chat_data(user_id, chat_id)
        cur = chat_data["current"]
        if cur.get("session_id"):
            chat_data["history"] = [h for h in chat_data.get("history", []) if h["session_id"] != cur["session_id"]]
            chat_data["history"].append(
                {
                    "session_id": cur["session_id"],
                    "runner": cur.get("runner", self._default_runner),
                    "started_at": cur.get("started_at", ""),
                    "preview": cur.get("preview", ""),
                }
            )
            chat_data["history"] = chat_data["history"][-20:]
        # model 为空 → 清除 override，回落 profile 默认
        active_runner = cur.get("runner", self._default_runner)
        if model:
            from bot_config import is_model_compatible_with_runner

            if not is_model_compatible_with_runner(model, active_runner):
                model = ""
        cur["model_override"] = model or None
        cur["session_id"] = None
        cur["preview"] = ""
        cur["last_usage"] = {}
        cur["started_at"] = datetime.now().isoformat()
        await self._save_chat(user_id, chat_id)

    async def set_model_override(self, user_id: str, chat_id: str, model: str):
        """仅改 model_override、不动 session（safeguards 自动降级续跑用；
        用户手动 /model 换模型仍走 set_model 开新会话）。"""
        chat_data = await self._ensure_chat_data(user_id, chat_id)
        cur = chat_data["current"]
        active_runner = cur.get("runner", self._default_runner)
        if model:
            from bot_config import is_model_compatible_with_runner

            if not is_model_compatible_with_runner(model, active_runner):
                model = ""
        cur["model_override"] = model or None
        await self._save_chat(user_id, chat_id)

    async def set_effort(self, user_id: str, chat_id: str, effort: str):
        """Set a per-conversation reasoning-effort override without changing session."""
        chat_data = await self._ensure_chat_data(user_id, chat_id)
        value = (effort or "").strip().lower()
        chat_data["current"]["effort_override"] = value or None
        await self._save_chat(user_id, chat_id)

    async def set_runner(self, user_id: str, chat_id: str, runner: str, model: str = ""):
        """Set agent runner for a specific chat and start a fresh session."""
        normalized = (runner or "").strip().lower().replace("_", "-")
        if normalized in {"claude-code", "claudecode"}:
            normalized = "claude"
        if normalized in {"mimo-code", "mimocode"}:
            normalized = "mimo"
        if normalized in {"antigravity", "antigravity-cli", "gemini"}:
            normalized = "agy"
        if normalized in {"qodercli", "qoder-cli"}:
            normalized = "qoder"
        if normalized in {"kiro-cli", "kirocli"}:
            normalized = "kiro"
        if normalized in {"pi-agent", "pi-coding-agent", "pi-mono"}:
            normalized = "pi"
        if normalized not in RUNNERS:
            raise ValueError(
                "runner must be 'claude', 'codex', 'opencode', 'mimo', 'grok', 'maka', 'agy', 'qoder', 'kiro' or 'pi'"
            )
        chat_data = await self._ensure_chat_data(user_id, chat_id)
        cur = chat_data["current"]
        runner_changed = cur.get("runner", self._default_runner) != normalized
        if cur.get("session_id"):
            chat_data["history"] = [h for h in chat_data.get("history", []) if h["session_id"] != cur["session_id"]]
            chat_data["history"].append(
                {
                    "session_id": cur["session_id"],
                    "runner": cur.get("runner", self._default_runner),
                    "started_at": cur.get("started_at", ""),
                    "preview": cur.get("preview", ""),
                }
            )
            chat_data["history"] = chat_data["history"][-20:]
        cur["runner"] = normalized
        # 切到 profile 默认之外、且不用专门 bot 的后端（pi）才钉住；切回默认就恢复「跟随配置」
        if normalized != self._default_runner and normalized in SWITCHABLE_RUNNERS:
            cur["runner_pinned"] = True
        else:
            cur.pop("runner_pinned", None)
        if runner_changed:
            # 不同 runner 支持的 effort 档位不同（如 Codex 的 ultra），不可沿用。
            cur["effort_override"] = None
        # 切 runner 时带的模型作为显式 override（不同 runner 模型不通用）
        if model:
            cur["model_override"] = model
        cur["session_id"] = None
        cur["preview"] = ""
        cur["last_usage"] = {}
        cur["started_at"] = datetime.now().isoformat()
        await self._save_chat(user_id, chat_id)

    async def set_cwd(self, user_id: str, chat_id: str, cwd: str, workspace_name: str | None = None):
        """Set working directory for a specific chat"""
        chat_data = await self._ensure_chat_data(user_id, chat_id)
        chat_data["current"]["cwd"] = cwd
        chat_data["current"]["workspace"] = workspace_name or ""
        await self._save_chat(user_id, chat_id)

    async def set_permission_mode(self, user_id: str, chat_id: str, mode: str):
        """Set permission mode for a specific chat"""
        chat_data = await self._ensure_chat_data(user_id, chat_id)
        chat_data["current"]["permission_mode"] = mode
        await self._save_chat(user_id, chat_id)

    async def resume_session(self, user_id: str, chat_id: str, index_or_id: str) -> tuple[str | None, str]:
        """按序号（1-based）或 session_id 恢复 session，返回 (session_id, old_title)"""
        user_id = self._effective_uid(user_id, chat_id)
        if user_id not in self._data:
            return None, ""

        chat_key = self._normalize_chat_key(user_id, chat_id)
        if chat_key not in self._data[user_id]:
            return None, ""

        chat_data = await self._ensure_chat_data(user_id, chat_id)
        history = chat_data.get("history", [])

        try:
            idx = int(index_or_id) - 1
            if 0 <= idx < len(history):
                session_id = history[idx]["session_id"]
            else:
                return None, ""
        except ValueError:
            session_id = index_or_id

        # 归档 outgoing session（如果有且不是同一个）
        cur = chat_data["current"]
        old_id = cur.get("session_id")
        old_title = ""
        if old_id and old_id != session_id:
            chat_data["history"] = [h for h in chat_data["history"] if h["session_id"] != old_id]
            chat_data["history"].append(
                {
                    "session_id": old_id,
                    "runner": cur.get("runner", self._default_runner),
                    "started_at": cur.get("started_at", ""),
                    "preview": cur.get("preview", ""),
                }
            )
            chat_data["history"] = chat_data["history"][-20:]
            # 获取摘要：优先缓存，否则生成
            summaries = self._data[user_id].get("summaries", {})
            old_title = summaries.get(old_id, "")
            if not old_title:
                spawn(self._bg_generate_summary(user_id, old_id), name="session-summary")

        # 从 history 中找回原始 preview 和 started_at
        original_preview = ""
        original_started = ""
        for h in chat_data["history"]:
            if h["session_id"] == session_id:
                original_preview = h.get("preview", "")
                original_started = h.get("started_at", "")
                break
        for h in chat_data["history"]:
            if h["session_id"] == session_id:
                runner = h.get("runner")
                if runner and runner != cur.get("runner", self._default_runner):
                    return None, ""
                break
        cur["session_id"] = session_id
        cur["preview"] = original_preview
        cur["started_at"] = original_started or datetime.now().isoformat()
        await self._save_chat(user_id, chat_id)
        return session_id, old_title

    async def list_sessions(self, user_id: str, chat_id: str) -> list:
        """List all sessions for a specific chat"""
        user_id = self._effective_uid(user_id, chat_id)
        if user_id not in self._data:
            return []

        chat_key = self._normalize_chat_key(user_id, chat_id)
        if chat_key not in self._data[user_id]:
            return []

        return list(reversed((await self._ensure_chat_data(user_id, chat_id)).get("history", [])))

    def list_workspaces(self, user_id: str) -> dict[str, str]:
        """List saved workspaces for a user"""
        return dict(sorted(self._user(user_id).get("workspaces", {}).items()))

    async def save_workspace(self, user_id: str, name: str, cwd: str):
        """Save or update a named workspace for a user"""
        user = self._user(user_id)
        user.setdefault("workspaces", {})[name] = cwd
        await self._save_async()

    async def delete_workspace(self, user_id: str, name: str) -> bool:
        """Delete a named workspace and clear active bindings that reference it"""
        user = self._user(user_id)
        workspaces = user.setdefault("workspaces", {})
        if name not in workspaces:
            return False

        del workspaces[name]
        for chat_data in user.values():
            if not isinstance(chat_data, dict) or "current" not in chat_data:
                continue
            if chat_data["current"].get("workspace") == name:
                chat_data["current"]["workspace"] = ""
        await self._save_async()
        return True

    async def bind_workspace(self, user_id: str, chat_id: str, name: str) -> str | None:
        """Bind a saved workspace to the current chat"""
        path = self._user(user_id).get("workspaces", {}).get(name)
        if not path:
            return None
        await self.set_cwd(user_id, chat_id, path, workspace_name=name)
        return path

    async def handover_session(
        self, user_id: str, chat_id: str, session_id: str, cwd: str = "", model: str = ""
    ) -> dict:
        """CLI handover: 将指定 session_id 设为当前会话。
        返回 {"old_session_id", "old_summary"} 供通知使用。"""
        user_id = self._effective_uid(user_id, chat_id)
        chat_data = await self._ensure_chat_data(user_id, chat_id)
        cur = chat_data["current"]
        old_sid = cur.get("session_id")
        old_summary = ""

        if old_sid and old_sid != session_id:
            # 归档当前会话
            chat_data["history"] = [h for h in chat_data["history"] if h["session_id"] != old_sid]
            chat_data["history"].append(
                {
                    "session_id": old_sid,
                    "runner": cur.get("runner", self._default_runner),
                    "started_at": cur.get("started_at", ""),
                    "preview": cur.get("preview", ""),
                }
            )
            chat_data["history"] = chat_data["history"][-20:]
            summaries = self._data[user_id].get("summaries", {})
            old_summary = summaries.get(old_sid, "")
            if not old_summary:
                spawn(self._bg_generate_summary(user_id, old_sid), name="session-summary")

        cur["session_id"] = session_id
        cur["started_at"] = datetime.now().isoformat()
        if cwd:
            cur["cwd"] = cwd
        if model:
            cur["model_override"] = model
        # preview 留空，等飞书第一条消息时再更新
        cur["preview"] = ""
        await self._save_chat(user_id, chat_id)
        return {"old_session_id": old_sid or "", "old_summary": old_summary}

    def find_primary_user(self) -> str | None:
        """找到主用户（第一个有 private chat 的真实用户）。

        Lark 的 open_id 是 `ou_` 前缀，Telegram 的 user id 是纯数字 —— 两种都要认，
        否则 telegram profile 上 dispatch_task / schedule_wake 的"归属人兜底"永远为空。
        `ou_` 优先，保持 Lark 侧行为不变。"""
        for uid in self._data:
            if uid.startswith("ou_") and "private" in self._data[uid]:
                return uid
        for uid in self._data:
            if uid.isdigit() and "private" in self._data[uid]:
                return uid
        return None

    async def get_last_seen(self, user_id: str, chat_id: str) -> str:
        """获取话题群最后处理过的 message_id"""
        cur = await self.get_current_raw(user_id, chat_id)
        return cur.get("last_seen_message_id", "") or ""

    async def set_last_seen(self, user_id: str, chat_id: str, message_id: str):
        """更新话题群最后处理过的 message_id"""
        chat_data = await self._ensure_chat_data(user_id, chat_id)
        chat_data["current"]["last_seen_message_id"] = message_id
        self._touch_thread(chat_data)
        await self._save_chat(user_id, chat_id)

    async def get_current_raw(self, user_id: str, chat_id: str | None = None) -> dict:
        """Get raw current session data for a specific chat"""
        if chat_id is None:
            chat_id = user_id

        return (await self._ensure_chat_data(user_id, chat_id))["current"]

    def peek_thread_sessions(self, chat_id: str) -> list[dict]:
        """只读：这个 bot 在某话题（"oc_xxx:omt_yyy"）里跑过的会话，当前那个在最前。

        给别的 bot 用（peer_transcripts）：同一话题里另一个 bot 接手时，要知道这里之前
        谁干过活、会话 id 是多少。**绝不建数据**（不走 _ensure_chat_data），没跑过就是 []。
        返回副本；current 条目带 is_current=True，history 只有 session_id/runner/started_at/preview。
        """
        if not chat_id or ":" not in chat_id:
            return []
        out: list[dict] = []
        seen: set = set()
        # 共享话题桶优先；关了共享（THREAD_SHARED_SESSION=0）时话题数据在各发送人桶里
        buckets = [self._data.get(SHARED_THREAD_UID)] + [v for k, v in self._data.items() if k != SHARED_THREAD_UID]
        for bucket in buckets:
            chat = bucket.get(chat_id) if isinstance(bucket, dict) else None
            if not isinstance(chat, dict):
                continue
            entries = [(chat.get("current"), True)] + [(h, False) for h in reversed(chat.get("history") or [])]
            for entry, is_current in entries:
                sid = entry.get("session_id") if isinstance(entry, dict) else None
                if not sid or sid in seen:
                    continue
                seen.add(sid)
                out.append({**entry, "is_current": is_current})
        return out

    async def get_peer_seen(self, user_id: str, chat_id: str) -> dict:
        """本会话已经转交过的「别的 bot 的过程记录」：{peer_key: 当时的源文件 mtime}。"""
        cur = await self.get_current_raw(user_id, chat_id)
        seen = cur.get("peer_seen")
        return dict(seen) if isinstance(seen, dict) else {}

    async def set_peer_seen(self, user_id: str, chat_id: str, seen: dict) -> None:
        """记在 current 里：/new 换会话时 current 整个换掉，新会话会重新拿到全部记录。"""
        chat_data = await self._ensure_chat_data(user_id, chat_id)
        chat_data["current"]["peer_seen"] = dict(seen)
        await self._save_chat(user_id, chat_id)
