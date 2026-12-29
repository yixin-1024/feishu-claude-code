"""
全局 test fixtures。
确保所有测试使用临时目录存储 sessions，不污染 ~/.feishu-claude/sessions.json。
"""

import os
import sys
from pathlib import Path

import pytest

# 让 tests/ 下的测试能 import 主工程模块
PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# 测试常在 bot 起的 agent 会话里跑：那里带着线上 bot 的配置（PROFILES、MAIN_*…），却没有密钥
# （child_env.py 剔掉了），一 import 就报缺配置。去掉它们，和 CI 一样用下面的假配置。
for _name in os.environ.pop("PROFILES", "").split(","):
    if _prefix := _name.strip().upper().replace("-", "_"):
        for _key in [k for k in os.environ if k.startswith(f"{_prefix}_")]:
            del os.environ[_key]
os.environ.setdefault("FEISHU_APP_ID", "test_app_id")
os.environ.setdefault("FEISHU_APP_SECRET", "test_app_secret")

import session_store as _ss


@pytest.fixture(autouse=True)
def _restore_live_env_keys():
    """.env 热重读会把全局的现读项（PI_MODEL、CLAUDE_EFFORT、CODEX_REASONING_EFFORT…）
    同步进 / 删出 os.environ。测试里的热重读用的是假 .env，用例结束后恢复原值，别串到后面的用例。"""
    import bot_config

    keys = [k for k in bot_config._LIVE_ENV_MODEL_KEYS if "{prefix}" not in k]
    saved = {k: os.environ.get(k) for k in keys}
    yield
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


