"""Claude 会话「聊到多长就自动压缩」的那条线，给卡片当分母用。

CLI 报的 contextWindow 是模型窗口（1M），但它在自动压缩窗口处就会把对话总结掉。
2.1.334 起默认窗口是 400k（12-23 yixin 看到的「359k / 1M (35.9%)」其实马上要压了），
所以卡片拿设置里的压缩窗口当分母，百分比才说明离下一次压缩还有多远。

读法跟 CLI 的优先级走：环境变量 CLAUDE_CODE_AUTO_COMPACT_WINDOW > 用户 settings.json 里
这个模型的 modelSettings > 顶层 autoCompactWindow。项目级 settings 和 managed 不看（本机
没有）。没设、设成 auto、读不出来都原样返回模型窗口。每轮只在结束时读一次，改了设置
下一轮就跟着变，不用重启。
"""

import json
import os
import re
from typing import Optional

ENV_KEY = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
# CLI 不接受更小的值
_MIN_TOKENS = 100_000


def parse_size(raw) -> int:
    """660000 / "660k" / "1M" → token 数；auto、空、小于下限、看不懂的都返回 0。"""
    if isinstance(raw, bool) or raw is None:
        return 0
    if isinstance(raw, (int, float)):
        n = int(raw)
    else:
        m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([km]?)", str(raw).strip().lower())
        if not m:
            return 0
        n = int(float(m.group(1)) * {"": 1, "k": 1_000, "m": 1_000_000}[m.group(2)])
    return n if n >= _MIN_TOKENS else 0


def _model_key(name: str) -> str:
    """claude-opus-5-6[1m] / claude-opus-5-6-20261221 → claude-opus-5-6。"""
    return re.sub(r"-\d{8}$", "", re.sub(r"\[[^\]]*\]$", "", (name or "").strip().lower()))


def configured_size(model: str = "", extra_env: Optional[dict] = None) -> int:
    """设置里写的自动压缩窗口，没设返回 0。extra_env = 这一轮子进程的额外环境变量。"""
    env = {**os.environ, **(extra_env or {})}
    size = parse_size(env.get(ENV_KEY))
    if size:
        return size
    home = (env.get("CLAUDE_CONFIG_DIR") or "").strip() or "~/.claude"
    try:
        with open(os.path.join(os.path.expanduser(home), "settings.json"), encoding="utf-8") as fh:
            settings = json.load(fh)
    except (OSError, ValueError):
        return 0
    if not isinstance(settings, dict):
        return 0
    per_model = settings.get("modelSettings")
    if isinstance(per_model, dict) and model:
        for name, entry in per_model.items():
            if _model_key(name) == _model_key(model) and isinstance(entry, dict) \
                    and "autoCompactWindow" in entry:
                return parse_size(entry["autoCompactWindow"])
    return parse_size(settings.get("autoCompactWindow"))


def effective_window(window: int, model: str = "", extra_env: Optional[dict] = None) -> int:
    """卡片该显示的分母：模型窗口和压缩窗口里小的那个。"""
    size = configured_size(model, extra_env)
    return min(window, size) if size else window
