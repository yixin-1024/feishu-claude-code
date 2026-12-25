"""Codex 额度：实时 RPC → 运行中推送 → 最近任务上报，以及怎么显示。"""

import glob
import json
import os
import select
import subprocess
import threading
import time
from collections.abc import Callable

import quota_format
from codex_cli import resolve_codex_bin


def _fetch_codex_rate_limits(timeout: float = 8.0) -> dict:
    """通过 Codex app-server 读取当前账户的实时额度快照。"""
    proc = None
    try:
        proc = subprocess.Popen(
            [resolve_codex_bin(os.getenv("CODEX_BIN", "").strip() or None), "app-server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        assert proc.stdin is not None and proc.stdout is not None

        def _send(message: dict) -> None:
            proc.stdin.write(json.dumps(message, separators=(",", ":")) + "\n")
            proc.stdin.flush()

        def _read_response(request_id: int, deadline: float) -> dict:
            while time.monotonic() < deadline:
                remaining = max(0.0, deadline - time.monotonic())
                ready, _, _ = select.select([proc.stdout], [], [], remaining)
                if not ready:
                    break
                raw = proc.stdout.readline()
                if not raw:
                    break
                try:
                    message = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if message.get("id") == request_id:
                    return message
            return {}

        deadline = time.monotonic() + timeout
        _send({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "cc-lark", "version": "1"}}})
        initialized = _read_response(1, deadline)
        if not initialized.get("result"):
            return {}
        _send({"method": "initialized", "params": {}})
        _send({"id": 2, "method": "account/rateLimits/read"})
        response = _read_response(2, deadline)
        snapshot = (response.get("result") or {}).get("rateLimits") or {}
        if snapshot:
            snapshot = dict(snapshot)
            snapshot["_source"] = "live"
        return snapshot
    except (OSError, BrokenPipeError, ValueError):
        return {}
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def _read_latest_codex_rate_limits() -> dict:
    """实时 RPC 暂不可用时，读取所有 Codex 任务中最新上报的额度。"""
    root = os.path.expanduser("~/.codex/sessions")
    try:
        paths = glob.glob(os.path.join(root, "*", "*", "*", "*.jsonl"))
        paths.sort(key=os.path.getmtime, reverse=True)
    except OSError:
        return {}
    for path in paths[:30]:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
        except OSError:
            continue
        for raw in reversed(lines):
            try:
                event = json.loads(raw)
            except json.JSONDecodeError:
                continue
            payload = event.get("payload") or {}
            if event.get("type") != "event_msg" or payload.get("type") != "token_count":
                continue
            limits = payload.get("rate_limits") or {}
            if not limits:
                continue
            snapshot = {"_source": "reported"}
            for key in ("primary", "secondary"):
                window = limits.get(key) or {}
                if window.get("used_percent") is not None:
                    snapshot[key] = {
                        "usedPercent": window.get("used_percent"),
                        "windowDurationMins": window.get("window_minutes"),
                        "resetsAt": window.get("resets_at"),
                    }
            if snapshot.keys() - {"_source"}:
                return snapshot
    return {}


# ── 运行中推送（codex app-server 的 account/rateLimits/updated）──────────────
# 每次模型响应后 app-server 都会推一份额度快照。落一份到磁盘给 /usage、/status 当
# 「最近上报」（比翻 session 文件新），再交给登记的回调（codex_quota_watcher 用它当场
# 查重置）。推送很密，按 _OBSERVE_MIN_INTERVAL 节流。
_PUSHED_FILE = os.path.expanduser("~/.feishu-claude/codex_rate_limits_pushed.json")
_OBSERVE_MIN_INTERVAL = 60.0
_on_pushed: Callable[[dict], None] | None = None
_observe_lock = threading.Lock()
_last_observed = 0.0


def on_pushed(callback: Callable[[dict], None]) -> None:
    """登记「收到一份新快照」的回调（只留最后一个）。"""
    global _on_pushed
    _on_pushed = callback


