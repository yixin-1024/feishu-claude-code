from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

import codex_quota_watcher as cqw


@pytest.fixture(autouse=True)
def _no_real_codex_home(monkeypatch):
    """「快用完」提醒会去数备用号：别读这台机器真实的 ~/.codex/accounts，开关也回默认。"""
    monkeypatch.delenv("CODEX_QUOTA_WARN", raising=False)
    monkeypatch.setattr(cqw.codex_account_switcher, "spare_accounts", list)


def _patch_state(monkeypatch, holder):
    monkeypatch.setattr(cqw, "_load_state", lambda: dict(holder.get("state") or {}))
    monkeypatch.setattr(cqw, "_save_state", lambda s: holder.__setitem__("state", dict(s)))


def _patch_rate_limits(monkeypatch, snapshot):
    import codex_quota

    monkeypatch.setattr(codex_quota, "get_codex_rate_limits", lambda: snapshot)


def test_first_run_is_silent(monkeypatch):
    holder = {"state": {}}
    _patch_state(monkeypatch, holder)
    _patch_rate_limits(monkeypatch, {"primary": {"usedPercent": 100, "windowDurationMins": 10080}})
    sent = []
    cqw.poll_once(sent.append)
    assert sent == []
    # 冷启动水位已落地
    assert holder["state"]["primary"]["used"] == 100.0


def test_reset_via_used_percent_drop_notifies(monkeypatch, capsys):
    holder = {"state": {"primary": {"used": 100.0, "resets": None}}}
    _patch_state(monkeypatch, holder)
    _patch_rate_limits(monkeypatch, {"primary": {"usedPercent": 3, "windowDurationMins": 10080}})
    sent = []
    cqw.poll_once(sent.append)
    assert len(sent) == 1
    assert "已重置" in sent[0]
    assert "7天窗口" in sent[0]
    # 发了重置通报，日志里也要有一行（以前只有「快用完」有，重置发没发得去翻私聊）
    assert "[codex_quota_watcher] 重置通报：**7天窗口**：当前 3.0%（之前 100%）" in capsys.readouterr().out


def test_reset_via_resets_at_advance_notifies(monkeypatch):
    holder = {"state": {"primary": {"used": 80.0, "resets": 1_000_000}}}
    _patch_state(monkeypatch, holder)
    _patch_rate_limits(
        monkeypatch, {"primary": {"usedPercent": 40, "windowDurationMins": 10080, "resetsAt": 1_000_000 + 7 * 86400}}
    )
    sent = []
    cqw.poll_once(sent.append)
    assert len(sent) == 1
    assert "已重置" in sent[0]


def test_no_reset_notice_when_usage_climbs(monkeypatch):
    holder = {"state": {"primary": {"used": 40.0, "resets": None}}}
    _patch_state(monkeypatch, holder)
    _patch_rate_limits(monkeypatch, {"primary": {"usedPercent": 100, "windowDurationMins": 10080}})
    sent = []
    cqw.poll_once(sent.append)
    # 用量上涨不是重置。涨到 100% 会有一条「快用完」提醒（下面单独测），这里只管没有误报重置
    assert not any("已重置" in m for m in sent)


def test_small_drop_below_threshold_is_ignored(monkeypatch):
    # 40% → 30%（回落 10 < 20）且起点 < 50 → 不算重置
    holder = {"state": {"primary": {"used": 40.0, "resets": None}}}
    _patch_state(monkeypatch, holder)
    _patch_rate_limits(monkeypatch, {"primary": {"usedPercent": 30, "windowDurationMins": 10080}})
    sent = []
    cqw.poll_once(sent.append)
    assert sent == []


def test_fetch_failure_leaves_state_untouched(monkeypatch):
    holder = {"state": {"primary": {"used": 100.0, "resets": None}}}
    _patch_state(monkeypatch, holder)
    _patch_rate_limits(monkeypatch, {})
    sent = []
    cqw.poll_once(sent.append)
    assert sent == []
    # 拉取失败不改 state（否则下一轮真重置会因缺 prev 被当冷启动漏报）
    assert holder["state"]["primary"]["used"] == 100.0


