"""发送韧性单测：outbox 兜底 / 额度码不可重试 / 收尾确认写。

对应借鉴自上游 fork 的两个改进：
- #1 outbox：发送彻底失败时结果落 logs/outbox-<label>.md，不丢。
- #2 额度码 99991403 不可重试：避免重试白烧额度。
"""

import lark_oapi as lark
import pytest

import feishu_client as fc
import outbox
from feishu_client import FeishuApiError, FeishuClient


def _make_client() -> FeishuClient:
    lc = lark.Client.builder().app_id("x").app_secret("y").build()
    return FeishuClient(lc, app_id="cli_app_123456", app_secret="y", label="spx")


# ── #1 outbox ────────────────────────────────────────────────


def test_outbox_writes_block(tmp_path, monkeypatch):
    monkeypatch.setattr(outbox, "_LOG_DIR", str(tmp_path))
    path = outbox.record("spx", "最终结果内容", kind="result", error="99991403 quota", meta={"chat_id": "oc_x"})
    assert path and path.endswith("outbox-spx.md")
    body = (tmp_path / "outbox-spx.md").read_text(encoding="utf-8")
    assert "最终结果内容" in body
    assert "99991403 quota" in body
    assert "chat_id: oc_x" in body


def test_outbox_appends(tmp_path, monkeypatch):
    monkeypatch.setattr(outbox, "_LOG_DIR", str(tmp_path))
    outbox.record("spx", "第一条")
    outbox.record("spx", "第二条")
    body = (tmp_path / "outbox-spx.md").read_text(encoding="utf-8")
    assert "第一条" in body and "第二条" in body
    assert body.count("---") >= 2


def test_outbox_empty_is_noop(tmp_path, monkeypatch):
    monkeypatch.setattr(outbox, "_LOG_DIR", str(tmp_path))
    assert outbox.record("spx", "") is None


def test_outbox_label_sanitized(tmp_path, monkeypatch):
    monkeypatch.setattr(outbox, "_LOG_DIR", str(tmp_path))
    path = outbox.record("a/b c", "x")
    assert "outbox-a_b_c.md" in path


def test_save_outbox_uses_label(tmp_path, monkeypatch):
    monkeypatch.setattr(outbox, "_LOG_DIR", str(tmp_path))
    client = _make_client()
    p = client.save_outbox("内容", error="boom")
    assert p.endswith("outbox-spx.md")


# ── #2 额度码不可重试 ─────────────────────────────────────────


def test_non_retryable_codes_default(monkeypatch):
    # 别 importlib.reload(fc)：会换掉 FeishuApiError 这个类，同进程后面的用例就认不出异常了
    monkeypatch.delenv("LARK_NO_RETRY_CODES", raising=False)
    assert 99991403 in fc._load_non_retryable_codes()


def test_non_retryable_codes_env_override(monkeypatch):
    monkeypatch.setenv("LARK_NO_RETRY_CODES", "111,222")
    codes = fc._load_non_retryable_codes()
    assert codes == frozenset({111, 222})


def test_non_retryable_codes_blank_falls_back(monkeypatch):
    monkeypatch.setenv("LARK_NO_RETRY_CODES", "   ")
    assert fc._load_non_retryable_codes() == frozenset({99991403})


async def test_retry_short_circuits_on_quota_code():
    client = _make_client()
    calls = {"n": 0}

    async def _quota_fail():
        calls["n"] += 1
        raise FeishuApiError("发送卡片消息失败", 99991403, "quota exhausted")

    with pytest.raises(FeishuApiError) as ei:
        await client._retry_with_backoff(_quota_fail, max_retries=3, initial_delay=0)
    assert ei.value.code == 99991403
    assert calls["n"] == 1  # 立即放弃，零重试


async def test_retry_still_retries_other_errors():
    client = _make_client()
    calls = {"n": 0}

    async def _transient():
        calls["n"] += 1
        raise FeishuApiError("patch 卡片失败", 230099, "server internal error")

    with pytest.raises(FeishuApiError):
        await client._retry_with_backoff(_transient, max_retries=2, initial_delay=0)
    assert calls["n"] == 3  # 首次 + 2 次重试


async def test_retry_returns_on_success():
    client = _make_client()
    calls = {"n": 0}

    async def _ok():
        calls["n"] += 1
        if calls["n"] < 2:
            raise FeishuApiError("patch 卡片失败", 230099, "transient")
        return "done"

    assert await client._retry_with_backoff(_ok, max_retries=3, initial_delay=0) == "done"
    assert calls["n"] == 2


async def test_retry_log_names_the_bot_and_how_long_the_attempt_took(capsys):
    """2026-12-22 晚 51 次「update 第 1 次失败: ConnectTimeout」：日志里既没有是哪个 bot
    （Lark / 飞书两个域名分不开），也没有这一次卡了多久。"""
    client = _make_client()  # label="spx"

    async def _always():
        raise FeishuApiError("patch 卡片失败", 230099, "transient")

    with pytest.raises(FeishuApiError):
        await client._retry_with_backoff(_always, max_retries=1, initial_delay=0)
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("[retry]")]
    assert len(lines) == 2, lines
    assert lines[0].startswith("[retry] [spx] always 第 1 次失败（0.0s），0.0s 后重试: "), lines[0]
    assert lines[1].startswith("[retry] [spx] always 已达最大重试次数 2，放弃（0.0s）: "), lines[1]


# ── 卡片渲染模式 ─────────────────────────────────────────────


