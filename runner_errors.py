"""agent CLI 报错的分类：重试有没有用、是不是会话没了。各后端共用一份口径。"""

# 用量墙 / 限流：重试无益，得等配额恢复。
RATE_LIMIT_PATTERNS = (
    "rate_limit",
    "rate limit",
    "usage limit",
    "session limit",
    "quota exceeded",
    "resource_exhausted",
    "resource has been exhausted",
    "429 too many requests",
    "error 429",
)

# 模型侧 safeguards 拦截（"Fable 5's safeguards flagged this message ...
# change your model"）：同一模型重试 / 续跑必然再被拦，不属于瞬时抖动。
# dispatcher 对它有专项处理：不重试，自动降级模型后 resume 续跑。
_SAFEGUARDS_ERR_PATTERNS = ("safeguards flagged",)


def is_safeguards_error_text(blob: str) -> bool:
    """错误文本是否为模型 safeguards 拦截（换模型才有救，重试无益）。"""
    low = (blob or "").lower()
    return any(p in low for p in _SAFEGUARDS_ERR_PATTERNS)


# --resume 的 session 已经不在本机：Claude Code 默认 cleanupPeriodDays=30 会删
# ~/.claude/projects/*/<sid>.jsonl，而 thread→session 绑定永不过期，老话题一回消息
# 就拿几十天前的 sid 去 resume。CLI 返回 subtype=error_during_execution +
# duration_ms=0 + errors=["No conversation found with session ID: …"]（退出码 0，
# result 为空），光看 subtype 完全看不出真因。重试同一个 sid 必然再挂，只能换新 session。
_SESSION_MISSING_ERR_PATTERNS = ("no conversation found with session id",)


def is_session_missing_error_text(blob: str) -> bool:
    """错误文本是否为「resume 的 session 已不存在」（换新 session 才有救）。"""
    low = (blob or "").lower()
    return any(p in low for p in _SESSION_MISSING_ERR_PATTERNS)


def is_config_json_error(blob: str) -> bool:
    low = blob.lower()
    return (
        "configuration error in" in low
        and ".claude.json" in low
        and ("json parse error" in low or "unable to parse json" in low)
    )


# 重试无益的错误：认证 / 余额 / 请求本身不合法 / CLI 参数错。命中这些才不自动续跑；
# 其余一律按「上游瞬时抖动」处理（流中断、5xx、overloaded、连接被掐、CLI 自己炸…），
# 因为崩溃前的 session JSONL 是干净可 --resume 的，续跑基本能恢复。
# ⚠️ 这里是「黑名单」而不是「白名单」：上游错误文案变来变去（"Response stalled
# mid-stream" / "Connection closed mid-response" / …），白名单漏一个就等于中断不续跑。
_FATAL_ERR_PATTERNS = (RATE_LIMIT_PATTERNS + _SAFEGUARDS_ERR_PATTERNS + _SESSION_MISSING_ERR_PATTERNS) + (
    "invalid api key",
    "invalid_api_key",
    "authentication_error",
    "authentication failed",
    "permission_error",
    "credit balance",
    "prompt is too long",
    "context_length",
    "invalid_request_error",
    "unknown option",
    "unknown argument",
)


def is_fatal_error_text(blob: str, status=None) -> bool:
    """错误文本 / HTTP 状态码是否属于「重试无益」（不该自动续跑）。

    4xx（除 408/409/425/429 这类可重试的）视为请求侧问题；429 与文案里的用量墙
    信号同样算 fatal。其余（5xx、无状态码的流中断、连接错误）都算瞬时抖动。
    """
    low = (blob or "").lower()
    if isinstance(status, int) and 400 <= status < 500 and status not in (408, 409, 425):
        return True
    return is_config_json_error(low) or any(p in low for p in _FATAL_ERR_PATTERNS)
