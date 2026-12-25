"""给 agent 子进程用的环境变量：本进程的一份拷贝，去掉只有 bot 自己用得着的密钥。

agent 能跑任意命令，一条 `env` 就会把环境变量整份带进模型上下文。各 bot 的 APP_SECRET 和对外
接口的签名密钥只有 bot 进程自己验事件、换 token 时用，agent 发消息走 lark-cli（自己有登录），
用不着它们。模型的 API key、CC_LARK_CONTROL_TOKEN 照旧保留：后端和运行时 MCP 要用。
"""

from __future__ import annotations

import os
import re

_BOT_SECRET_RE = re.compile(r"(?:^|_)APP_SECRET$|^CC_LARK_API_SECRET_")


def child_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not _BOT_SECRET_RE.search(k)}