def observe_rate_limits(snapshot: dict) -> bool:
    """处理一份推送来的额度快照。返回 True = 这次真的处理了（没被过滤 / 节流）。"""
    global _last_observed
    if not isinstance(snapshot, dict):
        return False
    # 模型专属的额度（limitId 不是 codex）不进主窗口——和 t3code 的口径一致
    limit_id = snapshot.get("limitId")
    if limit_id and limit_id != "codex":
        return False
    windows = {k: snapshot.get(k) for k in ("primary", "secondary") if isinstance(snapshot.get(k), dict)}
    if not windows:
        return False
    with _observe_lock:
        now = time.monotonic()
        if _last_observed and now - _last_observed < _OBSERVE_MIN_INTERVAL:
            return False
        _last_observed = now
    record = {
        **{
            k: {
                "usedPercent": w.get("usedPercent"),
                "windowDurationMins": w.get("windowDurationMins"),
                "resetsAt": w.get("resetsAt"),
            }
            for k, w in windows.items()
        },
        "_source": "pushed",
        "_at": time.time(),
    }
    try:
        os.makedirs(os.path.dirname(_PUSHED_FILE), exist_ok=True)
        tmp = _PUSHED_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(record, f)
        os.replace(tmp, _PUSHED_FILE)
    except Exception as e:
        print(f"[codex_quota] 写推送快照失败: {e}", flush=True)
    if _on_pushed is not None:
        _on_pushed(record)
    return True


def read_pushed_rate_limits(max_age_sec: float = 6 * 3600) -> dict:
    """最近一次运行中推送的额度快照（太旧就不要）。"""
    try:
        with open(_PUSHED_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    at = float(data.get("_at") or 0)
    if not at or time.time() - at > max_age_sec:
        return {}
    return data


def codex_window_label(minutes) -> str:
    """把窗口时长（分钟）翻成中文标签：7天 / 1天 / 5小时 / …"""
    if minutes and minutes % 10080 == 0:
        return f"{minutes // 10080 * 7}天"
    if minutes and minutes % 1440 == 0:
        return f"{minutes // 1440}天"
    if minutes and minutes % 60 == 0:
        return f"{minutes // 60}小时"
    if minutes:
        return f"{minutes}分钟"
    return "当前窗口"


def _format_codex_window(window: dict) -> str:
    used = window.get("usedPercent")
    if used is None:
        return ""
    label = codex_window_label(window.get("windowDurationMins"))
    return f"{label} {float(used):.1f}%"


def get_codex_rate_limits() -> dict:
    """实时拉 Codex 额度快照；实时 RPC 不可用时回退到最近任务上报。"""
    rate_limits = _fetch_codex_rate_limits()
    if not rate_limits:
        # app-server 传输运行中推送的快照（几分钟内就有一份）比翻 session 文件新
        rate_limits = read_pushed_rate_limits()
        if rate_limits:
            rate_limits = {**rate_limits, "_source": "reported"}
    if not rate_limits:
        rate_limits = _read_latest_codex_rate_limits()
    return rate_limits


def format_codex_rate_line(_session_id: str | None = None) -> str:
    """实时获取 Codex 额度的紧凑一行版（用于 /status）；失败不回退历史快照。"""
    rate_limits = get_codex_rate_limits()
    parts = [part for key in ("primary", "secondary") if (part := _format_codex_window(rate_limits.get(key) or {}))]
    if not parts:
        return "Codex 配额: `实时获取失败，请稍后重试`"
    suffix = "（最近任务上报）" if rate_limits.get("_source") == "reported" else ""
    return f"Codex 配额{suffix}: `{' · '.join(parts)}`"


def codex_usage_bar_lines(rate_limits: dict) -> list[str]:
    """把 codex 各窗口渲染成 cloud（Claude Max）风格的进度条 + 重置倒计时。

    每个有 usedPercent 的窗口生成 3 行：空行 + **X窗口** + 进度条(+重置)。
    """
    lines: list[str] = []
    for key in ("primary", "secondary"):
        window = rate_limits.get(key) or {}
        used = window.get("usedPercent")
        if used is None:
            continue
        label = codex_window_label(window.get("windowDurationMins"))
        lines.append("")
        lines.append(f"**{label}窗口**")
        lines.append(quota_format.fmt_pct_bar(float(used) / 100))
        resets = window.get("resetsAt")
        if resets:
            lines.append(f"重置时间：{quota_format.fmt_codex_reset_ts(resets)}")
    return lines
