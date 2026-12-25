"""Claude 订阅额度：发一个最小请求，从响应 headers 里读 5 小时 / 7 天用量。"""

import json


def fetch_quota_headers() -> dict:
    """发轻量 API 请求拉 Claude Max 用量 headers。

    返回结构：
        {"ok": True,  "u5h": 0.31, "u7d": 0.33, "r5h": 1736900000, "r7d": ...,
         "s5h": "allowed", "s7d": "allowed"}
        {"ok": False, "error": "..."}

    quota_watcher 和 /usage / /status 都共用这一个入口。
    """
    import ssl
    import urllib.error
    import urllib.request

    # 凭证读取由 account_switcher 按平台分流（macOS keychain / Linux
    # ~/.claude/.credentials.json），不再限定 macOS。
    try:
        from account_switcher import (
            _read_keychain_blob,
            credentials_store_label,
            ensure_keychain_intact,
            pinned_env_credential,
        )

        # 凭证被 env 钉死时 claude CLI 只认 env 那份 token，额度也必须按它探——
        # 否则 /usage、quota 预检都在探 credentials.json 里名义上的号（2026-09-28
        # 财务机实测：账户池清空后 /usage 报 credentials.json 403，实际 env token 正常）
        pin_key, token = pinned_env_credential()
        if pin_key:
            token_src = f"env `{pin_key}`"
        else:
            ensure_keychain_intact()  # /restart 周期里凭证被写丢时自愈
            # 统一走 account_switcher 的读取（macOS 上优先 -a <用户名>）：keychain 可能
            # 残留同 service 名的历史死条目，无 -a 读取会长期命中过期 token → 永远 401
            blob = _read_keychain_blob()
            if not blob:
                return {
                    "ok": False,
                    "error": f"读取凭证失败：{credentials_store_label()} 里没有 Claude 凭证，"
                    f"先在本机 `claude` 登录一次",
                }
            creds = json.loads(blob)
            token = creds["claudeAiOauth"]["accessToken"]
            token_src = credentials_store_label()
    except Exception as e:
        return {"ok": False, "error": f"读取凭证失败：{e}"}

    body = json.dumps(
        {"model": "claude-haiku-4-5-20251001", "max_tokens": 1, "messages": [{"role": "user", "content": "hi"}]}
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

    http_status = None
    try:
        from account_switcher import urlopen_with_retry

        ctx = ssl.create_default_context()
        with urlopen_with_retry(req, context=ctx, timeout=10) as resp:
            headers = dict(resp.headers)
    except urllib.error.HTTPError as e:
        # 401/403 = token 失效，明说要重登，别报成"无用量 headers"误导排障
        if e.code in (401, 403):
            return {
                "ok": False,
                "error": f"认证失败（HTTP {e.code}）：{token_src} 里的 token 已失效，请重新 `claude /login`",
            }
        http_status = e.code
        headers = dict(e.headers)
    except Exception as e:
        return {"ok": False, "error": f"获取用量失败：{e}"}

    def h(key):
        return headers.get(key) or headers.get(key.lower()) or headers.get(key.replace("-", "_"))

    def _to_float(v):
        try:
            return float(v) if v is not None else None
        except Exception:
            return None

    def _to_int(v):
        try:
            return int(v) if v is not None else None
        except Exception:
            return None

    out = {
        "ok": True,
        "u5h": _to_float(h("anthropic-ratelimit-unified-5h-utilization")),
        "u7d": _to_float(h("anthropic-ratelimit-unified-7d-utilization")),
        "r5h": _to_int(h("anthropic-ratelimit-unified-5h-reset")),
        "r7d": _to_int(h("anthropic-ratelimit-unified-7d-reset")),
        "s5h": h("anthropic-ratelimit-unified-5h-status") or "unknown",
        "s7d": h("anthropic-ratelimit-unified-7d-status") or "unknown",
    }
    if out["u5h"] is None and out["u7d"] is None:
        # 5xx / 529 = Anthropic 服务端过载/暂时不可用，这类响应本就不带用量
        # headers；别再吞成"响应中无用量 headers"误导成账户挂了。
        if http_status == 429:
            return {"ok": False, "error": "触发限流（HTTP 429），稍后重试"}
        if http_status and http_status >= 500:
            return {"ok": False, "error": f"Anthropic 服务暂时不可用（HTTP {http_status}），稍后重试"}
        return {"ok": False, "error": "响应中无用量 headers"}
    # 分模型周额度（Fable 7d 等）不在 headers 里，补一发 OAuth usage 端点
    try:
        from account_switcher import fetch_scoped_weekly_limits

        out["scoped7d"] = fetch_scoped_weekly_limits(token)
    except Exception:
        out["scoped7d"] = []
    return out
