"""本机的 codex CLI：可执行文件在哪、stderr 里哪些是无害噪音。"""

from __future__ import annotations

import os
import shutil

# Codex 桌面 App 并进 ChatGPT.app 之后，CLI 搬到了 codex-cli/bin 下（0.164 实测）；旧路径留着兼容。
_APP_BUNDLE_BINS = (
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
    "/Applications/Codex.app/Contents/Resources/codex",
)


def resolve_codex_bin(configured: str | None = None) -> str:
    if configured:
        return configured
    found = shutil.which("codex")
    if found:
        return found
    for app_path in _APP_BUNDLE_BINS:
        if os.path.exists(app_path):
            return app_path
    return "codex"


# codex `exec` 往 stderr 打的一批「无害噪音」——它们永远会出现、跟成败无关，绝不能被当成
# 报错冒充真因（真因如「用量耗尽」是走 stdout 的 JSON error 事件报的，见 _consume_exec_event）：
#   - "Reading additional input from stdin..." —— exec 模式的固定横幅；
#   - "codex_models_manager::" —— models 缓存过期告警，codex 会自动重拉自愈；
#   - "Shell cwd was reset to ..." —— 沙箱 cwd 复位提示。
_BENIGN_STDERR_PATTERNS = ("Reading additional input from stdin", "codex_models_manager::", "Shell cwd was reset to")


def clean_stderr(text: str) -> str:
    """剥掉已知无害的 stderr 噪音行，避免它冒充成真正的错误被抛给用户。"""
    lines = [ln for ln in (text or "").splitlines() if ln.strip() and not any(p in ln for p in _BENIGN_STDERR_PATTERNS)]
    return "\n".join(lines).strip()
