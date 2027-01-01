"""codex（ChatGPT 登录）多账号切换：save / use / list / remove + 设备码登录加号 + 撞墙自动切。

和 agy 那套（`agy_account_switcher.py`）同一个思路，底层是 codex 的文件凭证：

凭证真源
========
``$CODEX_HOME/auth.json``（默认 ``~/.codex/auth.json``，0600）::

    {"auth_mode": "chatgpt", "OPENAI_API_KEY": null,
     "tokens": {"id_token", "access_token", "refresh_token", "account_id", ...},
     "last_refresh": "..."}

email / 套餐在 id_token（JWT）payload 里：``email``、
``["https://api.openai.com/auth"]["chatgpt_plan_type"]``。

本机所有 codex bot（LARKGPT / FSCODEX / SSCODEX）共用这一份 ``~/.codex``，所以切号对它们
**一起生效**。cc-lark 的 codex 每轮新起一个 ``codex app-server``，两轮之间换 auth.json
下一轮就用新号；正在跑的那一轮还是旧 token。

快照
====
``~/.codex/accounts/<name>.json``（目录 0700、文件 0600），内容 = auth.json 原样 +
``_meta``（email / plan / saved_at）。codex 会自己 refresh token 写回 auth.json，所以
``use`` 先把**当前** auth.json 回收进它自己的快照，再原子写入目标（临时文件 + rename），
写完读回校验 account_id + email。

⚠️ 任何地方都不打印 / 不记日志 / 不发 Lark 带出 token。对外只给打码后的 email。

CLI::

    python3 codex_account_switcher.py list
    python3 codex_account_switcher.py save [name] [--force]
    python3 codex_account_switcher.py use <name>
    python3 codex_account_switcher.py current
    python3 codex_account_switcher.py remove <name>
    python3 codex_account_switcher.py usage [name]     # 实时查额度（wham/usage）
"""

from __future__ import annotations

import base64
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime

from codex_cli import resolve_codex_bin

_SCHEMA_VERSION = 1
_VALID_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_AUTH_CLAIMS = "https://api.openai.com/auth"

USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
_USAGE_TIMEOUT = 8.0

SHARED_NOTE = "本机所有 codex bot（GPT / codex）共用这一份登录，切号对它们一起生效"


# ── 路径（每次现算，尊重 CODEX_HOME）────────────────────────────


def codex_home() -> str:
    return os.path.expanduser(os.getenv("CODEX_HOME") or "~/.codex")


def auth_path() -> str:
    return os.path.join(codex_home(), "auth.json")


def accounts_dir() -> str:
    return os.path.join(codex_home(), "accounts")


def _login_root() -> str:
    # 临时 CODEX_HOME 放这里（不放 /tmp：codex 会抱怨，且 /tmp 别人可能看得到）
    return os.path.join(accounts_dir(), ".login")


def _state_path() -> str:
    return os.path.join(accounts_dir(), ".auto_switch_state.json")


def _ensure_private_dir(path: str) -> None:
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)


@contextmanager
def _lock(timeout: float = 15.0):
    """串行化本模块自己的读改写（手动切 / 自动切 / 登录入库可能并发）。"""
    _ensure_private_dir(accounts_dir())
    path = os.path.join(accounts_dir(), ".lock")
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("codex 账号锁被占用，稍后再试") from None
                time.sleep(0.1)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


# ── blob 解析 ───────────────────────────────────────────────────


def _jwt_claims(token: str) -> dict:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return {}
    return claims if isinstance(claims, dict) else {}


def _tokens(blob: dict | None) -> dict:
    t = (blob or {}).get("tokens") if isinstance(blob, dict) else None
    return t if isinstance(t, dict) else {}


def _strip_meta(blob: dict) -> dict:
    return {k: v for k, v in blob.items() if k != "_meta"}


def blob_email(blob: dict | None) -> str:
    if not blob:
        return ""
    claims = _jwt_claims(_tokens(blob).get("id_token") or "")
    meta = blob.get("_meta") or {}
    return str(claims.get("email") or meta.get("email") or "")


def blob_plan(blob: dict | None) -> str:
    if not blob:
        return ""
    claims = _jwt_claims(_tokens(blob).get("id_token") or "")
    auth = claims.get(_AUTH_CLAIMS) or {}
    meta = blob.get("_meta") or {}
    plan = auth.get("chatgpt_plan_type") if isinstance(auth, dict) else None
    return str(plan or meta.get("plan") or "")