@pytest.fixture(autouse=True)
def _isolate_sessions(tmp_path, monkeypatch):
    """自动隔离: 将 SESSIONS_DIR 指向临时目录"""
    monkeypatch.setattr(_ss, "SESSIONS_DIR", str(tmp_path))
    monkeypatch.setattr(_ss, "LEGACY_SESSIONS_FILE", str(tmp_path / "sessions.json"))
    # wake_me_in 的落盘也隔离到临时目录，别让测试往仓库 data/pending_wakes.json 写假记录
    # （否则下次 bot 启动会把它们当真唤醒去 fire）。
    monkeypatch.setenv("CC_LARK_ATTACHMENT_DIR", str(tmp_path / "attachments"))
    monkeypatch.setenv("CC_LARK_WAKE_STORE", str(tmp_path / "pending_wakes.json"))
    # Telegram 会话缓冲同理：别让测试往 ~/.feishu-claude/tg/*.jsonl 里灌假消息
    # （那份文件是真上下文，会被下次启动读回去）。
    monkeypatch.setenv("CC_TG_BUFFER_DIR", str(tmp_path / "tg"))
    # 重启续跑的落盘同理：测试里跑的假 run 绝不能留在 data/pending_resumes.json，
    # 否则下次 bot 启动会真的去把"上次没跑完的活"投回群里。
    monkeypatch.setenv("CC_LARK_RESUME_STORE", str(tmp_path / "pending_resumes.json"))
    # 定时任务的两份状态（一次性任务认领、重复任务下一次该跑的时刻）同理：测试里一重载，
    # 线上那份里「不在测试 yaml 里的任务」会被当成已删清掉，排着的一次性任务就丢了记录。
    monkeypatch.setenv("CC_LARK_ONCE_STATE", str(tmp_path / "once_state.json"))
    monkeypatch.setenv("CC_LARK_DUE_STATE", str(tmp_path / "due_state.json"))
    monkeypatch.delenv("CC_LARK_CRON_MISSED_GRACE_MIN", raising=False)
    # /all 卡自动刷新跟的是真卡片（~/.feishu-claude/all_autorefresh.json）：测试别去改它，
    # 本机 .env 里开的名单和间隔也别漏进来（要测的用例自己 setenv）。
    monkeypatch.setenv("CC_LARK_ALL_AUTOREFRESH_STORE", str(tmp_path / "all_autorefresh.json"))
    for _k in list(os.environ):
        if _k == "ALL_AUTO_REFRESH_SEC" or _k.endswith("_ALL_AUTO_REFRESH_OPEN_IDS"):
            monkeypatch.delenv(_k, raising=False)
    monkeypatch.setenv("CC_LARK_TASK_ROUTES", str(tmp_path / "task_routes.json"))
    monkeypatch.setenv("CC_LARK_TASK_RESULTS_DIR", str(tmp_path / "task_results"))
    monkeypatch.setenv("CC_LARK_DISPATCH_PARENTS", str(tmp_path / "dispatch_parents.json"))
    # 每轮运行记录别写进真的 ~/.feishu-claude/runs.jsonl
    monkeypatch.setenv("CC_LARK_RUNS_LOG", str(tmp_path / "runs.jsonl"))
    # 话题归档：用例自己造的 sessions 文件里 started_at 都很老，别被启动归档挪走
    monkeypatch.setattr("session_store.THREAD_ARCHIVE_DAYS", 0, raising=False)
    # 会话移交简报同理：测试里的假移交不该在仓库 data/handovers/ 里堆文件。
    monkeypatch.setenv("CC_LARK_HANDOVER_DIR", str(tmp_path / "handovers"))
    # 托管壳（热重启用）：测试里默认关掉，很多用例打桩 create_subprocess_exec 直接返回假进程；
    # 要测托管 / 热重启的用例自己打开。目录和交接文件也隔离到临时目录。
    monkeypatch.setenv("CC_LARK_RUN_HOST", "0")
    monkeypatch.setenv("CC_LARK_RUN_HOST_DIR", str(tmp_path / "run_hosts"))
    monkeypatch.setenv("CC_LARK_HOT_HANDOFF_PATH", str(tmp_path / "hot_handoff.json"))
    # 既有的 /restart 测试按冷重启写的；热重启 / 预检有专门的测试显式打开
    monkeypatch.setenv("CC_LARK_HOT_RESTART", "0")
    monkeypatch.setenv("CC_LARK_RESTART_PREFLIGHT", "0")
    # qoder 每轮会往 ~/.qoder/skills 建软链、读 ~/.claude 的规则和记忆；测试里一律关掉，
    # 要测这条路的用例自己打开并把目录指到 tmp（见 test_claude_context.py）。
    monkeypatch.setenv("CC_LARK_QODER_CLAUDE_CONTEXT", "0")
    # qoder 的模型实时表要真跑 `qodercli --list-models`；测试里关掉，要测的用例自己打开并打桩
    monkeypatch.setenv("CC_LARK_QODER_LIVE_MODELS", "0")
    # agy 订阅通道的 /model 菜单同理（真跑 `agy models`，还会用到本机登录的号）
    monkeypatch.setenv("CC_LARK_AGY_LIVE_MODELS", "0")
    # agy 的老用例都是按 `agy -p` 打桩的；验 acp 传输的用例（test_agy_acp.py）自己打开
    for _k in list(os.environ):
        if _k.endswith("_AGY_TRANSPORT"):
            monkeypatch.delenv(_k, raising=False)
    monkeypatch.setenv("AGY_TRANSPORT", "print")
    monkeypatch.setenv("CC_LARK_KIRO_CLAUDE_CONTEXT", "0")
    monkeypatch.setenv("CC_LARK_PI_CLAUDE_CONTEXT", "0")
    # codex / agy 的同一份简报由 agent_runner 拼（CC_LARK_CLAUDE_CONTEXT / <PREFIX>_CLAUDE_CONTEXT）
    monkeypatch.setenv("CC_LARK_CLAUDE_CONTEXT", "0")
    # codex 运行中推送的额度快照同理：真文件 ~/.feishu-claude/codex_rate_limits_pushed.json
    # 6 小时内有效，本机刚跑过 codex bot 时 /usage 的回退用例会读到真额度而变红。
    import codex_quota as _cq

    monkeypatch.setattr(_cq, "_PUSHED_FILE", str(tmp_path / "codex_rate_limits_pushed.json"))
    # pi 的会话文件别落到真 ~/.feishu-claude/pi-sessions
    monkeypatch.setenv("PI_SESSION_DIR", str(tmp_path / "pi-sessions"))
    # agy 账号快照 / keychain 同理，而且更凶：~/.gemini/accounts 里是**真凭证**，
    # keychain 那条 gemini/antigravity 就是本机 agy 的登录态。测试一律读不到真号、
    # 也写不动 keychain（要验证写入路径的用例自己 monkeypatch 回去）。
    import agy_account_switcher as _aas

    monkeypatch.setattr(_aas, "ACCOUNTS_DIR", str(tmp_path / "agy_accounts"))
    monkeypatch.setattr(_aas, "_read_keychain_raw", lambda: None)
    monkeypatch.setattr(_aas, "_write_keychain_raw", lambda raw: (False, "test: keychain 写入已被隔离挡住"))
    monkeypatch.setattr(_aas, "_delete_keychain", lambda: (False, "test: keychain 删除已被隔离挡住"))

    # 钉死凭证的 env（CLAUDE_CODE_OAUTH_TOKEN 等）同理：财务机的 .env 里真钉着一个
    # setup-token，而 pytest 会话里 bot_config 一被 import 就 load_dotenv(override=True)
    # 把它灌进 os.environ —— 于是"账户池被架空"的生产状态漏进测试，账户池相关用例
    # 在那台机器上集体变红。测试要验 pinned 行为的自己 monkeypatch.setenv 打开。
    for _pin_key in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(_pin_key, raising=False)
    # 运行中插话开关同理：财务机 .env 开着 CLAUDE_PRINT_STREAM_INPUT=1，漏进测试后
    # print 后端改走 --input-format stream-json、stdin 不再写完就关，测「默认关」行为的
    # 用例（test_run_claude_prefers_final_result_over_partial_deltas）在那台机器上
    # 一直红。默认关才是代码的默认值；要测打开的用例自己 monkeypatch.setenv。
    monkeypatch.delenv("CLAUDE_PRINT_STREAM_INPUT", raising=False)
    # pi 的本地 / 收费 provider 同理：服务器 .env 挂着 Lebrel + Venice（PI_LOCAL_*）、
    # 还用 PI_GEMINI_BUTTONS=0 藏了 Gemini 按钮，漏进测试后 /model 面板和模型解析都变样。
    # 要测本地模型的用例自己 monkeypatch.setenv。
    for _k in list(os.environ):
        if _k.startswith("PI_LOCAL_") or _k == "PI_GEMINI_BUTTONS":
            monkeypatch.delenv(_k, raising=False)
    # env token 池（~/.claude/env_tokens.json）同理：里面是真 token，读到了会把
    # 上面删掉的 CLAUDE_CODE_OAUTH_TOKEN 又同步回 os.environ。
    import account_switcher as _acs

    monkeypatch.setattr(_acs, "ENV_TOKENS_FILE", str(tmp_path / "env_tokens.json"))

    # PTY 启动会把 cwd 写入信任列表。它和切号模块各自在导入时缓存同一文件的路径，
    # 只隔离 projects 或改 HOME 都会让并行测试改写真实的 Claude 配置。
    import claude_pty

    config = tmp_path / ".claude.json"
    monkeypatch.setattr(claude_pty, "CLAUDE_CONFIG_PATH", str(config))
    monkeypatch.setattr(_acs, "IDENTITY_PATH", str(config))

    import resume_store as _rs

    _rs._ATTEMPTS.clear()


@pytest.fixture
def next_frame(monkeypatch):
    """等运行中的卡片帧推出去。

    回调只记「有新内容」，帧由 card_pusher 的协程随后推；用例要看某个事件对应的那一帧时，
    在事件后面 `await next_frame()`。帧间隔压成 0，只靠让出事件循环，不依赖墙上时钟。"""
    import asyncio

    import card_pusher

    monkeypatch.setattr(card_pusher, "MIN_INTERVAL", 0.0)

    async def settle():
        for _ in range(50):
            await asyncio.sleep(0)

    return settle
