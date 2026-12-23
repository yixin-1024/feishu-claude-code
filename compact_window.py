"""Claude 会话「聊到多长就自动压缩」的那条线，给卡片当分母用。

CLI 报的 contextWindow 是模型窗口（1M），但它在自动压缩窗口处就会把对话总结掉。
2.1.334 起默认窗口是 400k（12-23 yixin 看到的「359k / 1M (35.9%)」其实马上要压了），
所以卡片拿真正会压的那条线当分母，百分比才说明离下一次压缩还有多远。

压缩窗口 ≠ 压缩线：CLI 会给摘要留 33k，窗口 400k 实际在 367k 压、1M 在 967k 压（官方文档），
窗口 133k 实测在 99k~101k 压（12-23）。本文件对外说的「压缩线」都是真正触发的那个数。

每个 bot 单独设：.env 里 <PROFILE>_COMPACT_AT=100k（压缩线，改了下一轮生效，不用重启），
agent_runner 换算成窗口、用环境变量传给 CLI，盖过 settings.json。没设的走 settings.json。

读法跟 CLI 的优先级走：环境变量 CLAUDE_CODE_AUTO_COMPACT_WINDOW > 用户 settings.json 里
这个模型的 modelSettings > 顶层 autoCompactWindow。项目级 settings 和 managed 不看（本机
没有）。没设、设成 auto、读不出来都原样返回模型窗口。每轮只在结束时读一次，改了设置
下一轮就跟着变，不用重启。
"""

import json
import os
import re
from typing import Optional

from bot_config import _profile_env_prefix

ENV_KEY = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
# CLI 不接受更小的窗口
_MIN_TOKENS = 100_000
# 窗口里留给摘要的部分：压缩线 = 窗口 - RESERVE
RESERVE = 33_000


def parse_size(raw, minimum: int = _MIN_TOKENS) -> int:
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
    return n if n >= minimum else 0


def bot_env(profile_name: str) -> dict:
    """这个 bot 单独设了压缩线的话，返回要塞给 CLI 的环境变量；没设 / 设得不对返回 {}。"""
    key = _profile_env_prefix(profile_name) + "COMPACT_AT"
    line = parse_size(os.getenv(key), _MIN_TOKENS - RESERVE)
    return {ENV_KEY: str(line + RESERVE)} if line else {}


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
    """卡片该显示的分母：设了压缩窗口就是压缩线，没设就是模型窗口。"""
    size = configured_size(model, extra_env)
    return min(window, size) - RESERVE if size else window
