"""/help：每条命令的那一行写在它自己的 `@command(help=...)` 里，这里只管排版。"""

from command_handlers import registry
from command_handlers.registry import CommandContext, LockFree, command

# `{new}` 这样的占位换成该命令登记的帮助行。直接写在这里的是不归 commands 管的：
# dispatcher 自己拦下的（/verify /btw /rewind /fork）和透传给 agent 的。
LAYOUT = """\
📖 **可用命令**

**Bot 管理：**
{help}
{stop}
`/now <指令>` — 这条指令不排队、马上执行（机器并发满了也照跑）；已经在排队的那条，在它的话题里发 `/now` 就不等了
{new}
{defaults}
{resume}
{runner}
{model}
{fable}
{flash}
{effort}
{low}
{mode}
{status}
{cd}
{ls}
{exec}
{workspace}

**查看能力：**
{skills}
{mcp}
{usage}
{accounts}
{switch}
{server}
{cron}
{all}

**审计：**
`/verify [关注点]` — 在话题群里开新 session，审上方整段对话（既审 bot 的回答也审代码改动）

**服务管理：**
{restart}
{group}
{add}
{acl}


**对话控制（Claude）：**
`/btw <问题>` — 任务在跑时顺便问一句：马上单独回答，**不打断任务、不写进主对话**（没任务在跑就当普通消息）
`/rewind [轮数]` — 对话退回 1 轮（或 N 轮），下一条消息从那之前接着聊；只退对话，改过的文件不会撤销
`/fork [标题]` — 在本群新开一个话题，带着到现在为止的对话分叉出去，原话题不受影响（仅话题群）
`/goal <条件>` — 没达到条件就不让它停（如「测试全过」）；`/goal clear` 取消
`/context` — 看上下文都被什么占了 · `/recap` — 一句话总结本会话 · `/skill-doctor` — 找出白占上下文的技能 · `/compact` — 压缩上下文
任务在跑时撤回刚插的话：还没被处理的会一并取消

**Runner Skills / Slash 透传：**
`/commit` — 提交代码
其他 `/xxx` — 自动转发给当前 runner 处理

**MCP 工具：** 已配置的 MCP servers 自动可用，直接对话即可调用。

**发送任意普通消息即可与当前 runner 对话。**\
"""


def render() -> str:
    lines = {entry.name: entry.help for entry in registry.all_commands()}
    return LAYOUT.format_map(lines)


@command("help", "h", help="`/help` — 显示此帮助", lock_free=LockFree.ALWAYS)
async def handle_help(ctx: CommandContext) -> str:
    return render()