def test_resets_at_microdrift_not_treated_as_reset(monkeypatch):
    # resets_at 只漂 1 秒、used 不降 → 不是重置
    holder = {"state": {"primary": {"used": 100.0, "resets": 1785078071}}}
    _patch_state(monkeypatch, holder)
    _patch_rate_limits(
        monkeypatch, {"primary": {"usedPercent": 100, "windowDurationMins": 10080, "resetsAt": 1785078072}}
    )
    sent = []
    cqw.poll_once(sent.append)
    assert sent == []


def test_resets_at_advance_while_low_usage_climbs_is_not_reset(monkeypatch):
    """截图回归：1% → 3% 明明在上涨，不能因 resets_at 后移就误报重置。"""
    holder = {"state": {"primary": {"used": 1.0, "resets": 1_000_000}}}
    _patch_state(monkeypatch, holder)
    _patch_rate_limits(
        monkeypatch, {"primary": {"usedPercent": 3, "windowDurationMins": 10080, "resetsAt": 1_000_000 + 7 * 86400}}
    )
    sent = []
    cqw.poll_once(sent.append)
    assert sent == []


def test_resets_at_advance_while_still_near_full_is_not_reset(monkeypatch):
    holder = {"state": {"primary": {"used": 90.0, "resets": 1_000_000}}}
    _patch_state(monkeypatch, holder)
    _patch_rate_limits(
        monkeypatch, {"primary": {"usedPercent": 85, "windowDurationMins": 10080, "resetsAt": 1_000_000 + 7 * 86400}}
    )
    sent = []
    cqw.poll_once(sent.append)
    assert sent == []


def test_concurrent_pollers_only_notify_once(monkeypatch, tmp_path):
    """滚动部署短暂双进程时，两次并发 poll 只允许一条重置通报。"""
    state_dir = tmp_path / "state"
    monkeypatch.setattr(cqw, "_STATE_DIR", str(state_dir))
    monkeypatch.setattr(cqw, "_STATE_FILE", str(state_dir / "quota.json"))
    monkeypatch.setattr(cqw, "_STATE_LOCK_FILE", str(state_dir / "quota.lock"))
    cqw._save_state({"primary": {"used": 100.0, "resets": 1_000_000}})

    gate = Barrier(2)
    snapshot = {"primary": {"usedPercent": 3, "windowDurationMins": 10080, "resetsAt": 1_000_000 + 7 * 86400}}
    import codex_quota

    def fetch_together():
        gate.wait(timeout=5)
        return snapshot

    monkeypatch.setattr(codex_quota, "get_codex_rate_limits", fetch_together)
    sent = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(cqw.poll_once, sent.append) for _ in range(2)]
        for future in futures:
            future.result(timeout=5)

    assert len(sent) == 1


# ── 「快用完」提醒 ───────────────────────────────────────────

WEEK = 7 * 86400


def _warn_env(monkeypatch, spare=()):
    """快用完提醒的用例共用：备用号写死、账号指纹写死（别去读真实的 ~/.codex）。"""
    monkeypatch.setattr(cqw, "_current_account_key", lambda: "acct")
    monkeypatch.setattr(cqw.codex_account_switcher, "spare_accounts", lambda: list(spare))


def _snap(used, *, elapsed_h, now=None):
    """7 天窗口已经过了 elapsed_h 小时、用到 used% 的快照。"""
    import time

    now = time.time() if now is None else now
    return {
        "primary": {"usedPercent": used, "windowDurationMins": 10080, "resetsAt": int(now - elapsed_h * 3600 + WEEK)}
    }


def _state(used, snapshot, warned=None):
    win = {"used": float(used), "resets": snapshot["primary"]["resetsAt"]}
    if warned is not None:
        win["warned"] = warned
    return {"account": "acct", "primary": win}


