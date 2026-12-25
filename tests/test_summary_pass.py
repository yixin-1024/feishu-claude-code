"""后台会话摘要补齐：文件已清理的会话要标记跳过，不能永远卡在前 5 个死条目上。

线上：spx 1883 个未摘要会话、7 天 0 成功 0 报错——老循环永远取 unsummarized[:5]，
而这 5 个的 jsonl 早被 CLI 清了；同时 _get_api_token 走了不带 -a 的 keychain 读法拿到
过期 token 静默返回空。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import runtime
import session_store


class _Store:
    def __init__(self, data):
        self._data = data
        self.saved = 0

    def get_all_unsummarized(self):
        out = []
        for uid, ud in self._data.items():
            summ = ud.get("summaries", {})
            for _k, v in ud.items():
                if isinstance(v, dict) and "history" in v:
                    for h in v["history"]:
                        if not summ.get(h["session_id"]):
                            out.append((uid, h["session_id"]))
        return out

    def save_threadsafe(self):
        self.saved += 1


class _Bot:
    def __init__(self, store):
        self.store = store

        class _P:
            name = "spx"

        self.profile = _P()


def _bots(sids):
    data = {"u1": {"summaries": {}, "oc_1": {"history": [{"session_id": s} for s in sids]}}}
    return {"spx": _Bot(_Store(data))}


def test_missing_files_are_marked_and_live_sessions_summarized(monkeypatch):
    bots = _bots(["dead1", "dead2", "live1"])
    monkeypatch.setattr(session_store, "_find_session_file",
                        lambda sid: f"/tmp/{sid}.jsonl" if sid.startswith("live") else None)
    monkeypatch.setattr(session_store, "_get_api_token", lambda: "tok")
    calls = []
    monkeypatch.setattr(runtime, "generate_summary", lambda sid, token=None: calls.append(sid) or "查余额")
    monkeypatch.setattr(runtime, "_write_custom_title", lambda sid, title: None)

    stats = runtime._summary_pass(bots, sleep_fn=lambda s: None)

    summ = bots["spx"].store._data["u1"]["summaries"]
    assert summ["dead1"] == runtime.SUMMARY_MISSING_MARK
    assert summ["dead2"] == runtime.SUMMARY_MISSING_MARK
    assert summ["live1"] == "查余额"
    assert calls == ["live1"], "死条目不该占用 API 配额，也不该挡住后面活着的会话"
    assert stats["spx"] == {"api": 1, "missing": 2, "pending": 3}
    assert bots["spx"].store.saved == 1
    # 第二轮：全部已处理，不再重复
    assert runtime._summary_pass(bots, sleep_fn=lambda s: None) == {}


def test_no_token_only_marks_missing_without_hitting_api(monkeypatch):
    bots = _bots(["dead1", "live1"])
    monkeypatch.setattr(session_store, "_find_session_file",
                        lambda sid: f"/tmp/{sid}.jsonl" if sid.startswith("live") else None)
    monkeypatch.setattr(session_store, "_get_api_token", lambda: None)
    monkeypatch.setattr(runtime, "generate_summary",
                        lambda sid, token=None: (_ for _ in ()).throw(AssertionError("不该调 API")))
    stats = runtime._summary_pass(bots, sleep_fn=lambda s: None)
    summ = bots["spx"].store._data["u1"]["summaries"]
    assert summ["dead1"] == runtime.SUMMARY_MISSING_MARK and "live1" not in summ
    assert stats["spx"]["api"] == 0 and stats["spx"]["missing"] == 1


def test_get_api_token_reads_keychain_via_account_switcher(monkeypatch):
    """keychain 回落必须走带 -a 的 _read_keychain_blob（否则命中死条目拿到过期 token）。"""
    import json

    import account_switcher

    monkeypatch.setattr(session_store.os.path, "isfile", lambda p: False)  # 没有 credentials 文件
    monkeypatch.setattr(account_switcher, "_load_env_tokens",
                        lambda: {"active": "", "fable_active": "", "tokens": {}})
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setattr(session_store.sys, "platform", "darwin")
    far = int(session_store.datetime.now().timestamp() * 1000) + 3_600_000
    blob = json.dumps({"claudeAiOauth": {"accessToken": "sk-live", "expiresAt": far}})
    monkeypatch.setattr(account_switcher, "_read_keychain_blob", lambda: blob)
    monkeypatch.setattr(account_switcher, "ensure_keychain_intact", lambda: ("ok", None))
    assert session_store._get_api_token() == "sk-live"

    monkeypatch.setattr(account_switcher, "_read_keychain_blob", lambda: None)
    assert session_store._get_api_token() is None


def test_get_api_token_falls_back_to_env_token_pool(monkeypatch):
    """服务器：凭证文件过期、没有 keychain → 用 env token 池里当前选中的号（12-20 前摘要 0 成功）。"""
    import account_switcher

    monkeypatch.setattr(session_store.os.path, "isfile", lambda p: False)
    monkeypatch.setattr(account_switcher, "_load_env_tokens",
                        lambda: {"active": "M1", "fable_active": "M1",
                                 "tokens": {"M1": "sk-ant-oat01-pool", "P1": "sk-other"}})
    assert session_store._get_api_token() == "sk-ant-oat01-pool"

    # 池子空 → 退到进程 env；再没有，非 Mac 不去碰 keychain
    monkeypatch.setattr(account_switcher, "_load_env_tokens",
                        lambda: {"active": "", "fable_active": "", "tokens": {}})
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-env")
    assert session_store._get_api_token() == "sk-env"
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")
    monkeypatch.setattr(session_store.sys, "platform", "linux")
    monkeypatch.setattr(account_switcher, "_read_keychain_blob",
                        lambda: (_ for _ in ()).throw(AssertionError("Linux 不该读 keychain")))
    assert session_store._get_api_token() is None


def test_stdout_log_file_follows_systemd_append(tmp_path, monkeypatch):
    """轮转默认盯 stdout 实际写的文件（服务器是仓库里的 cc-lark.log，不是 ~/.feishu-claude/）。"""
    f = tmp_path / "cc-lark.log"
    f.write_text("x")
    import os as _os
    monkeypatch.setattr(_os, "readlink", lambda p: str(f))
    monkeypatch.delenv("CC_LARK_LOG_PATH", raising=False)
    assert runtime._stdout_log_file() == str(f)
    assert runtime._log_rotation_settings()[0] == str(f)
    monkeypatch.setattr(_os, "readlink", lambda p: "pipe:[123]")
    assert runtime._stdout_log_file() == ""


def test_rotate_log_copytruncate(tmp_path):
    p = tmp_path / "bot.log"
    p.write_bytes(b"x" * 2048)
    assert runtime.rotate_log_if_needed(str(p), max_bytes=1024, keep=2) is True
    assert p.stat().st_size == 0
    assert (tmp_path / "bot.log.1").stat().st_size == 2048
    p.write_bytes(b"y" * 4096)
    assert runtime.rotate_log_if_needed(str(p), max_bytes=1024, keep=2) is True
    assert (tmp_path / "bot.log.1").read_bytes() == b"y" * 4096
    assert (tmp_path / "bot.log.2").read_bytes() == b"x" * 2048
    # 未超阈值不动
    assert runtime.rotate_log_if_needed(str(p), max_bytes=1024, keep=2) is False


def test_disk_alerts_once_per_day_and_rearm(monkeypatch):
    from collections import namedtuple
    U = namedtuple("U", "total used free")
    monkeypatch.setattr(runtime, "_disk_paths", lambda: ["/"])
    runtime._disk_alerted_at.clear()
    full = lambda p: U(100 * 1024**3, 95 * 1024**3, 5 * 1024**3)
    ok = lambda p: U(100 * 1024**3, 50 * 1024**3, 50 * 1024**3)
    msgs = runtime.disk_alerts(90, now=1000, usage_fn=full)
    assert len(msgs) == 1 and "95%" in msgs[0] and "5.0G" in msgs[0]
    assert runtime.disk_alerts(90, now=2000, usage_fn=full) == []        # 同一天不重复
    assert len(runtime.disk_alerts(90, now=1000 + 86401, usage_fn=full)) == 1
    assert runtime.disk_alerts(90, now=200000, usage_fn=ok) == []        # 回落 → 重新武装
    assert len(runtime.disk_alerts(90, now=200100, usage_fn=full)) == 1


def test_sweep_attachments_only_removes_own_expired_downloads(tmp_path, monkeypatch):
    """bot 下到临时目录的附件超过保留期就删；别人的文件、没过期的、目录都不动。"""
    now = 1_800_000_000
    day = 86400

    def make(name, age_days, size=10, is_dir=False):
        p = tmp_path / name
        if is_dir:
            p.mkdir()
            (p / "inner.txt").write_bytes(b"x")
        else:
            p.write_bytes(b"x" * size)
        os.utime(p, (now - age_days * day, now - age_days * day))
        return p

    old_named = make("feishu-fcfa7e-disclaimer-v2.pdf", 9, size=100)   # 带原文件名
    old_image = make("feishu-image-e63f6c0c.png", 8, size=50)          # 图片：类型 + 8 位 hex
    old_tg = make("tg-photo-0a1b2c3d.jpg", 30, size=7)
    fresh = make("feishu-ab1666-报告.docx", 2)
    foreign = make("payorder-omt_184d-42.json", 40)                    # 别的 agent 的草稿
    lookalike = make("feishu-notes.txt", 40)                           # 前缀像，但不是下载命名
    lookalike_tg = make("tg-cli-debug.log", 40)
    a_dir = make("feishu-aaaaaa-unzipped", 40, is_dir=True)

    assert runtime.sweep_attachments(7, tmp_dir=str(tmp_path), now=now) == (3, 157)
    assert not old_named.exists() and not old_image.exists() and not old_tg.exists()
    for kept in (fresh, foreign, lookalike, lookalike_tg, a_dir):
        assert kept.exists(), kept.name
    # 再扫一遍没东西可删；0 = 关闭；目录不存在也不抛
    assert runtime.sweep_attachments(7, tmp_dir=str(tmp_path), now=now) == (0, 0)
    assert runtime.sweep_attachments(0, tmp_dir=str(tmp_path), now=now + 99 * day) == (0, 0)
    assert fresh.exists()
    assert runtime.sweep_attachments(7, tmp_dir=str(tmp_path / "nope"), now=now) == (0, 0)

    monkeypatch.setenv("CC_LARK_ATTACHMENT_TTL_DAYS", "3")
    assert runtime._attachment_ttl_days() == 3
    monkeypatch.setenv("CC_LARK_ATTACHMENT_TTL_DAYS", "abc")
    assert runtime._attachment_ttl_days() == 7
    monkeypatch.delenv("CC_LARK_ATTACHMENT_TTL_DAYS")
    assert runtime._attachment_ttl_days() == 7


def test_attachment_names_match_what_the_clients_write():
    """清理只认下载时的命名；两个客户端改了命名规则，这里要跟着改。"""
    import inspect

    import feishu_client
    import telegram_client

    src = inspect.getsource(feishu_client) + inspect.getsource(telegram_client)
    for template in ('f"feishu-{uuid.uuid4().hex[:6]}-{safe_name}"',
                     'f"feishu-{msg_type}-{uuid.uuid4().hex[:8]}{default_ext}"',
                     'f"tg-{uuid.uuid4().hex[:6]}-{safe}"',
                     'f"tg-{msg_type}-{uuid.uuid4().hex[:8]}{ext}"'):
        assert template in src, template
    for name in ("feishu-44ec4a-26小教2班教育见习材料收集.zip", "feishu-image-2e2a8874.jpg",
                 "feishu-file-0011aabb.bin", "feishu-sticker-0011aabb.webp",
                 "tg-9f775c-backtest.zip", "tg-image-5a5f465d.png"):
        assert runtime._ATTACHMENT_NAME_RE.match(name), name
    for name in ("feishu-claude-code", "feishu-notes.txt", "tg-allowed-main.json",
                 "payorder-omt_1.json", "xfeishu-image-2e2a8874.jpg"):
        assert not runtime._ATTACHMENT_NAME_RE.match(name), name
