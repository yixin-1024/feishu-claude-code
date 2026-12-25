"""agy（Antigravity）额度，以及这个 bot 的 agy 用的是哪份登录。"""

import json
import math
import os
import subprocess
import tempfile
from datetime import datetime

from agy_runner import resolve_agy_bin
from command_handlers import quota_format

# agy 的 /usage 在 print 模式下可用（slash command 默认展开，要禁才用
# --disable-slash-commands），输出是每行 tab 分隔的四段：
#   Gemini Models\tWeekly Limit Remaining\t100%\t2026-09-14T04:41:43Z
# 实测连跑两次百分比不变 → 查额度本身不消耗额度。只有 OAuth 登录才有额度概念，
# API key 模式（modelProvider=gemini）拿不到，此时返回空列表。
_AGY_QUOTA_TIMEOUT = 60


def _agy_iso_to_unix(text: str) -> int | None:
    """agy 的重置时刻是 ISO8601 UTC（...Z）→ unix 秒，好复用 codex 那套渲染。"""
    if not text:
        return None
    try:
        return int(datetime.fromisoformat(text.strip().replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def agy_profile_home(profile) -> str:
    """profile 的 agy 跑在哪个 HOME 下（<PREFIX>_AGY_HOME）；空串 = bot 进程自己的 HOME。"""
    return (getattr(profile, "agy_home", "") or "").strip() if profile is not None else ""


def agy_api_key_provider(profile) -> str:
    """profile 走 API key 时返回 provider 名（如 "gemini"），走 OAuth 返回空串。"""
    return (getattr(profile, "agy_model_provider", "") or "").strip() if profile is not None else ""


def agy_oauth_email(home: str = "") -> str:
    """从 agy 的 OAuth 凭证文件读登录邮箱。

    这是 Linux 的存法（`<HOME>/.gemini/antigravity-cli/antigravity-oauth-token`，
    JSON 里有 `id_token_email`）；macOS 存在 keychain，归 agy_account_switcher 管。
    读不到返回空串。
    """
    path = os.path.join(home or os.path.expanduser("~"), ".gemini", "antigravity-cli", "antigravity-oauth-token")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return ""
    email = data.get("id_token_email") if isinstance(data, dict) else None
    return email.strip() if isinstance(email, str) else ""


def fetch_agy_quota(profile=None) -> list[dict]:
    """实时拉 agy 的订阅额度快照；拿不到就返回空列表（调用方降级提示）。

    传了 profile 就照 runner 的方式起 agy：用它的 agy_bin，HOME 用它的 agy_home。
    这样查到的是这个 bot 自己那个号的额度，不是本机全局登录的那个号。
    """
    home = agy_profile_home(profile)
    env = None
    if home:
        env = os.environ.copy()
        env["HOME"] = home
    try:
        proc = subprocess.run(
            [
                resolve_agy_bin(getattr(profile, "agy_bin", "") or None),
                "--add-dir",
                tempfile.gettempdir(),
                "--print-timeout",
                f"{_AGY_QUOTA_TIMEOUT}s",
                "-p",
                "/usage",
            ],
            capture_output=True,
            text=True,
            timeout=_AGY_QUOTA_TIMEOUT + 15,
            env=env,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    rows: list[dict] = []
    for line in (proc.stdout or "").splitlines():
        parts = [p.strip() for p in line.split("\t")]
        if len(parts) < 3 or not parts[2].endswith("%"):
            continue
        try:
            pct = float(parts[2].rstrip("%"))
        except ValueError:
            continue
        # float() 会接受 "NaN"/"inf"，放过去会渲染成 `nan%` 和错乱的条形
        if not math.isfinite(pct):
            continue
        pct = max(0.0, min(100.0, pct))
        rows.append(
            {
                "group": parts[0],
                "window": parts[1],
                "remaining_pct": pct,
                "resets_at": parts[3] if len(parts) > 3 else "",
            }
        )
    return rows


def agy_usage_bar_lines(rows: list[dict]) -> list[str]:
    """按模型组分节渲染。注意 agy 报的是**剩余**，条形填充即剩余量。"""
    lines: list[str] = []
    for group in dict.fromkeys(r["group"] for r in rows):  # 去重但保留出现顺序
        lines.append("")
        lines.append(f"**{group}**")
        for row in (r for r in rows if r["group"] == group):
            label = row["window"].replace("Limit Remaining", "").strip() or row["window"]
            lines.append(f"{label} 剩余 {quota_format.fmt_pct_bar(row['remaining_pct'] / 100)}")
            ts = _agy_iso_to_unix(row["resets_at"])
            if ts:
                lines.append(f"重置时间：{quota_format.fmt_codex_reset_ts(ts)}")
    return lines