def test_warns_once_when_it_will_run_out_long_before_the_reset(monkeypatch):
    """线上那一次：窗口过了 46.5 小时用到 86%，离重置还有 5 天 → 提醒，写明多久后用完、有备用号。"""
    _warn_env(monkeypatch, spare=["b"])
    snap = _snap(86, elapsed_h=46.5)
    holder = {"state": _state(84, snap)}  # 老版本留下的 state：没有 warned 这一项
    _patch_state(monkeypatch, holder)
    _patch_rate_limits(monkeypatch, snap)
    sent = []
    cqw.poll_once(sent.append)
    assert len(sent) == 1
    assert "快用完了" in sent[0] and "7天窗口" in sent[0] and "已用 86%" in sent[0]
    assert "约 7 小时后用完" in sent[0]  # 14% ÷ (86% / 46.5h) ≈ 7.6h
    assert "比重置早 4 天 17 小时" in sent[0]  # 168 − 46.5 − 7.6 ≈ 113.9h
    assert "自动切到备用号（另存了 1 个）" in sent[0]
    assert holder["state"]["primary"]["warned"] == 80.0
    # 同一档不再提醒
    _patch_rate_limits(monkeypatch, _snap(90, elapsed_h=47))
    cqw.poll_once(sent.append)
    assert len(sent) == 1
    # 到 95% 再提醒一次，之后不再有
    _patch_rate_limits(monkeypatch, _snap(96, elapsed_h=50))
    cqw.poll_once(sent.append)
    assert len(sent) == 2 and "已用 96%" in sent[1]
    _patch_rate_limits(monkeypatch, _snap(99, elapsed_h=51))
    cqw.poll_once(sent.append)
    assert len(sent) == 2


def test_no_warning_when_the_quota_lasts_until_the_reset(monkeypatch):
    """窗口快结束才到 85%：照这个速度撑得到重置，不打扰；档位也先不记。"""
    _warn_env(monkeypatch)
    snap = _snap(85, elapsed_h=150)  # 还能撑 26 小时，离重置 18 小时
    holder = {"state": _state(70, snap)}
    _patch_state(monkeypatch, holder)
    _patch_rate_limits(monkeypatch, snap)
    sent = []
    cqw.poll_once(sent.append)
    assert sent == []
    assert holder["state"]["primary"]["warned"] == 0.0


def test_no_warning_when_it_runs_out_just_before_the_reset(monkeypatch):
    """预计只比重置早一个多小时用完：不值得发。"""
    _warn_env(monkeypatch)
    snap = _snap(90, elapsed_h=150)  # 还能撑 16.7 小时，离重置 18 小时
    holder = {"state": _state(70, snap)}
    _patch_state(monkeypatch, holder)
    _patch_rate_limits(monkeypatch, snap)
    sent = []
    cqw.poll_once(sent.append)
    assert sent == []


def test_warning_comes_later_in_the_same_band_once_the_pace_picks_up(monkeypatch):
    """80% 那一刻撑得到重置没提醒；还在这一档、速度上来撑不到了，要补上。"""
    _warn_env(monkeypatch)
    calm = _snap(81, elapsed_h=140)  # 还能撑 32.8 小时，离重置 28 小时
    holder = {"state": _state(70, calm)}
    _patch_state(monkeypatch, holder)
    _patch_rate_limits(monkeypatch, calm)
    sent = []
    cqw.poll_once(sent.append)
    assert sent == []
    _patch_rate_limits(monkeypatch, _snap(94, elapsed_h=142))  # 还能撑 9 小时，离重置 26 小时
    cqw.poll_once(sent.append)
    assert len(sent) == 1 and "已用 94%" in sent[0]
    assert "没有能切的备用号" in sent[0]


def test_cold_start_and_account_switch_do_not_warn(monkeypatch):
    """没有上一份水位（第一次起 / 刚换号换了基线）：只记档位，不提醒。"""
    _warn_env(monkeypatch)
    snap = _snap(90, elapsed_h=40)
    holder = {"state": {}}
    _patch_state(monkeypatch, holder)
    _patch_rate_limits(monkeypatch, snap)
    sent = []
    cqw.poll_once(sent.append)
    assert sent == []
    assert holder["state"]["primary"]["warned"] == 80.0
    # 换了号：state 按新号重来，新号已经 97% 也不提醒（切号自己有通报）
    monkeypatch.setattr(cqw, "_current_account_key", lambda: "other")
    _patch_rate_limits(monkeypatch, _snap(97, elapsed_h=40))
    cqw.poll_once(sent.append)
    assert sent == []
    assert holder["state"]["primary"]["warned"] == 95.0