@pytest.mark.parametrize(
    ("mode", "schema", "want"),
    [
        ("", "", "v2"),
        ("v1", "", "v1"),
        ("v2", "1.0", "v2"),  # 显式设置盖过旧开关
        ("", "1.0", "v1"),
        ("cardkit", "", "v2"),  # 删掉的旧流式模式：当默认处理，不能让 bot 起不来
    ],
)
def test_card_mode(monkeypatch, mode, schema, want):
    monkeypatch.setenv("LARK_CARD_MODE", mode)
    monkeypatch.setenv("LARK_CARD_SCHEMA", schema)
    assert fc._card_mode() == want
    assert fc._use_v1_card() is (want == "v1")


# ── 收尾确认写：抗飞书 patch 乱序，防计时卡冻结 ─────────────────────


async def test_update_card_final_double_writes_v2(monkeypatch):
    """v2 静态卡收尾必须写两次（首次 + 确认写），确认写稳定压过紧邻的流式 patch。"""
    client = _make_client()
    client._FINAL_CONFIRM_DELAY = 0.6
    calls = []

    async def _fake_update(mid, content):
        calls.append((mid, content))

    slept = []

    async def _fake_sleep(sec):
        slept.append(sec)

    monkeypatch.setattr(client, "update_card", _fake_update)
    monkeypatch.setattr(fc.asyncio, "sleep", _fake_sleep)

    await client.update_card_final("om_1", "✅ 完成态")

    assert calls == [("om_1", "✅ 完成态"), ("om_1", "✅ 完成态")]
    assert slept == [0.6]  # 两次写之间隔了确认延时


async def test_update_card_final_single_write_when_delay_disabled(monkeypatch):
    """LARK_CARD_FINAL_CONFIRM_DELAY<=0 时退回单次写，不加确认写。"""
    client = _make_client()
    client._FINAL_CONFIRM_DELAY = 0
    calls = []

    async def _fake_update(mid, content):
        calls.append((mid, content))

    monkeypatch.setattr(client, "update_card", _fake_update)
    await client.update_card_final("om_1", "final")
    assert calls == [("om_1", "final")]


async def test_update_card_final_confirm_write_failure_swallowed(monkeypatch):
    """确认写抛异常必须被吞掉——首次已成功，收尾不该因二次写失败而崩。"""
    client = _make_client()
    client._FINAL_CONFIRM_DELAY = 0.6
    n = {"i": 0}

    async def _flaky_update(mid, content):
        n["i"] += 1
        if n["i"] == 2:
            raise RuntimeError("boom on confirm write")

    async def _fake_sleep(sec):
        pass

    monkeypatch.setattr(client, "update_card", _flaky_update)
    monkeypatch.setattr(fc.asyncio, "sleep", _fake_sleep)

    await client.update_card_final("om_1", "final")  # 不抛
    assert n["i"] == 2


# ── 发送去重：重试带同一个 id，不会发出两条 ───────────────────────


class _FakeMessageApi:
    """记下每个发送请求带的去重 id；前 fail_first 次请求「已经到了 Lark 但回包丢了」。"""

    def __init__(self, fail_first: int = 0):
        self.uuids: list[str] = []
        self.fail_first = fail_first

    async def _handle(self, req):
        self.uuids.append(req.request_body.uuid)
        if self.fail_first:
            self.fail_first -= 1
            raise TimeoutError("read timeout")

        class _Resp:
            code, msg = 0, "ok"
            data = type("D", (), {"message_id": "om_sent"})()

            def success(self):
                return True

        return _Resp()

    areply = acreate = _handle


def _client_with_fake_api(monkeypatch, fail_first: int = 0):
    client = _make_client()
    api = _FakeMessageApi(fail_first)
    client.client = type("C", (), {"im": type("IM", (), {"v1": type("V1", (), {"message": api})()})()})()

    async def _no_sleep(_sec):
        pass

    monkeypatch.setattr(fc.asyncio, "sleep", _no_sleep)
    return client, api


@pytest.mark.parametrize(
    "send",
    [
        lambda c: c.reply_text("om_q", "好的"),
        lambda c: c.reply_card("om_q", content="结果", loading=False),
        lambda c: c.reply_post("om_q", "标题", "正文"),
        lambda c: c.send_card_to_user("ou_u", content="结果", loading=False),
        lambda c: c.send_post_to_chat("oc_c", "标题", "正文"),
        lambda c: c.send_text_to_user("ou_u", "你好"),
    ],
)
async def test_retried_send_reuses_one_dedup_id(monkeypatch, send):
    """回包丢了再重试：两次请求带同一个 id，Lark 只会留一条。"""
    client, api = _client_with_fake_api(monkeypatch, fail_first=1)

    assert await send(client) == "om_sent"

    assert len(api.uuids) == 2
    assert api.uuids[0] == api.uuids[1] and 0 < len(api.uuids[0]) <= 50


async def test_separate_sends_get_different_dedup_ids(monkeypatch):
    """两次内容一样的发送是两条消息，不能被当成重复吞掉。"""
    client, api = _client_with_fake_api(monkeypatch)

    await client.reply_text("om_q", "✅")
    await client.reply_text("om_q", "✅")

    assert len(set(api.uuids)) == 2


async def test_topic_post_survives_a_transient_failure(monkeypatch):
    """开话题的那一条以前不重试：Lark 一时连不上，那一轮定时任务就没了。"""
    client, api = _client_with_fake_api(monkeypatch, fail_first=2)

    assert await client.send_post_to_chat("oc_c", "📅 每日报", "🧵 定时任务") == "om_sent"
    assert len(api.uuids) == 3 and len(set(api.uuids)) == 1
