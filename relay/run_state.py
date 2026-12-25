"""一轮任务的全部状态：谁发的、用哪个会话、卡片上有什么、试过几次、跑出了什么。

run_core 建一个 Run，之后每个阶段（live_card / asking / retries / finishing）都拿着同一个，没有别的共享变量。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import claude_runner
from bot_instance import BotInstance
from log_util import log
from relay import recovery, run_text, run_view, shared
from run_control import ActiveRun


@dataclass
class Shown:
    """卡片上的内容和各种计时。热重启时原样交给新进程（snapshot → restore）。"""

    run_t0: float = 0.0  # 整轮起点，标题栏的总耗时看这个
    start_ts: float = 0.0  # 这一次尝试的起点（重试 / 换模型时重置），footer 的计时看这个
    last_output_ts: float = 0.0
    first_output_ts: float = 0.0  # 第一次有输出（工具调用或正文）——runs.jsonl 的首响时间
    accumulated: str = ""  # 到现在为止的正文
    tool_history: list[str] = field(default_factory=list)
    # 与 tool_history 一一对应：不截断入参的完整版，进卡片的折叠面板
    tool_full: list[str] = field(default_factory=list)
    # 与 tool_history 一一对应的 (工具名, 入参标识)，用于判断覆盖还是新起一行
    tool_idents: list[tuple[str, str]] = field(default_factory=list)
    # Pi / Codex 的调用 ID → (原行号, 起始时间)，只保留在跑的工具。
    # 同名同参仍可并发，完成顺序与调用顺序无关。
    running_tools: dict[str, tuple[int, float]] = field(default_factory=dict)
    # 升级前的接管包没有调用 ID，只能认回最后一个仍在计时的工具（它的行号）
    legacy_row: int | None = None
    # (工具名, 主参数短文本, 起始时间)——footer 显示「正在跑什么」
    current_tool: tuple[str, str, float] | None = None
    # 工具都跑完了、模型还没出正文：从这一刻起算「等待模型回复」（codex 会分开报开始 / 结束）
    tools_done_at: float = 0.0
    # (label, since_ts, level) — runner 报上来的状态，footer 上带计时显示。
    # level="warn"：PTY / codex 抓到的 API 限流、过载、重试；"compact"：CLI 正在压缩上下文。
    warning: tuple[str, float, str] | None = None
    compact_total: float = 0.0  # 这一轮花在压缩上下文上的秒数（进 runs.jsonl 的 compact_s）
    compact_count: int = 0  # 这一轮压了几次（compact_n）
    ask_options: list[tuple[str, str]] = field(default_factory=list)
    plan_exited: bool = False
    usage: dict = field(default_factory=dict)
    # 一个进程可能跑好几轮（插话没赶上工具间隙 / 被 ! 打断改道），每轮的最终文本都收着，
    # 收尾时一起展示，别让前一轮的完整回答被挤进「过程」区截掉。
    turn_results: list[str] = field(default_factory=list)

    def __post_init__(self):
        self.run_t0 = self.start_ts = self.last_output_ts = time.time()

    @property
    def compacting(self) -> bool:
        return self.warning is not None and self.warning[2] == "compact"

    def compact_spent(self) -> float:
        """这一轮到现在为止压缩上下文用掉的秒数（含还没结束的那一次）。"""
        if self.warning and self.compacting:
            return self.compact_total + (time.time() - self.warning[1])
        return self.compact_total

    def snapshot(self) -> dict:
        """热重启交接：卡片当前的展示状态（同步、可 JSON 化）。"""
        return {
            "accumulated": self.accumulated,
            "tool_history": list(self.tool_history),
            "tool_full": list(self.tool_full),
            "tool_idents": [list(x) for x in self.tool_idents],
            "running_tools": [[key, row, since] for key, (row, since) in self.running_tools.items()],
            "ask_options": [list(x) for x in self.ask_options],
            "plan_exited": self.plan_exited,
            "final_usage": dict(self.usage),
            "turn_results": list(self.turn_results),
            "run_t0": self.run_t0,
            "start_ts": self.start_ts,
            "first_output_ts": self.first_output_ts,
            "current_tool": list(self.current_tool) if self.current_tool else None,
            # 正压到一半的那次：时间先算到这一刻；次数不算，接管后 runner 会补报一次再加上
            "compact_s": self.compact_spent(),
            "compact_n": self.compact_count - (1 if self.compacting else 0),
        }

    def restore(self, display: dict) -> None:
        """热重启接管：卡片上已经展示的东西原样接回来（正文、工具步骤、计时），
        runner 那边只重放状态、不再回调，所以这里不恢复就会从空卡重新画。"""
        self.accumulated = str(display.get("accumulated") or "")
        self.tool_history = [str(x) for x in (display.get("tool_history") or [])]
        self.tool_full = [str(x) for x in (display.get("tool_full") or [])]
        self.tool_idents = [tuple(x) for x in (display.get("tool_idents") or [])]
        for call_id, row, since in display.get("running_tools") or []:
            self.running_tools[call_id] = (row, since)
        self.ask_options = [tuple(x) for x in (display.get("ask_options") or [])]
        self.plan_exited = bool(display.get("plan_exited"))
        self.usage = dict(display.get("final_usage") or {})
        self.turn_results = [str(x) for x in (display.get("turn_results") or [])]
        self.run_t0 = float(display.get("run_t0") or self.run_t0)
        self.start_ts = float(display.get("start_ts") or self.start_ts)
        # 首响时间也接回来：run_t0 是旧进程的起点，这里不恢复的话，接管后的第一段输出会被
        # 当成「首响」，runs.jsonl 记成几千秒（12-20 三个接管轮次记了 668 / 4268 / 4514 秒）。
        self.first_output_ts = float(display.get("first_output_ts") or 0.0)
        # 重启前已经压过的也接回来：被接管的都是长任务，压得最多的就是它们
        self.compact_total = float(display.get("compact_s") or 0.0)
        self.compact_count = int(display.get("compact_n") or 0)
        ct = display.get("current_tool")
        if isinstance(ct, (list, tuple)) and len(ct) == 3:
            self.current_tool = (str(ct[0]), str(ct[1]), float(ct[2]))
        if self.current_tool and self.tool_history and "running_tools" not in display:
            self.legacy_row = len(self.tool_history) - 1


@dataclass
class Tries:
    """这一轮失败过几次、换过什么。每种补救都有次数上限，靠这里记着。"""

    retries: int = 0  # 客户端 hung 之后重来
    stalls: int = 0  # 上游中断之后续跑
    # 上游中断续跑预算（次数 env 可调，冷却见 recovery.STALL_COOLDOWNS）；开跑时定下来
    stall_max: int = field(
        default_factory=lambda: shared.env_int("CC_LARK_STALL_RETRY_MAX", recovery.STALL_RETRY_MAX_DEFAULT)
    )
    safeguards_switched: bool = False
    limit_walled: set[str] = field(default_factory=set)  # 撞过用量墙的号，不再切回去（防来回切）
    limit_attempts: int = 0  # 用量墙切号次数，上限 recovery.LIMIT_SWITCH_MAX
    limit_info: dict = field(default_factory=dict)  # 切换探测结果（含当前账户 5h 重置时刻）
    auth_switched: bool = False  # 凭证失效紧急切账户，一轮只切一次
    codex_model_switched: bool = False  # codex 模型被拒 → fallback，一轮只换一次
    last_exc: Exception | None = None  # 放弃时的那个错

    @property
    def total(self) -> int:
        return self.retries + self.stalls


@dataclass
class Run:
    bot: BotInstance
    user_id: str
    chat_id: str
    is_group: bool
    text: str
    card_msg_id: str
    session: Any
    notify_msg_id: str
    active_run: ActiveRun
    preview_text: str = ""
    append_system_prompt: str = ""
    adopt: dict | None = None

    message: str = ""  # 下一次发给 agent 的话：开头是用户的原话，续跑时换成「继续」
    input: Any = None  # 这次调 agent 拿到的 RunInput（进程意外退出时从它取没送达的插话）
    shown: Shown = field(default_factory=Shown)
    tries: Tries = field(default_factory=Tries)

    success: bool = False
    full_text: str = ""
    new_session_id: str = ""
    fresh_session: bool = False  # 接不上原来的会话，agent 自己开了新的

    def __post_init__(self):
        self.raw_chat_id, _, self.thread_id = self.chat_id.partition(":")
        runner = (self.session.runner or "").strip().lower()
        self.full_process = runner == "agy"  # 过程也要完整展示，不只显示末段
        # 标题栏模型旁边的推理强度标签；一轮里 effort 不会变，开跑算一次
        self.effort = run_view.card_effort(self.bot, self.session)
        # AskUserQuestion 能不能接成提问卡（见 asking）
        self.ask_enabled = (
            (self.session.runner or self.bot.profile.runner or "claude").strip().lower() == "claude"
            and not getattr(self.bot.profile, "is_telegram", False)
            and claude_runner.ask_user_supported(self.session.permission_mode, None)
        )

    def stopping(self) -> bool:
        # committed gate is raised once a supervisor is confirmed, before active
        # runs are drained. Re-check it after every potentially slow Lark request
        # so an old run cannot append a success/error notification after restart.
        return self.active_run.stop_requested or shared.restart_committed

    def log(self, area: str, level: str, text: str) -> None:
        log(self.bot.profile.name, area, level, text)

    def opening_message(self) -> str:
        """用户的原话，前面加上这一轮的消息 id / 提问者（system prompt 里不放每轮都变的字段）。"""
        return run_text.turn_header(self.notify_msg_id, self.user_id, thread_id=self.thread_id) + self.text

    async def tell(self, text: str) -> None:
        """在卡片之外单独发一句（会有新消息通知）。"""
        if self.is_group and self.notify_msg_id:
            await self.bot.feishu.reply_text(self.notify_msg_id, text)
        else:
            await self.bot.feishu.send_text_to_user(self.user_id, text)

    async def tell_quietly(self, text: str) -> None:
        """同 tell，发不出去就算了。"""
        try:
            await self.tell(text)
        except Exception:
            pass