def blob_account_id(blob: dict | None) -> str:
    return str(_tokens(blob).get("account_id") or "")


def blob_identity(blob: dict | None) -> tuple[str, str]:
    """(account_id, email)。ChatGPT Team 下多人同 account_id，所以要连 email 一起认。"""
    return (blob_account_id(blob), blob_email(blob).lower())


def blob_access_exp(blob: dict | None) -> int | None:
    exp = _jwt_claims(_tokens(blob).get("access_token") or "").get("exp")
    try:
        return int(exp) if exp else None
    except (TypeError, ValueError):
        return None


def is_chatgpt_blob(blob: dict | None) -> bool:
    t = _tokens(blob)
    return bool(t.get("refresh_token") and t.get("account_id"))


def mask_email(email: str) -> str:
    """cactrinh383@gmail.com → ca*******3@gmail.com。给 Lark 看的一律走这个。"""
    if not email or "@" not in email:
        return email or "?"
    local, domain = email.split("@", 1)
    if len(local) <= 3:
        masked = local[:1] + "*" * max(1, len(local) - 1)
    else:
        masked = local[:2] + "*" * (len(local) - 3) + local[-1]
    return f"{masked}@{domain}"


# ── auth.json 读写 ──────────────────────────────────────────────


def _read_json(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    return d if isinstance(d, dict) else None


def _atomic_write_json(path: str, data: dict) -> None:
    """临时文件（0600）+ fsync + rename，目标权限保持 0600。"""
    directory = os.path.dirname(path) or "."
    tmp = os.path.join(directory, f".{os.path.basename(path)}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def current_blob() -> dict | None:
    return _read_json(auth_path())


def current_email() -> str:
    return blob_email(current_blob())


# ── 快照 ────────────────────────────────────────────────────────


def _validate_name(name: str) -> str | None:
    if not name:
        return "name required"
    if not _VALID_NAME_RE.match(name) or name.startswith("."):
        return "名字只能是 [A-Za-z0-9._-]，不能以 . 开头"
    return None


def _account_path(name: str) -> str:
    return os.path.join(accounts_dir(), f"{name}.json")


def list_account_files() -> list[str]:
    try:
        return sorted(f[:-5] for f in os.listdir(accounts_dir()) if f.endswith(".json") and not f.startswith("."))
    except OSError:
        return []


def load_account(name: str) -> dict | None:
    if _validate_name(name):
        return None
    return _read_json(_account_path(name))


def _find_snapshot(blob: dict | None) -> str | None:
    """哪个快照是这个号：account_id + email 都对上。"""
    acc, mail = blob_identity(blob)
    if not acc:
        return None
    for n in list_account_files():
        snap = load_account(n)
        if snap and blob_identity(snap) == (acc, mail):
            return n
    return None


def current_account_name() -> str | None:
    return _find_snapshot(current_blob())


def _default_name_from_email(email: str) -> str:
    local = (email or "").split("@")[0]
    name = re.sub(r"[^A-Za-z0-9._-]", "-", local).strip("-._")
    return name[:48] or "codex"


def _write_snapshot(name: str, blob: dict) -> None:
    _ensure_private_dir(accounts_dir())
    payload = _strip_meta(blob)
    payload["_meta"] = {
        "schema_version": _SCHEMA_VERSION,
        "saved_at": int(time.time()),
        "email": blob_email(blob),
        "plan": blob_plan(blob),
    }
    _atomic_write_json(_account_path(name), payload)


def _save_blob_as(blob: dict, name: str | None, *, overwrite: bool, guard_email: bool) -> tuple[bool, str]:
    """不加锁的内部版本（调用方持锁）。"""
    if not is_chatgpt_blob(blob):
        return False, "凭证里没有 ChatGPT 登录态（refresh_token / account_id），可能是 API key 模式，不用切号"
    email = blob_email(blob)
    name = (name or "").strip() or _find_snapshot(blob) or _default_name_from_email(email)
    err = _validate_name(name)
    if err:
        return False, err
    existing = load_account(name)
    if existing is not None:
        if not overwrite:
            return False, f"`{name}` 已存在"
        if guard_email and blob_identity(existing) != blob_identity(blob):
            return False, (
                f"拒绝覆盖：`{name}` 存的是 {mask_email(blob_email(existing))}，"
                f"当前是 {mask_email(email)} —— 换个名字存，或加 --force"
            )
    try:
        _write_snapshot(name, blob)
    except OSError as e:
        return False, f"写快照失败：{type(e).__name__}"
    return True, name


def save_current_account(
    name: str | None = None, *, overwrite: bool = True, guard_email: bool = True
) -> tuple[bool, str]:
    """把当前 auth.json 存成快照。name 省略：已有同号快照就用它，否则取 email 用户名。"""
    cur = current_blob()
    if not cur:
        return False, f"{auth_path()} 不存在（先 `codex login`）"
    with _lock():
        ok, info = _save_blob_as(cur, name, overwrite=overwrite, guard_email=guard_email)
    if not ok:
        return False, info
    return True, f"saved `{info}` — {mask_email(blob_email(cur))}"


def _resync_locked() -> tuple[str, str | None]:
    cur = current_blob()
    if not cur or not is_chatgpt_blob(cur):
        return ("noop", None)
    name = _find_snapshot(cur)
    if not name:
        return ("noop", None)
    snap = load_account(name) or {}
    if json.dumps(_strip_meta(snap), sort_keys=True) == json.dumps(_strip_meta(cur), sort_keys=True):
        return ("noop", name)
    try:
        _write_snapshot(name, cur)
    except OSError as e:
        return ("skip", f"{type(e).__name__}")
    return ("resynced", name)


def resync_current() -> tuple[str, str | None]:
    """把当前 auth.json 回收进它对应的快照（捕获 codex 自己刷的新 token）。不抛。"""
    try:
        with _lock():
            return _resync_locked()
    except Exception as e:  # pragma: no cover - 纯保险
        return ("error", type(e).__name__)


def _use_locked(name: str) -> tuple[bool, str]:
    snap = load_account(name)
    if not snap:
        avail = "、".join(f"`{n}`" for n in list_account_files()) or "（无）"
        return False, f"没有已保存的 codex 账号 `{name}`；已有：{avail}"
    if not is_chatgpt_blob(snap):
        return False, f"`{name}` 快照里没有 refresh_token / account_id，无法使用"

    cur = current_blob()
    if cur and blob_identity(cur) == blob_identity(snap):
        _resync_locked()
        return True, f"already using `{name}`（{mask_email(blob_email(snap))}）"

    resync_state, resync_info = _resync_locked()
    if cur and is_chatgpt_blob(cur) and resync_state == "noop" and resync_info is None:
        # 当前号还没存过：先自动存一份，免得切走就找不回来
        ok, info = _save_blob_as(cur, None, overwrite=False, guard_email=True)
        if not ok:
            stamp = datetime.now().strftime("%m%d%H%M")
            ok, info = _save_blob_as(cur, f"unsaved-{stamp}", overwrite=False, guard_email=True)
        if not ok:
            return False, f"当前号还没保存、自动保存也失败了（{info}），先 `/switch save` 再切"
        resync_state, resync_info = ("autosaved", info)

    target = auth_path()
    try:
        _atomic_write_json(target, _strip_meta(snap))
    except OSError as e:
        return False, f"写 auth.json 失败：{type(e).__name__}"

    back = _read_json(target)
    if blob_identity(back) != blob_identity(snap):
        return False, "写完读回不一致——auth.json 可能刚被正在跑的 codex 覆盖了，稍后再切一次"

    extra = ""
    if resync_state == "skip":
        extra = f"（⚠️ 旧号快照没回收成：{resync_info}）"
    elif resync_state == "autosaved":
        extra = f"（原来的号没存过，已自动存成 `{resync_info}`）"
    return True, f"switched to `{name}` — {mask_email(blob_email(snap))}{extra}"


def use_account(name: str) -> tuple[bool, str]:
    """切到已保存的 codex 账号：回收当前 → 原子写 auth.json → 读回校验。"""
    err = _validate_name(name)
    if err:
        return False, err
    try:
        with _lock():
            return _use_locked(name)
    except TimeoutError as e:
        return False, str(e)


def remove_account(name: str) -> tuple[bool, str]:
    err = _validate_name(name)
    if err:
        return False, err
    with _lock():
        target = _account_path(name)
        if not os.path.exists(target):
            return False, f"没有已保存的 codex 账号 `{name}`"
        if name == current_account_name():
            return False, f"`{name}` 是正在用的号，先切到别的号再删"
        try:
            os.remove(target)
        except OSError as e:
            return False, f"删除失败：{type(e).__name__}"
    return True, f"removed `{name}`"


# ── 额度（wham/usage，只读）────────────────────────────────────


def fetch_usage(blob: dict | None, timeout: float = _USAGE_TIMEOUT) -> dict:
    """查一个号的实时额度/套餐。返回 {ok, plan, used, reset_at, window_secs,
    limit_reached, secondary_used, secondary_reset_at, reset_credits, error}。

    error 只写 HTTP 状态 / 异常类型，绝不带 token。
    """
    t = _tokens(blob)
    access, acc = t.get("access_token") or "", t.get("account_id") or ""
    if not access or not acc:
        return {"ok": False, "error": "快照里没有 access_token"}
    req = urllib.request.Request(
        USAGE_URL,
        headers={
            "Authorization": f"Bearer {access}",
            "chatgpt-account-id": acc,
            "User-Agent": "codex_cli_rs",
            "originator": "codex_cli_rs",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return {"ok": False, "error": "token 已过期（切过去后 codex 会自己续）", "expired": True}
        return {"ok": False, "error": f"HTTP {e.code}"}
    except Exception as e:
        return {"ok": False, "error": type(e).__name__}
    if not isinstance(data, dict):
        return {"ok": False, "error": "响应格式不对"}
    rl = data.get("rate_limit") or {}
    pw = rl.get("primary_window") or {}
    sw = rl.get("secondary_window") or {}
    credits = data.get("rate_limit_reset_credits") or {}

    def _num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    return {
        "ok": True,
        "plan": str(data.get("plan_type") or ""),
        "used": _num(pw.get("used_percent")),
        "reset_at": int(pw["reset_at"]) if pw.get("reset_at") else None,
        "window_secs": int(pw["limit_window_seconds"]) if pw.get("limit_window_seconds") else None,
        "secondary_used": _num(sw.get("used_percent")) if sw else None,
        "secondary_reset_at": int(sw["reset_at"]) if sw and sw.get("reset_at") else None,
        "limit_reached": bool(rl.get("limit_reached")) or rl.get("allowed") is False,
        "reset_credits": credits.get("available_count"),
    }


def _usage_for(name: str, active_blob: dict | None, active_name: str | None) -> dict:
    # 正在用的号拿 auth.json 里的（codex 刚刷过，最新）；其他号用快照
    blob = active_blob if (name == active_name and active_blob) else load_account(name)
    return fetch_usage(blob)


def list_accounts_summary(with_usage: bool = False) -> list[dict]:
    active_blob = current_blob()
    active = _find_snapshot(active_blob)
    names = list_account_files()
    usages: dict[str, dict] = {}
    if with_usage and names:
        with ThreadPoolExecutor(max_workers=min(6, len(names))) as ex:
            futs = {n: ex.submit(_usage_for, n, active_blob, active) for n in names}
            for n, f in futs.items():
                try:
                    usages[n] = f.result()
                except Exception as e:
                    usages[n] = {"ok": False, "error": type(e).__name__}
    out = []
    for n in names:
        snap = load_account(n) or {}
        meta = snap.get("_meta") or {}
        out.append(
            {
                "name": n,
                "active": n == active,
                "email": blob_email(snap),
                "plan": blob_plan(snap),
                "saved_at": meta.get("saved_at"),
                "usage": usages.get(n),
            }
        )
    return out


def _fmt_reset(ts: int | None) -> str:
    if not ts:
        return "?"
    dt = datetime.fromtimestamp(ts)
    diff = ts - time.time()
    if diff <= 0:
        return f"{dt.strftime('%m/%d %H:%M')}（已重置）"
    days, hours = int(diff // 86400), int(diff % 86400 // 3600)
    rel = f"{days}天{hours}h 后" if days else f"{hours}h{int(diff % 3600 // 60)}m 后"
    return f"{dt.strftime('%m/%d %H:%M')}（{rel}）"


def format_usage_brief(u: dict | None) -> str:
    if not u:
        return "额度未查"
    if not u.get("ok"):
        return f"额度查不到：{u.get('error') or '?'}"
    parts = []
    if u.get("plan"):
        parts.append(u["plan"])
    if u.get("used") is not None:
        win = u.get("window_secs") or 0
        label = "7天" if win >= 6 * 86400 else (f"{win // 3600}h" if win else "")
        parts.append(f"{label} {u['used']:.0f}%".strip())
    if u.get("secondary_used") is not None:
        parts.append(f"次窗口 {u['secondary_used']:.0f}%")
    if u.get("limit_reached"):
        parts.append("⛔ 已撞墙")
    if u.get("reset_at"):
        parts.append(f"重置 {_fmt_reset(u['reset_at'])}")
    return " · ".join(parts) or "?"


def render_accounts_text(with_usage: bool = True) -> str:
    rows = list_accounts_summary(with_usage=with_usage)
    cur = current_blob()
    lines = ["👤 **codex（ChatGPT）账号**", f"_{SHARED_NOTE}_", ""]
    if cur and is_chatgpt_blob(cur):
        name = _find_snapshot(cur)
        tag = f"`{name}`" if name else "`未保存`"
        lines.append(f"当前：{mask_email(blob_email(cur))} → {tag}")
        if not name and with_usage:
            lines.append(f"  {format_usage_brief(fetch_usage(cur))}")
    elif cur:
        lines.append("当前：auth.json 不是 ChatGPT 登录（API key 模式），不用切号")
    else:
        lines.append("当前：没有登录（auth.json 不存在）")
    lines.append("")
    if not rows:
        lines.append("还没有保存任何账号 —— 发 `/switch save` 把当前号存下来，`/switch add` 用手机登一个新号。")
        return "\n".join(lines)
    lines.append("已保存：")
    for r in rows:
        mark = "● " if r["active"] else "○ "
        lines.append(f"{mark}`{r['name']}` — {mask_email(r['email'])}")
        if with_usage:
            lines.append(f"  {format_usage_brief(r.get('usage'))}")
    lines.append("")
    auto = "✅ 已开" if switch_on_limit_enabled() else "⏸ 已关（`.env` 的 `CODEX_ACCOUNT_SWITCH_ON_LIMIT=0`）"
    lines.append(f"撞墙自动切换：{auto}")
    lines.append(
        "`/switch <名字>` 切换 · `/switch save [名字]` 存当前号 · `/switch add` 加新号 · `/switch remove <名字>` 删快照"
    )
    return "\n".join(lines)


# ── 撞墙自动切换 ────────────────────────────────────────────────

LIMIT_MARKERS = (
    "hit your usage limit",
    "usage limit reached",
    "usagelimitexceeded",
    "usage_limit_reached",
    "usage_limit_exceeded",
)


def is_usage_limit_error(text: str) -> bool:
    low = (text or "").lower()
    return any(m in low for m in LIMIT_MARKERS)


def switch_on_limit_enabled() -> bool:
    raw = (os.getenv("CODEX_ACCOUNT_SWITCH_ON_LIMIT") or "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _walled_cooldown_sec() -> int:
    try:
        return max(60, int(os.getenv("CODEX_ACCOUNT_SWITCH_COOLDOWN_SEC") or 3 * 3600))
    except ValueError:
        return 3 * 3600


def _load_state() -> dict:
    return _read_json(_state_path()) or {}


def _mark_walled(state: dict, name: str, reset_at: int | None) -> None:
    now = time.time()
    until = reset_at if reset_at and reset_at > now else now + _walled_cooldown_sec()
    walled = state.setdefault("walled", {})
    walled[name] = int(until)
    for k, v in list(walled.items()):
        if v < now:
            walled.pop(k, None)


def spare_accounts() -> list[str]:
    """撞墙时还能切过去的已存号：不是当前这个、也不在「最近撞过墙」的冷却里。

    只读本地文件、不查各号额度（那要走网络）；自动切换关着 / 出错都算没有。
    """
    if not switch_on_limit_enabled():
        return []
    try:
        active = current_account_name()
        now = time.time()
        walled = _load_state().get("walled") or {}
        return [n for n in list_account_files() if n != active and not walled.get(n, 0) > now]
    except Exception:
        return []


def emergency_switch_on_limit(run_account: str = "", exclude: tuple = ()) -> dict:
    """codex 撞周额度墙：挑一个额度没满的已存号切过去。

    run_account = 撞墙那轮实际用的号（快照名；runner 开跑时记下的），exclude = 本轮
    已经撞过墙的号。返回 {switched, from, reason, kept}；切不了 switched=None。
    """
    if not switch_on_limit_enabled():
        return {"switched": None, "reason": "CODEX_ACCOUNT_SWITCH_ON_LIMIT=0"}
    try:
        with _lock():
            cur = current_blob()
            active = _find_snapshot(cur)
            names = list_account_files()
            if len(names) < 2:
                return {"switched": None, "from": active, "reason": "只有一个已存账号"}
            state = _load_state()
            walled_src = run_account or active or ""
            if walled_src:
                _mark_walled(state, walled_src, None)
            # 别的任务 / 手动已经切走了：池子里现在的号不是撞墙那个，直接续跑
            if run_account and active and active != run_account and active not in exclude:
                _atomic_write_json(_state_path(), state)
                return {"switched": active, "from": run_account, "kept": True, "reason": "已经是别的号了"}
            now = time.time()
            walled = state.get("walled") or {}
            skip = set(exclude) | {walled_src} | {n for n, until in walled.items() if until > now}
            candidates = [n for n in names if n not in skip]
            if not candidates:
                _atomic_write_json(_state_path(), state)
                return {"switched": None, "from": walled_src, "reason": "其他号都在冷却（最近撞过墙）"}
            with ThreadPoolExecutor(max_workers=min(6, len(candidates))) as ex:
                usages = dict(zip(candidates, ex.map(lambda n: fetch_usage(load_account(n)), candidates), strict=True))
            known = sorted(
                (
                    n
                    for n in candidates
                    if usages[n].get("ok") and not usages[n].get("limit_reached") and (usages[n].get("used") or 0) < 100
                ),
                key=lambda n: usages[n].get("used") or 0,
            )
            for n in candidates:
                u = usages[n]
                if u.get("ok") and (u.get("limit_reached") or (u.get("used") or 0) >= 100):
                    _mark_walled(state, n, u.get("reset_at"))
            # 额度查不到（多半 access_token 过期，切过去 codex 会自己续）放最后兜底
            unknown = [n for n in candidates if not usages[n].get("ok")]
            order = known + unknown
            if not order:
                _atomic_write_json(_state_path(), state)
                return {"switched": None, "from": walled_src, "reason": "其他号的额度也满了"}
            target = order[0]
            ok, detail = _use_locked(target)
            if not ok:
                _atomic_write_json(_state_path(), state)
                return {"switched": None, "from": walled_src, "reason": detail}
            state["last_switch"] = {"from": walled_src, "to": target, "at": int(now)}
            _atomic_write_json(_state_path(), state)
            u = usages[target]
            reason = (
                f"{target} 已用 {u['used']:.0f}%"
                if u.get("ok") and u.get("used") is not None
                else f"{target} 额度未知，先试"
            )
            return {"switched": target, "from": walled_src, "kept": False, "reason": reason}
    except TimeoutError as e:
        return {"switched": None, "reason": str(e)}
    except Exception as e:
        return {"switched": None, "reason": f"{type(e).__name__}"}


# ── 设备码登录（加新号，不动当前 auth.json）───────────────────

LOGIN_TTL_SEC = 15 * 60  # codex 的设备码 15 分钟过期
_LOGIN_START_TIMEOUT = 40.0
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_URL_RE = re.compile(r"https://\S+")
_CODE_RE = re.compile(r"\b([A-Z0-9]{4,}-[A-Z0-9]{4,})\b")


class LoginSession:
    def __init__(self, login_id: str, home: str, requested_name: str, user_id: str):
        self.id = login_id
        self.home = home
        self.requested_name = requested_name
        self.user_id = user_id
        self.started = time.time()
        self.proc: subprocess.Popen | None = None
        self.url = ""
        self.code = ""
        self.state = "starting"  # starting / waiting / saved / failed / expired / cancelled
        self.result = ""
        self.saved_name = ""
        self._ready = threading.Event()
        self._out: list[str] = []

    @property
    def expires_at(self) -> float:
        return self.started + LOGIN_TTL_SEC

    def public(self) -> dict:
        return {
            "id": self.id,
            "state": self.state,
            "url": self.url,
            "code": self.code,
            "expires_at": self.expires_at,
            "result": self.result,
            "saved_name": self.saved_name,
            "user_id": self.user_id,
        }


_LOGINS: dict[str, LoginSession] = {}
_LOGINS_LOCK = threading.Lock()


def _codex_bin() -> str:
    return resolve_codex_bin(os.getenv("CODEX_BIN", "").strip() or None)


def _cleanup_stale_login_dirs() -> None:
    root = _login_root()
    try:
        entries = os.listdir(root)
    except OSError:
        return
    live = {s.id for s in _LOGINS.values() if s.state in ("starting", "waiting")}
    for e in entries:
        p = os.path.join(root, e)
        try:
            if e not in live and time.time() - os.path.getmtime(p) > LOGIN_TTL_SEC + 300:
                shutil.rmtree(p, ignore_errors=True)
        except OSError:
            pass


def _kill(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (OSError, ProcessLookupError):
        pass
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (OSError, ProcessLookupError):
            pass


def _finish_login(sess: LoginSession) -> None:
    """登录进程退出后：把临时 CODEX_HOME 里的 auth.json 存成快照，然后删掉临时目录。"""
    rc = sess.proc.returncode if sess.proc else None
    blob = _read_json(os.path.join(sess.home, "auth.json"))
    try:
        if sess.state == "cancelled":
            return
        if rc == 0 and blob and is_chatgpt_blob(blob):
            with _lock():
                existing = _find_snapshot(blob)
                name = existing or sess.requested_name or _default_name_from_email(blob_email(blob))
                base, i = name, 2
                while not existing and load_account(name) is not None:
                    name = f"{base}-{i}"
                    i += 1
                ok, info = _save_blob_as(blob, name, overwrite=True, guard_email=True)
            if ok:
                sess.state, sess.saved_name = "saved", info
                plan = blob_plan(blob)
                sess.result = (
                    f"已保存 `{info}` — {mask_email(blob_email(blob))}"
                    + (f"（{plan}）" if plan else "")
                    + ("，覆盖了同号旧快照" if existing else "")
                )
            else:
                sess.state, sess.result = "failed", f"登录成功但保存失败：{info}"
        elif time.time() >= sess.expires_at:
            sess.state, sess.result = "expired", "15 分钟内没完成登录，验证码已过期"
        else:
            tail = _ANSI_RE.sub("", "".join(sess._out[-5:])).strip()[-200:]
            # 输出里不会有 token（登录成功后 codex 只写文件），保险起见再滤一遍长串
            tail = re.sub(r"[A-Za-z0-9_\-\.]{40,}", "…", tail)
            sess.state, sess.result = "failed", f"登录没成功（rc={rc}）{('：' + tail) if tail else ''}"
    finally:
        shutil.rmtree(sess.home, ignore_errors=True)


def start_device_login(
    requested_name: str = "", user_id: str = "", on_done: Callable[[dict], None] | None = None
) -> tuple[bool, dict | str]:
    """起一个 `codex login --device-auth`（临时 CODEX_HOME），返回链接 + 一次性码。

    已有一个还在等的登录就直接复用它（同一组链接+码）。登录完成 / 失败 / 过期后
    on_done(public_dict) 在后台线程里被调用一次。
    """
    requested_name = (requested_name or "").strip()
    if requested_name and _validate_name(requested_name):
        return False, _validate_name(requested_name) or "bad name"
    with _LOGINS_LOCK:
        for s in _LOGINS.values():
            if s.state == "waiting" and time.time() < s.expires_at - 60:
                return True, {**s.public(), "reused": True}
        _cleanup_stale_login_dirs()
        login_id = uuid.uuid4().hex[:10]
        home = os.path.join(_login_root(), login_id)
        _ensure_private_dir(_login_root())
        _ensure_private_dir(home)
        # 强制文件存储，不走系统 keyring（headless 机器上也没有）
        with open(os.path.join(home, "config.toml"), "w", encoding="utf-8") as f:
            f.write('cli_auth_credentials_store = "file"\n')
        sess = LoginSession(login_id, home, requested_name, user_id)
        _LOGINS[login_id] = sess

    env = {**os.environ, "CODEX_HOME": home, "NO_COLOR": "1", "TERM": "dumb"}
    try:
        sess.proc = subprocess.Popen(
            [_codex_bin(), "login", "--device-auth"],
            env=env,
            cwd=home,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
    except OSError as e:
        sess.state, sess.result = "failed", f"起不来 codex：{type(e).__name__}"
        shutil.rmtree(home, ignore_errors=True)
        return False, sess.result

    def _reader():
        assert sess.proc is not None and sess.proc.stdout is not None
        for line in sess.proc.stdout:
            sess._out.append(line)
            if len(sess._out) > 200:
                del sess._out[:100]
            clean = _ANSI_RE.sub("", line)
            if not sess.url:
                m = _URL_RE.search(clean)
                if m:
                    sess.url = m.group(0).rstrip(".,)")
            if sess.url and not sess.code:
                m = _CODE_RE.search(clean)
                if m:
                    sess.code = m.group(1)
            if sess.url and sess.code and not sess._ready.is_set():
                sess.state = "waiting"
                sess._ready.set()

    def _waiter():
        try:
            sess.proc.wait(timeout=max(1.0, sess.expires_at - time.time()))
        except subprocess.TimeoutExpired:
            _kill(sess.proc)
        sess._ready.set()
        if sess.state == "cancelled":
            shutil.rmtree(sess.home, ignore_errors=True)
            return
        try:
            _finish_login(sess)
        except Exception as e:
            sess.state, sess.result = "failed", f"收尾出错：{type(e).__name__}"
        if on_done is not None:
            try:
                on_done(sess.public())
            except Exception:
                pass

    threading.Thread(target=_reader, daemon=True, name=f"codex-login-r-{login_id}").start()
    threading.Thread(target=_waiter, daemon=True, name=f"codex-login-w-{login_id}").start()

    sess._ready.wait(_LOGIN_START_TIMEOUT)
    if sess.state != "waiting":
        if sess.state == "starting":
            sess.state = "failed"
            sess.result = "codex 没给出验证链接（超时）"
            _kill(sess.proc)
        return False, sess.result or "codex 登录没起来"
    return True, sess.public()


def login_status(login_id: str) -> dict | None:
    s = _LOGINS.get(login_id)
    return s.public() if s else None


def cancel_login(login_id: str) -> tuple[bool, str]:
    s = _LOGINS.get(login_id)
    if not s:
        return False, "没有这个登录（可能 bot 重启过）"
    if s.state not in ("starting", "waiting"):
        return False, f"这个登录已经结束了（{s.state}）"
    s.state, s.result = "cancelled", "已取消"
    _kill(s.proc)
    shutil.rmtree(s.home, ignore_errors=True)
    return True, "已取消这次登录"


# ── CLI ─────────────────────────────────────────────────────────


def _cli_main(argv: list[str]) -> int:
    cmd = (argv[0] if argv else "list").lower()
    rest = argv[1:]
    force = "--force" in rest
    rest = [a for a in rest if not a.startswith("--")]
    if cmd in ("list", "ls"):
        print(render_accounts_text(with_usage="--no-usage" not in argv))
        return 0
    if cmd == "current":
        cur = current_blob()
        print(f"{mask_email(blob_email(cur)) if cur else '(none)'}  ->  {current_account_name() or '(unsaved)'}")
        return 0 if cur else 1
    if cmd == "save":
        ok, msg = save_current_account(rest[0] if rest else None, guard_email=not force)
    elif cmd == "use":
        if not rest:
            print("usage: codex_account_switcher.py use <name>")
            return 2
        ok, msg = use_account(rest[0])
    elif cmd in ("remove", "rm"):
        if not rest:
            print("usage: codex_account_switcher.py remove <name>")
            return 2
        ok, msg = remove_account(rest[0])
    elif cmd == "usage":
        blob = load_account(rest[0]) if rest else current_blob()
        if not blob:
            print("❌ 没有这个号")
            return 1
        print(format_usage_brief(fetch_usage(blob)))
        return 0
    else:
        print(__doc__)
        return 2
    print(("✅ " if ok else "❌ ") + msg)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(_cli_main(sys.argv[1:]))