def test_reset_clears_the_warning_marks(monkeypatch):
    """重置以后档位清零：下一个窗口再用到 80% 照样提醒。"""
    _warn_env(monkeypatch)
    old = _snap(99, elapsed_h=167)
    holder = {"state": _state(99, old, warned=95.0)}
    _patch_state(monkeypatch, holder)
    fresh = _snap(2, elapsed_h=1)
    _patch_rate_limits(monkeypatch, fresh)
    sent = []
    cqw.poll_once(sent.append)
    assert len(sent) == 1 and "已重置" in sent[0]
    assert holder["state"]["primary"]["warned"] == 0.0
    _patch_rate_limits(monkeypatch, _snap(82, elapsed_h=30))
    cqw.poll_once(sent.append)
    assert len(sent) == 2 and "快用完了" in sent[1]


def test_already_used_up_says_so(monkeypatch):
    """之前没提醒过、一下到了 100%：说已经用完、离重置还有多久。"""
    _warn_env(monkeypatch)
    snap = _snap(100, elapsed_h=48)
    holder = {"state": _state(70, snap)}
    _patch_state(monkeypatch, holder)
    _patch_rate_limits(monkeypatch, snap)
    sent = []
    cqw.poll_once(sent.append)
    assert len(sent) == 1
    assert "已经用完，离重置还有 4 天 23 小时" in sent[0]


def test_warns_without_a_forecast_when_the_window_is_unknown(monkeypatch):
    """快照里没有重置时刻：算不出速度，到水位就提醒，不写预计。"""
    _warn_env(monkeypatch)
    holder = {"state": {"account": "acct", "primary": {"used": 70.0, "resets": None}}}
    _patch_state(monkeypatch, holder)
    _patch_rate_limits(monkeypatch, {"primary": {"usedPercent": 83, "windowDurationMins": 10080}})
    sent = []
    cqw.poll_once(sent.append)
    assert len(sent) == 1 and "已用 83%" in sent[0] and "后用完" not in sent[0]


def test_switch_turns_the_warning_off_and_back_on(monkeypatch):
    """CODEX_QUOTA_WARN=0 不提醒也不记档位；改回来以后补上。重置通报不受这个开关影响。"""
    _warn_env(monkeypatch)
    snap = _snap(86, elapsed_h=46.5)
    holder = {"state": _state(84, snap)}
    _patch_state(monkeypatch, holder)
    _patch_rate_limits(monkeypatch, snap)
    sent = []
    monkeypatch.setenv("CODEX_QUOTA_WARN", "0")
    assert cqw.warn_enabled() is False
    cqw.poll_once(sent.append)
    assert sent == []
    monkeypatch.delenv("CODEX_QUOTA_WARN")
    cqw.poll_once(sent.append)
    assert len(sent) == 1 and "快用完了" in sent[0]
    # 关着的时候重置照样通报
    monkeypatch.setenv("CODEX_QUOTA_WARN", "off")
    _patch_rate_limits(monkeypatch, _snap(1, elapsed_h=1))
    cqw.poll_once(sent.append)
    assert len(sent) == 2 and "已重置" in sent[1]


def test_env_hot_reload_syncs_the_warning_switch(monkeypatch):
    """.env 加 / 删 CODEX_QUOTA_WARN，热重读同步进 / 删出 os.environ（每次比对现读，不用重启）。"""
    import os

    import bot_config

    monkeypatch.delenv("CODEX_QUOTA_WARN", raising=False)
    bot_config._sync_live_env_models("main", {"CODEX_QUOTA_WARN": "0"})
    assert os.environ.get("CODEX_QUOTA_WARN") == "0" and not cqw.warn_enabled()
    bot_config._sync_live_env_models("main", {})
    assert "CODEX_QUOTA_WARN" not in os.environ and cqw.warn_enabled()
