<div align="center">

# cc-lark · feishu-claude-code

### 把一整支 AI Agent 舰队，装进你的聊天群
**A multi-agent fleet platform that uses your IM group as the bus.**

<p>
  <img src="https://img.shields.io/badge/Python_3.11+-0D1117?style=flat-square&logo=python&logoColor=7DF9FF" alt="Python" />
  <img src="https://img.shields.io/badge/heterogeneous_agent_backends-0D1117?style=flat-square&label=runtime&labelColor=0D1117&color=0D1117" alt="backends" />
  <img src="https://img.shields.io/badge/7--way_parallel_fleet-0D1117?style=flat-square&label=fan-out&labelColor=0D1117&color=0D1117" alt="fleet" />
  <img src="https://img.shields.io/badge/Lark_·_Feishu_·_Telegram-0D1117?style=flat-square&label=channels&labelColor=0D1117&color=0D1117" alt="channels" />
  <img src="https://img.shields.io/badge/MIT-0D1117?style=flat-square&label=license&labelColor=0D1117&color=0D1117" alt="MIT" />
</p>

</div>

在飞书 / Lark / Telegram 里直接和你本机的 Claude Code、Codex、Gemini 等异构 Agent 后端对话（完整 runner 清单见下文）。
WebSocket 长连接，流式卡片输出，话题群上下文，运行心跳，自主发文件 / 截图 / 建文档。手机上随时 code review、debug、派活。

> 复用 Claude Max/Pro 订阅，不需要 API Key，不需要公网 IP。
> 同时支持 **飞书** (`open.feishu.cn`)、**Lark 国际版** (`open.larksuite.com`) 和 **Telegram**。

---

## Why this is different · 这套东西在解决什么

这个项目的全部设计，都来自一个很硬的约束：

> **我的 Agent 执行环境是「每轮启动、轮末结束」的** —— 每收到一条消息就 spawn 一个进程，
> 回复完整个进程组就被杀。它没有定时器、没有后台、也没法承诺"我等会儿回来看"。

在这个前提下，要让「耗时的活继续跑，并把结果准确送回原来那条话题」，就必须自己造三样东西。

### ① Fleet — 一条需求，7 路并行出勤

不是在一个进程里开几个线程，而是 **fan-out 出最多 7 个相互独立、跨轮存活的子会话**。
每个子会话托管在常驻 bot 名下、跑在自己的话题里、有自己的工作目录甚至自己的模型；
跑完自动把结果回贴到主话题，**整批收工后主动唤醒主 Agent** 做聚合决策。
主 Agent 派完活可以直接收工——它不需要在那儿干等，而这正是"派完就被杀"的执行环境里最关键的一步。

```
        一句话需求
             │
   ┌────┬────┼────┬────┬────┬────┐        ≤ 7 个独立子会话
   ▼    ▼    ▼    ▼    ▼    ▼    ▼        各自的 thread / cwd / 模型
  ...  ...  ...  ...  ...  ...  ...       跨轮存活，父进程结束了也在跑
   └────┴────┼────┴────┴────┴────┘
             ▼
     全部完工 → 自动唤醒主 Agent，结果已内联在手
```

还能**跨工作域路由**：一条 `workspace="kyt"` 就把活派到另一个项目的群、另一个工作目录里开工。

### ② Cosign — 跨模型异构会签，双签才算交付

把 **Claude、GPT、Gemini 等异构 Agent** 各接成一个**独立的机器人**，拉进同一个群，让它们互相 @。
一方负责实现，另一方必须**回到 ground truth** 独立复核——
链上解码、查库对账、无头浏览器真跑一遍 UI、curl 探针打真实接口——而不是采信对方"自报的结论"。

让同一个模型自查，它会带着自己那套系统性盲区一起批卷子；
换一个**厂商、训练数据、失败模式都不同**的模型来挑刺，才更容易逮住幻觉出的表名、想当然的字段和没跑过的分支。
两边都签字，才算交付。

### ③ Runtime MCP — 让工作跨过轮次边界

前面那个约束的直接后果是：Agent 说"我 10 分钟后回来查 CI"，没有任何人会兑现它。
cc-lark 自研的 `cc_mcp_server.py` 把 13 个运行时工具注入进去，**兑现方是常驻的 bot 进程**：

| 工具 | 它真正解决的问题 |
|---|---|
| `wake_me_in(minutes, note)` | 等 CI / 等部署 / 等限流恢复：排一个持久化定时唤醒，**然后立刻收工**。到点 bot 在原话题开新轮把 note 当 prompt 续上，**落盘、重启不丢**。 |
| `dispatch_task(...)` | 派出**能活过本轮**的子 Agent（可跨后端、跨模型、跨工作域），自动回报 + 批次唤醒。 |
| `handover(...)` | 上下文爆了但活没完：把**所有权**连同一份压缩简报交给一个干净的新会话，接手方直接对用户负责。 |
| `schedule_cron(...)` + 增删改停 | 群内持久定时任务，改配置立即生效、不用重启。 |
| `read_thread` / `steer_task` / `append_to_task` | 看子会话进展、中途给它改方向、追加输入。 |

**加上任务状态落盘：`/restart` 或崩溃打断的任务，进程起来之后自己接着干。**
结果就是——这个 Agent 具备了**以天为单位**的自驱动能力，而不是以一次对话为单位。

---

## 特性

**流式输出，实时可见**

- Claude 边想边输出，不是等半天发一坨
- 工具调用进度实时显示 (Bash、Read、Edit、Grep 等)
- **运行心跳**：卡片底部实时滚动 `⏱ 总时长 · 🔧 当前工具耗时 · ⚠️ 无输出 N 秒`，长任务不再让人怀疑进程死没死
- 长回复自动分段，不丢内容

**Bot 主动发文件/截图/文档**

- Claude 知道自己在 Lark 里，用户说"截图发群里"就会自己调 `lark-cli` 直接发到评论区
- 输出过长时自动建 Lark 文档，只把 doc URL 回给聊天，不刷屏卡片
- 动态系统提示注入当前 `chat_id` / `thread_id` / `message_id`，三种场景（私聊/普通群/话题群）无缝切换

**跨设备 Session 管理**

- 手机上开始的对话，回到电脑前接着聊
- CLI 终端里的会话也能在飞书恢复 (`/resume`)
- 后台自动生成会话摘要，方便找回历史对话
- CLI Handover: 终端会话一键移交到飞书继续

**交互式按钮**

- Claude 给出选项时，自动渲染成可点击按钮
- Y/N 确认、编号选项、Plan 模式审批，一键响应
- 输入 `/` 显示命令菜单，按钮分组一目了然

**群聊和话题群支持**

- **精确 @ 识别**：首次启动拉取 bot 自己的 `open_id` 缓存，只有真正 @ 到 bot 才响应
- **话题群上下文**：在话题评论里 @bot，自动拉取 `last_seen` 之后的话题历史作为前缀，不丢上下文
- **忘记 @ 补 @**：第一条忘记 @bot 没关系，下一条补一个 `@bot` 就能把前面那条捡回来处理（话题群生效）
- 每个群/话题独立 session、模型、推理强度、工作目录（同用户跨 chat 互不阻塞）
- `/ws` 为不同群绑定不同项目
- **访问控制**：`ALLOWED_OPEN_IDS` 用户白名单、`ALLOWED_GROUP_CHAT_IDS` 群聊白名单，未授权者静默忽略
- **按群配人 / 私聊开关**：`<PROFILE>_CHAT_USERS_<chat_id>` 给单个群单独配谁能 @（替代全局名单）、`<PROFILE>_ALLOW_P2P` 开关私聊、`<PROFILE>_ADMIN_OPEN_IDS` 管理员永远放行；管理员在群里发 `/acl add @某人` / `/acl remove @某人` / `/acl clear` / `/acl dm on|off` 实时改（见 `user_acl.py`）

**Telegram 渠道（和 Lark 共用一套底座）**

- 同一个进程里既能挂 Lark bot 也能挂 Telegram bot：`<PROFILE>_PLATFORM=telegram` + `<PROFILE>_BOT_TOKEN` 就是一个新渠道
- runner / session / 斜杠命令 / 队列 / 按钮 / 图片文件 / 定时任务 / 派单**全部复用**，不是另写一套
- 私聊直答，群里只有「@ bot / 回复 bot 的消息 / 斜杠命令」才触发
- Telegram 没有话题群，所以**一个群 = 一条会话 = 一个工作目录**（`/ws` 或 `<PROFILE>_CHAT_CWD_<chat_id>`）
- 「自动读上下文」：bot 把群里的消息落盘成会话缓冲，被 @ 时把「上次回复之后的新消息」拼进 prompt（跨重启不丢）
- 白名单填数字 user id，**为空 = 全部拒绝**（bot 用户名是公开的，不能默认放开）
- agent 侧的手脚是 `tg-cli`（发图/发文件/读上下文），对标 Lark 那边的 `lark-cli`

**消息队列**

- 新消息不再打断当前任务，而是排队等待（同 chat 串行，跨 chat 并发）
- 当前任务繁忙时新消息收到 `📬 排队中` 回执
- 想真正打断时用 `/stop` 显式终止
- **只读命令免排队**：`/usage` `/status` `/help` `/skills` `/mcp` `/accounts` `/ls`，
  以及不带参数的 `/model` `/mode` `/effort` `/runner` `/resume` `/ws` —— 这些只看状态、
  不动 session，任务跑着也能随时发、立刻出结果。带参数（`/model opus`）或会开新会话的
  （`/new` `/cd` `/exec` …）仍然排队，避免和运行中的任务并发改写 session

**图片 / 文件 / 富文本**

- 直接发截图，Claude 自动下载并分析
- 支持文件 (`file`)、post 富文本（图文混排）、语音、视频下载
- Lark 附件会被解析后转成本地路径喂给 Claude

**派单 / 会话群分流**（可选）

- 把"调度群"和"会话群"分开：在大群被 @ → bot 自动在指定话题群创建新话题、把任务派给独立 session 跑，原群只回一两句"已派单去 XX"
- 适合人多噪声大的项目群：复杂任务（写代码 / 跑 SQL / 多步分析）在干净的话题群里推进，避免刷屏
- 派单前自动 list 群里最近 20 条消息当上下文，承接 session 不丢链路
- 配 `<PROFILE>_DISPATCH_CHAT_ID` 启用，未配则关闭

**定时任务**

- YAML 配 cron → 到点自动在话题群发顶楼消息 + 派单到独立 session（每日报、周报、巡检都能写）
- prompt 支持 `${VAR}` 引用 .env 变量，避免把 chat_id 落到代码库
- 本地 HTTP 端点：`/trigger` 手动触发、`/reload` 热加载 yaml，无需重启 bot

**健壮运行**

- 三段式超时：5 分钟无输出且无子进程 → 杀；15 分钟有子进程但无输出 → 杀；任意情况 60 分钟 wall-clock → 杀。编译/下载不会被误杀，runaway loop 也兜得住。最后一段可调：`CLAUDE_WALL_CLOCK_LIMIT_SEC=7200`（2 小时）/ `=0`（永不因 wall-clock 强杀，长任务用），支持 `<PROFILE>_` 前缀单独配
- 看门狗 6 小时自动重启，防止 WebSocket 假死
- **重启 / 崩溃后自动续跑**：`/restart`、进程崩溃、机器重启打断的任务会落盘（`data/pending_resumes.json`），下次启动自动投回**原话题原 session** 接着跑——人不用回来把指令再发一遍。续跑指令带原始指令 + 中断前的卡片进度，并硬性要求「先核实写操作是否已生效再继续」，不会重复开户 / 发消息 / 提交。连续被打断 3 次或中断超过 2 小时就只在话题里提示一句、不再自动重投（`CC_LARK_RESUME_*` 可调，`CC_LARK_RESUME_AFTER_RESTART=0` 关掉）
- API 调用自动重试 (指数退避)
- **撞 Claude Max 用量墙自动兜底**：一轮在 API 上撞 "You've hit your session limit" → 自动切到有余量的 saved 账户并 resume 同一 session 续跑（`ACCOUNT_SWITCH_ON_LIMIT`，与主动切换 `ACCOUNT_AUTO_SWITCH` 独立）；没有可切的账户 → 在话题里排一个到配额重置时刻的自动唤醒，醒来自动『继续』（`CC_LARK_WAKE_ON_LIMIT`）
- **prompt cache 友好**：注入的 Lark 系统提示在同一话题内逐轮字节一致（本轮消息 id / 提问者走用户消息开头的【本轮】行 + `CC_LARK_MESSAGE_ID` / `CC_LARK_USER_ID` env），续轮首调命中整段历史缓存，而不是每轮重写
- **日志轮转**：bot 日志超过 `CC_LARK_LOG_MAX_MB`（默认 50）自动 copytruncate 轮转，保留 `CC_LARK_LOG_KEEP` 代
- 服务控制脚本一键 install/start/stop/restart/status/logs：macOS `deploy/cc-lark`（launchd + ngrok）、Linux `deploy/cc-lark-linux`（systemd）

## 快速开始

### 前置条件

| 依赖 | 最低版本 | 验证命令 |
|------|---------|---------|
| Python | 3.11+ | `python3 --version` |
| Claude Code CLI | 最新 | `claude --version` |
| Claude Max/Pro 订阅 | - | `claude "hi"` 能正常回复 |

### 平台支持

macOS 和 Linux 都是一等公民，全部斜杠命令 / runner / 定时任务 / 运行时 MCP 行为一致
（695 个单测在两个平台上都全绿）。差异只在"操作系统怎么存凭证、谁来当 supervisor"：

| 能力 | macOS | Linux | 说明 |
|------|-------|-------|------|
| 全部 runner（claude / codex / opencode / mimo / grok / maka / agy / qoder） | ✅ | ✅ | PTY 后端是纯 POSIX |
| `/usage` `/accounts` `/switch` + 账户智能切换 | ✅ | ✅ | 凭证存储自动分流：macOS 读 login keychain，Linux 读 `~/.claude/.credentials.json`（见下） |
| 群里 `/restart` | ✅ launchd | ✅ systemd | Linux 需 `Restart=always` + bot 是 `MainPID` |
| 服务控制脚本 | `deploy/cc-lark` | `deploy/cc-lark-linux` | 同一套 install/start/stop/restart/status/logs |
| 语音消息转文字 | ✅ | ✅ | 需要 `ffmpeg`（`sudo apt install ffmpeg`） |
| 终端会话镜像（`claude_session_mirror.py`） | ✅ | ⚠️ | 守护进程本身跨平台，但 `SESSION_MIRROR.md` 里的安装步骤是 launchd 的 |
| Lark 桌面通知转发（`lark_notif_forwarder.py`） | ✅ | ❌ | 直接读 macOS 通知中心 DB，Linux 上没有对应物 |

**凭证存储**：Claude CLI 只在 macOS 用 keychain，Linux 把同一份 JSON 明文写在
`~/.claude/.credentials.json`（0600）。`account_switcher.credentials_backend()`
按平台自动选，两边 schema 一致，所以 `claude-switch save/use/list`、`/switch`
按钮、用量探测、额度看门狗在 Linux 上是同一套代码路径。headless macOS（keychain
取不到）可以用 `CC_LARK_CRED_BACKEND=file` 强制走文件模式。

### 安装

```bash
git clone https://github.com/joewongjc/feishu-claude-code.git
cd feishu-claude-code

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# 编辑 .env，填入飞书应用凭证（见下方「飞书应用配置」）

python3 main.py
```

预期输出：

```
🚀 飞书 Claude Bot 启动中...
   App ID      : cli_xxx...
✅ 连接飞书 WebSocket 长连接（自动重连）...
```

> 从旧版升级的用户可运行 `python3 migrate_sessions.py` 迁移 session 数据（会自动备份）。

## 命令速查

输入 `/` 可弹出按钮菜单，也可以直接输入命令。

### 会话管理

| 命令 | 说明 |
|------|------|
| `/new` | 开始新 session |
| `/new plan` | 新 session 并进入 Plan 模式 |
| `/resume` | 列出历史 session（按钮选择） |
| `/resume 3` | 恢复第 3 个 session |
| `/stop` | 停止当前运行中的任务；请单独发送，同条消息后的文字不会执行 |
| `/status` | 查看当前 session 信息 |

### 模型与模式

| 命令 | 说明 |
|------|------|
| `/model opus` | 切换到 Opus |
| `/model sonnet` | 切换到 Sonnet |
| `/model haiku` | 切换到 Haiku |
| `/fable 帮我查一下数据库` | 快捷指令：切到 Fable 并**直接执行后面的指令**，沿用当前 session（上下文不丢） |
| `/opus …` `/sonnet …` `/haiku …` | 同上，分别切到 Opus / Sonnet / Haiku；不带指令时只切模型（仅 claude runner 可用） |
| `/flash …` `/neon …` `/hydrogen …` `/carbon …` `/argon …` | 同上，切到 Gemini 3.8 Flash / Gemini 4 Neon / Hydrogen / Carbon / Argon（仅 agy runner 可用） |
| `/model carbon` | 后端专属的模型名不用带前缀（= `/model agy-carbon`）；通用别名（opus / sonnet …）优先 |
| `/effort` | 查看当前推理强度并用按钮选择档位 |
| `/effort high` | 当前对话改用 high（不重开 session） |
| `/effort default` | 清除当前对话覆盖，跟随 profile/CLI 默认 |
| `/mode bypass` | 跳过所有确认（默认） |
| `/mode plan` | 只规划不执行 |
| `/mode default` | 每次工具调用需确认 |
| `/mode accept` | 自动接受文件编辑 |

### 工作目录

| 命令 | 说明 |
|------|------|
| `/cd ~/project` | 切换工作目录 |
| `/ls` | 查看目录内容 |
| `/exec <cmd>` | 在当前 cwd 执行 shell 命令 (30s 超时) |
| `/ws save api ~/projects/api` | 保存命名工作空间 |
| `/ws use api` | 绑定当前会话到工作空间 |
| `/ws list` | 列出所有工作空间 |
| `/ws remove api` | 删除工作空间 |

### 信息查询

| 命令 | 说明 |
|------|------|
| `/usage` | 查看当前 runner 的上下文/用量信息（Claude 系带 5h/7d 用量和重置时间）|
| `/accounts` | 查看已保存的 Claude Max 账户及自动切换状态；codex runner 下看 ChatGPT 账号（打码邮箱 / 套餐 / 7 天用量 / 重置时间 / 切换按钮） |
| `/switch <账户>` | 切号只限管理员（没配 `<P>_ADMIN_OPEN_IDS` 就不限），卡片按钮也一样。在 Claude runner 下切换本机全局 Claude Code 账户；codex runner 下切换 ChatGPT 账号（见下） |
| `/skills` | 列出已安装的 Claude Skills |
| `/mcp` | 列出 MCP Servers |
| `/help` | 帮助 |

### codex（ChatGPT）账号切换

本机所有 codex bot（Lark「GPT」、飞书「codex」…）**共用一份** `~/.codex/auth.json`（尊重 `CODEX_HOME`），
所以切号对它们一起生效；正在跑的那一轮仍用旧 token，下一轮起用新号。快照存在 `~/.codex/accounts/<名字>.json`
（目录 0700、文件 0600，带 `_meta`：email / plan / saved_at）。切换前会先把当前 auth.json 回收进它自己的快照
（codex 会自己 refresh token），再原子写入目标、读回校验 account_id + email。卡片和日志里只出现打码邮箱，不带 token。

| 命令 | 说明 |
|------|------|
| `/accounts` | 全部已存号：打码邮箱、套餐、7 天用量 %、重置时间、当前标记 ●、切换按钮、「➕ 添加账号」 |
| `/switch` | 选择卡（不查额度，秒出） |
| `/switch <名字>` | 切到该号 |
| `/switch save [名字] [--force]` | 把当前 auth.json 存成快照（默认名取邮箱用户名） |
| `/switch add [名字]` | 设备码登录加新号：bot 用临时 CODEX_HOME 跑 `codex login --device-auth`，把链接 + 一次性码发进当前话题；手机上登完点「✅ 我登好了」，存成新快照，**不动当前在用的号** |
| `/switch remove <名字>` | 删快照（不能删正在用的） |
| `/usage` | 底部多了切号按钮（存了 ≥2 个号时）和「👤 账号」入口 |

切换 / 保存 / 删除 / 加号只放管理员（`<PROFILE>_ADMIN_OPEN_IDS`；没配管理员的 profile 沿用「白名单内都算」的老语义），看列表不限。
命令行等价物：`python3 codex_account_switcher.py list|save|use|remove|usage`。

### Skills 透传

`/commit`、`/review` 等未注册的斜杠命令直接转发给 Claude CLI 执行。你在 Claude Code 里能用的 Skill，飞书里也能用。

## 架构

分层、一条消息怎么走、热重启、加后端 / 加命令要动哪几处，见 [docs/architecture.md](docs/architecture.md)。

```
┌──────────┐  WebSocket  ┌────────────────┐  subprocess  ┌────────────┐
│ 飞书/Lark │◄───────────►│ feishu-claude  │─────────────►│ claude CLI │
│  (用户)   │  长连接      │  (main.py)     │ stream-json  │  (本机)     │
└──────────┘             └───────┬────────┘              └────────────┘
┌──────────┐  getUpdates         │
│ Telegram │◄────────────────────┤   ← 渠道只换"入站通道 + 出站客户端"
│  (用户)   │  长轮询              │      业务层（dispatcher）完全共用
└──────────┘                     │
                    ┌────────────┼────────────┐
                    │            │            │
              ┌─────▼──┐  ┌────▼─────┐  ┌──▼──────────────────┐
              │commands│  │ session  │  │ feishu_client  或    │
              │        │  │ store    │  │ telegram_client     │
              └────────┘  └──────────┘  └─────────────────────┘
```

**工作原理:**

1. 飞书通过 WebSocket 推送消息到本机
2. 调用 `claude` CLI 的 `--print --output-format stream-json` 模式
3. 解析 stream-json 事件流，提取文本增量和工具调用
4. 通过飞书卡片 PATCH API 实时更新消息内容
5. 每个聊天（私聊/群聊）维护独立的消息队列锁，保证并发安全

## 飞书应用配置

### 1. 创建应用

1. 打开 [飞书开放平台](https://open.feishu.cn/app)，点击「创建企业自建应用」
2. 填写应用名称（如 `Claude Code`），选择图标，点击创建

### 2. 添加机器人能力

1. 进入应用详情，左侧菜单选择「添加应用能力」
2. 添加「机器人」能力

### 3. 开启权限

进入「权限管理」页面，搜索并开启以下权限：

| 权限 scope | 说明 |
|-----------|------|
| `im:message` | 获取与发送单聊、群组消息 |
| `im:message:send_as_bot` | 以应用的身份发送消息 |
| `im:resource` | 获取消息中的资源文件（图片等） |

### 4. 启用长连接模式

1. 左侧菜单「事件与回调」→「事件配置」
2. 订阅方式选择「使用长连接接收事件」（不是 Webhook）
3. 添加事件：`im.message.receive_v1`（接收消息）

### 5. 开启卡片回调 (可选)

按钮交互（选项点击、命令菜单）需要订阅 `card.action.trigger`。推荐在「事件与回调」
的回调配置里选择「使用长连接接收回调」；SDK 会完成来源鉴权，且不需要公网入口。

如必须使用 Webhook：

1. 使用 ngrok 暴露本机 `CALLBACK_PORT`（默认 9981）
2. 回调地址填 `ngrok URL + /callback`
3. 把开放平台「加密策略」里的 Verification Token 写入
   `<PROFILE>_VERIFICATION_TOKEN`

> ngrok 只能指向 `CALLBACK_PORT`。不要暴露 `CONTROL_PORT`；后者仅供本机 MCP/运维调用。
> 所有按钮还会用对应 profile 的 App Secret 做 HMAC，绑定点击人、原消息和 30 天有效期；
> 服务升级后旧的未签名按钮会提示过期，重新打开菜单即可。

> 不配置卡片回调时，所有功能仍可用，只是按钮点击不生效，需要手动输入命令。

### 6. 获取凭证

1. 进入「凭证与基础信息」页面
2. 复制 App ID 和 App Secret，填入 `.env` 文件

### 7. 发布应用

1. 点击「版本管理与发布」→「创建版本」
2. 填写版本号和更新说明，提交审核
3. 管理员在飞书管理后台审核通过后即可使用

## 环境变量

| 变量 | 必填 | 默认值 | 说明 |
|------|:---:|-------|------|
| `FEISHU_APP_ID` | 是 | - | 飞书/Lark 应用 App ID |
| `FEISHU_APP_SECRET` | 是 | - | 飞书/Lark 应用 App Secret |
| `LARK_DOMAIN` | 否 | `https://open.feishu.cn` | Lark 国际版填 `https://open.larksuite.com` |
| `DEFAULT_MODEL` | 否 | `opus[1m]` | 默认 Claude 模型；可用 CLI 别名 `opus[1m]`/`sonnet[1m]`/`fable[1m]`/`haiku`（=系列最新）或钉死具体版本 |
| `DEFAULT_CWD` | 否 | `~` | Claude CLI 默认工作目录 |
| `PERMISSION_MODE` | 否 | `bypassPermissions` | 工具权限模式 |
| `ALLOWED_OPEN_IDS` | 推荐 | 空=允许所有 | 用户 open_id 白名单，逗号分隔 |
| `ALLOWED_GROUP_CHAT_IDS` | 推荐 | 空=禁用所有群 | 群聊 chat_id 白名单 (oc_*)，逗号分隔 |
| `ADMIN_OPEN_IDS` | 推荐 | 空=过了白名单的人都算 | 管理员：永远放行，只有他们能用 `/acl` `/group` `/restart` |
| `CHAT_USERS_<chat_id>` | 否 | 没配=沿用全局 | 本群能 @ bot 的人，**替代** `ALLOWED_OPEN_IDS`；空值=只有管理员，`*`=不单独限制。一般用 `/acl` 改 |
| `ALLOW_P2P` | 否 | `1` | 是否允许私聊；`0`=只有管理员能私聊 |
| `P2P_USERS` | 否 | 空=沿用全局 | 私聊名单，非空时只有这些人（+管理员）能私聊 |
| `DISPATCH_CHAT_ID` | 否 | 空=禁用派单 | 会话群 chat_id；bot 在其它群被 @ 时把任务派到这里的新话题 |
| `CALLBACK_PORT` | 否 | `9981` | 卡片按钮回调 HTTP 端口 |
| `CONTROL_PORT` | 否 | `CALLBACK_PORT + 1` | 本机控制面端口，仅绑定 `127.0.0.1`，禁止转发到公网 |
| `CC_LARK_CONTROL_TOKEN` | 否 | 自动生成 | 控制面 Bearer token；默认保存在 `~/.feishu-claude/control-token`（0600） |
| `<PROFILE>_VERIFICATION_TOKEN` | 推荐 | 空 | Webhook 卡片回调的官方 Verification Token；长连接模式无需配置 |
| `NGROK_DOMAIN` | 否 | 随机 | ngrok 固定域名 (避免每次重启换 URL) |
| `STREAM_CHUNK_SIZE` | 否 | `20` | 流式推送的字符积累阈值 |
| `CLAUDE_CLI_PATH` | 否 | 自动查找 | Claude CLI 可执行文件路径 |
| `CC_LARK_MAX_CONCURRENT_RUNS` | 否 | `4` | **全局并发上限**：整机同时真正在跑的任务数（跨所有 profile / 群 / 话题）。超额的任务 FIFO 排队，卡片显示「排队中」，不丢不拒；`0` = 不限。默认 4 是给小机器 / 共享 API 额度的服务器兜底，开发机想放开写个大数（如 `100`）。别设 1（编排 agent 同轮等子会话会锁死） |
| `CC_LARK_QUEUE_MAX_WAIT_SEC` | 否 | `0` | 排队最长等待秒数，超时放弃本次任务并在卡片说明；`0` = 一直等（保证不丢活） |
| `CC_LARK_RESUME_AFTER_RESTART` | 否 | `1` | **重启后自动续跑**：`/restart`、崩溃、机器重启打断的任务，下次启动自动投回原话题接着跑（带原指令 + 中断前进度，并要求先核实写操作是否已生效）。`0` = 关掉，回到「请再发一遍」 |
| `CC_LARK_RESUME_DELAY_SEC` / `CC_LARK_RESUME_STAGGER_SEC` | 否 | `15` / `5` | 启动后隔多久投第一条续跑、多条之间的间隔（留时间给入站通道连上，也别一开机顶满并发闸门） |
| `CC_LARK_RESUME_MAX_ATTEMPTS` / `CC_LARK_RESUME_MAX_AGE_MIN` | 否 | `3` / `120` | 同一条任务连续被打断几次后不再自动重投 / 中断超过多少分钟就不再续跑（只在原话题提示一句）。两道闸都是防「续跑→又崩→再续跑」空烧额度 |
| `CC_LARK_CRED_BACKEND` | 否 | 按平台 | Claude 凭证存储后端：`keychain`（macOS 默认）/ `file`（Linux 默认，读写 `~/.claude/.credentials.json`）。只在 headless macOS 这类特例下需要手动指定 |
| `ACCOUNT_SWITCH_ON_LIMIT` | 否 | `1` | 撞 Claude Max 用量墙时一次性紧急切到有余量的 saved 账户并 resume 续跑（不依赖 `ACCOUNT_AUTO_SWITCH`） |
| `CC_LARK_WAKE_ON_LIMIT` | 否 | `1` | 撞墙且无账户可切时，在本话题排一个到配额重置时刻的自动唤醒（仅话题群） |
| `CODEX_TRANSPORT` | 否 | `app-server` | Codex 后端怎么调：`app-server` 走 `codex app-server` 的 stdio JSON-RPC（原生 thread resume、`turn/steer` 运行中插话、`turn/interrupt` 停止、额度推送给 codex 额度监控）；`exec` 退回旧的 `codex exec --json`。`<PROFILE>_CODEX_TRANSPORT` 可单独覆盖某个 bot。排障可设 `CODEX_APP_SERVER_TRACE=<文件>` 记下双向帧（含提示词和命令输出，用完关掉） |
| `PI_TRANSPORT` | 否 | `rpc` | pi 后端怎么调：`rpc` 走 `pi --mode rpc`（运行中插话、`!` 打断、干净停止，热重启时任务不断）；`json` 退回一次性的 `pi --mode json`。`<PROFILE>_PI_TRANSPORT` 可单独覆盖某个 bot |
| `CODEX_ACCOUNT_SWITCH_ON_LIMIT` | 否 | `1` | codex 撞 ChatGPT 额度墙时，自动换到 `~/.codex/accounts/` 里额度没满的另一个号并续跑本会话（私聊 owner 一次）；`0` 关闭。只存了一个号时什么都不做 |
| `CODEX_ACCOUNT_SWITCH_COOLDOWN_SEC` | 否 | `10800` | 撞过墙的 codex 号多久内不再当候选（查得到重置时刻时按重置时刻） |
| `CODEX_MODEL_FALLBACK` | 否 | `gpt-5.5` | codex 模型被当前账户拒绝（400 "model is not supported…"）时本轮改用的模型；空串关闭 |
| `CC_LARK_LOG_PATH` / `CC_LARK_LOG_MAX_MB` / `CC_LARK_LOG_KEEP` | 否 | `~/.feishu-claude/cc-lark.log` / `50` / `3` | bot 日志 copytruncate 轮转：超过阈值 MB 就轮转，保留 N 代；`CC_LARK_LOG_MAX_MB=0` 关闭 |

> 查自己的 open_id / chat_id：bot 启动后发条消息，终端日志里会打印 `user=ou_...` / `chat=oc_...`。
>
> 多 profile 模式下，所有变量都加 profile 前缀，例如 `WORK_DISPATCH_CHAT_ID`、`PERSONAL_ALLOWED_OPEN_IDS`。

## Telegram 渠道

一个 profile 就是一个渠道。`<PROFILE>_PLATFORM=telegram` 时这个 profile 走 Bot API
长轮询，其余（runner / 模型 / session / 斜杠命令 / 队列 / 派单 / 定时任务 / 运行时 MCP）
与 Lark profile 完全一致 —— 实现上只是把 `bot.feishu` 换成同名方法的
`telegram_client.TelegramClient`，dispatcher 一行没改。

### 1. 建 bot

BotFather → `/newbot` 拿 token，然后**务必**再做两件事：

| BotFather 命令 | 为什么必须做 |
|---|---|
| `/setprivacy` → **Disable** | 不关的话群里只能收到「@ bot / 回复 bot / 斜杠命令」，别人的闲聊 bot 收不到，"自动读上下文"就只有这几类消息。**改完要把 bot 重新拉一次群**才生效 |
| （命令菜单免手工） | bot 启动时会自动 `setMyCommands` 注册斜杠命令菜单；想自己在 BotFather 里维护就设 `CC_TG_SET_COMMANDS=0` |

### 2. 配 .env

```bash
PROFILES=work,tg                 # 加进 profile 列表

TG_PLATFORM=telegram
TG_BOT_TOKEN=123456789:AAE...    # BotFather 给的
TG_DEFAULT_CWD=/Users/me/projects/default
TG_ALLOWED_OPEN_IDS=123456789            # 数字 user id；⚠️ 空 = 全部拒绝
TG_ALLOWED_GROUP_CHAT_IDS=-1001234567890 # 数字 chat id（超级群是 -100 开头）；* = 任意群
TG_CHAT_CWD_-1001234567890=/Users/me/projects/proj-a   # 每个群一个工作目录
```

不知道自己的 user id？两条路：

- **自助授权（推荐）**：配一个 `TG_CLAIM_CODE=<随机串>`，启动后私聊 bot 把这串口令
  原样发过去 → bot 当场把你的 user id 记进白名单并落盘
  （`~/.feishu-claude/tg-allowed-<profile>.json`，重启后仍有效），下一条消息就能干活。
  不用先知道自己的 id、也不用为了填白名单再重启一次。
  只在私聊里认、必须整条消息就是口令；群里发无效（免得口令留在群历史里还长期生效）。
- 手动：先别填白名单，私聊 bot 一句，它会回一句「你的 Telegram user id 是 X」
  （日志里也有），填进 `.env` 再重启。

### 3. 用法差异

| | Lark | Telegram |
|---|---|---|
| 群里触发 | @ bot（话题群里可补 @ 捡回上一条） | @ bot / 回复 bot 的消息 / 斜杠命令 |
| 会话粒度 | 每个话题一条 session | 每个群一条 session（没有话题群） |
| 上下文 | 现拉话题历史 | bot 自己落盘的会话缓冲（`~/.feishu-claude/tg/<profile>.jsonl`） |
| 长回复 | 自动建 Lark 文档给链接 | 4096 字符自动分段；建议写成文件用 `tg-cli send --file` |
| 富文本 | 卡片（表格/按钮/markdown） | HTML 子集：标题→加粗、表格→等宽块、按钮→inline keyboard |
| agent 的手脚 | `lark-cli` | `tg-cli`（同目录下的脚本） |
| 语音消息 | 飞书 ASR | 借同进程 Lark profile 的 ASR（`CC_TG_ASR_PROFILE`），没有 Lark profile 时明确报错 |

`tg-cli` 用法（bot 会把 chat / 回复锚点注入 agent 的环境变量，所以一般不用传 `--chat`）：

```bash
./tg-cli send --text "跑完了"
./tg-cli send --image out.png --caption "对比图"
./tg-cli send --file report.pdf
./tg-cli context --limit 30      # 读当前会话最近的消息
```

### 4. 触发规则细节

群里这几种算"在跟 bot 说话"：`@bot`（`@bot帮我看看` 这种中文紧贴也认）、**回复 bot 的
任意一条消息**、以及斜杠命令（裸 `/cmd` 也算，`<PROFILE>_COMMANDS_IMPLY_MENTION=0` 可关）。
白名单群里**所有人**的发言都会进上下文缓冲（否则被 @ 时读不到别人说了什么），但只有
`<PROFILE>_ALLOWED_OPEN_IDS` 里的人能触发 agent。

一次发多张图（相册）会被合并成**一条**消息再交给 agent（攒 `CC_TG_ALBUM_WINDOW_SEC`
秒等同组到齐），不会把同一份相册跑 N 遍。

### 5. 已知边界

- **不支持 webhook**，只有长轮询（本机/内网都不需要公网入口，反而更省事）
- 同一个 token 只能有一个进程在轮询：另一个实例或残留 webhook 会让 `getUpdates` 报
  409，日志会明确写出来
- Telegram Bot API 没有"读历史"接口，所以 bot 加群之前、以及 privacy mode 开着时
  漏掉的消息，永远读不回来
- **编辑消息不触发 bot**：`edited_message` 的 message_id 与原消息相同，当新消息投进去
  会被去重表吞掉。改错字请**重发一条**
- **匿名管理员发言被忽略**（Telegram 不给 `from`，没有可鉴权的自然人；日志有记录）
- 按钮的 `callback_data` 只有 64 字节，业务 value 存在 bot 内存里：重启后旧按钮点了
  会提示「按钮已过期」，重发一次命令即可；同一个按钮 3 秒内连点两次只算一次（防手滑）
- 流式过程中的中间帧会按 `CC_TG_EDIT_MIN_INTERVAL` 合并（撞不到 Telegram 的 flood
  control），最终结果一定落地
- 长回复按 4096 自动切段续在后面；**很长的内容建议写成文件用 `tg-cli send --file` 发**

## Trinity 三省体系（实验性 · 5 角色协作）

把"Boss 一句话 → bot 直接执行"重构成 5 个独立 bot 协作，每个 bot 是独立的 Lark app + 独立人格 + 独立 Claude session（**不共享上下文**），通过状态机驱动逐层调度。

**链路：**

```
下行（5 跳）：Boss → 御史台 → 中书 → 门下 → 尚书 → 干活的
上行（4 跳）：干活的 → 尚书 → 门下 → 御史台 → Boss
驳回：       门下 → 中书 重拟
升级：       御史台 → Boss 补信息
```

**5 个角色职责：**

| 角色 | 职能 | 上游 | 下游 |
|-|-|-|-|
| 御史台 | 入口分诊 + 终审 + 升级 | Boss | 中书（或直接答简单任务） |
| 中书 | 把口语化指令拟成结构化 ticket | 御史台 | 门下 |
| 门下 | 事前审议（封驳）+ 事后影子复审 | 中书 / 尚书 | 尚书 / 御史台 / 中书（驳回） |
| 尚书 | 拆并行子任务 / 派工 / 聚合 | 门下 / 干活的（回奏） | 干活的 / 门下（影子复审） |
| 干活的 | 真正执行（KYC / 开户 / 代码 / ...）。内嵌六部 6 人格切换 | 尚书 | 尚书（回奏） |

**配置：** 见 `.env.example` 的 "Trinity 三省体系" 段落。

**特性：**
- 每个角色独立 Claude session，**ticket 上下文不共享**——Boss 和御史台聊的不会泄露给下层
- bot 间通过话题群 @ 调度，所有 ticket 流程在群消息里可见可追溯
- 状态机 + valid_transitions 白名单，**非法转移直接拒绝、不进 Claude session**（省 token）
- ticket 决策日志持久化到 `~/.feishu-claude/tickets.json`

**何时启用：** 设 `ENABLE_TRINITY=true` 并给 profile 配 `<NAME>_ROLE=yushitai/zhongshu/menxia/shangshu/ganhuode`。**两个条件都满足才生效**——这样允许 .env 里同时保留 trinity 配置和遗留 profile，开关切换。

**默认 OFF**：不设 `ENABLE_TRINITY` 或设为 `false` 时，即使 profile 配了 `ROLE` 也走遗留行为，100% 向后兼容。

## 派单 / 会话群分流（遗留单 bot 模式）

适合人多噪声大的项目群：复杂任务在干净的话题群里跑，原群只留派单回执。

**启用：** 在 `.env` 里给某个 profile 加 `<NAME>_DISPATCH_CHAT_ID=oc_xxx`（指向一个话题群）。

**行为：** 之后凡是在**别的群**（非会话群本身）@ bot，bot 不会直接动手，而是：

1. 读最近 20 条群消息当上下文
2. 在会话群发一条 post 顶楼（@ 提问者拉订阅），起新话题
3. 把任务派给 `/spawn` 起独立 session 处理
4. 在原群只回一两句"已派单去 XX，请去会话群看进度"

**简单问候不走派单**（"你在干嘛"、"链接是啥"），系统提示有判断规则。

**手动派单：** 使用下方“本地控制端点”的 Bearer token 方式调用 `POST /spawn`。

## 内置 cc-lark 运行时 MCP

cc-lark 会在 Claude 与 Codex 会话启动时注入 `cc_mcp_server.py`。它提供
`wake_me_in`、`dispatch_task`、`handover`、`read_thread`、`schedule_cron`、`list_crons`；
stdio 前端只把鉴权请求发到本机 control listener，真正的派工与调度由常驻 bot 兑现。

`wake_me_in` 排定的一次性唤醒**落盘到 `data/pending_wakes.json`**，bot 重启（`/restart`、
崩溃拉起）后自动重装；重启期间错过时间的唤醒会在启动后几秒内补跑，并在 prompt 里注明
是补跑。不再有"重启一次、排队中的唤醒全丢"的情况。

`dispatch_task` 派出的子会话是**全新话题 + 全新 session**，不继承派发方 thread 的
`/model` `/effort`，默认跑目标 bot 的 profile 默认模型。要按活儿分配算力就显式传
`model` / `effort`（别名同 `/model`：`fable` / `opus` / `sonnet` / `haiku` …），
配合 `agent` 还能混编：一路 Opus 实现、一路 Fable 复核、一路 `agent="gpt"` 交叉验证。

### 工作域路由：把活派到**对的群**（`workspaces.json`）

一个群就是一摊活——群在 `.env` 里钉着工作目录（`<PROFILE>_CHAT_CWD_<chat_id>`）。所以
「派到哪个群」等于「在哪个项目里干活」。把仓库根的 `workspaces.json.example` 拷成
`workspaces.json`（本地配置，已 gitignore），一条 = 一个项目：

```json
{"workspaces": [
  {"name": "kyt", "aliases": ["链上"], "chat_id": "oc_…",
   "cwd": "/Users/me/work/kyt", "desc": "链上风控", "agent": ""}
]}
```

配好后 `dispatch_task` / `schedule_cron` 多出一个 `workspace` 参数：传了就把子会话开在那个
项目的群、并把工作目录钉死成它的 `cwd`；**省略则维持原行为**（派在调用方所在的当前群）。
名字匹配对大小写与 `-_ .` 空格都不敏感，别名可以写中文——用户是**用嘴说**这些名字的
（语音端 `cclark-voice` 也读同一张表生成系统提示）。工作域清单会渲染进工具说明，模型据此
知道「用户提到某个项目 = 该路由过去」。

同一目录对应多个群时只挑一个当**派活入口**，其余写进 `other_chats` 备查。跨群派发会校验
目标 bot 是否在那个群（不在就当场清晰报错，而不是等 Lark 回 230002）；并发闸门按**目标群**
计数；父 agent 的批次回报仍回到调用方自己的话题。工作域是 Lark 群的概念，Telegram 会话
不提供该参数。

`handover` 是**会话移交**：把整项任务连所有权一起交给一条新话题里的新会话，移交方随后收工。
它和 `dispatch_task` 只差一件事——**移交不要回报**：`dispatch_task` 派的是子任务，子会话
跑完回报父话题、整波跑完唤醒父 agent 收口；`handover` 交的是所有权，没有完成通知、没有唤醒，
接手方直接对用户负责。典型场景是当前会话上下文已经太大、翻历史都费劲，但活还没干完：移交方
把状态手工压成一份结构化简报（`goal` / `completed` / `remaining` 必填，`notes` / `files`
选填），接手方带着干净上下文接着做。

移交时 bot 额外做三件收尾：简报渲染后**落盘到 `data/handovers/`**（接手方自己上下文再变大
时可重读，`CC_LARK_HANDOVER_DIR` 可改目录）；**取消原话题所有待触发的 `wake_me_in`**（否则
移交方会带着已经爆掉的上下文醒回来抢同一件活）；在原话题贴一条带新 thread id 的移交标记。
`agent` 参数同样支持跨后端移交（`agent="gpt"` 把活交给 GPT 接着干），前提是那个 bot 在本群里。

这条路径只在话题群上下文可用；runner 会把当前 `profile / chat_id / thread_id /
anchor_message_id / user_id / control port / token` 通过 `CC_LARK_*` 环境变量注入给
MCP server。设置 `CC_LARK_WAKE_MCP=0` 可关闭自动注入。

## 定时任务

YAML 定义 cron 任务，到点自动在话题群发顶楼并派给 `/spawn`。

```bash
cp scheduled_tasks.yaml.example scheduled_tasks.yaml
# 按需改：cron / chat_id / user_id / topic / prompt 或 prompt_file
mkdir prompts && vim prompts/work_daily_briefing.md
```

`scheduled_tasks.yaml` 字段说明见模板内注释；支持 `${VAR}` 引用 `.env` 变量。

**本地控制端点**（仅 `127.0.0.1:CONTROL_PORT`，全部要求 Bearer token）：

| 端点 | 用途 |
|------|------|
| `GET /trigger` | 列出已注册任务 |
| `GET /trigger?name=xxx` 或 `POST /trigger` | 手动触发任务（绕过 cron） |
| `GET/POST /reload` | 热加载 yaml + prompt 文件，不打断进行中的任务 |
| `POST /spawn` | 派单进独立 session |
| `POST /dispatch` | 派子任务（跑完回报派发方）|
| `POST /handover_task` | 移交整项任务的所有权（不回报）|
| `GET /handover` | CLI session 接管（与上一行是两件事）|

```bash
set -a; source .env; set +a
CALLBACK_PORT=${CALLBACK_PORT:-9981}
CONTROL_PORT=${CONTROL_PORT:-$((CALLBACK_PORT + 1))}
TOKEN_FILE=${CC_LARK_CONTROL_TOKEN_FILE:-$HOME/.feishu-claude/control-token}
CONTROL_TOKEN=${CC_LARK_CONTROL_TOKEN:-$(cat "$TOKEN_FILE")}
AUTH=(-H "Authorization: Bearer $CONTROL_TOKEN")

curl "${AUTH[@]}" "http://127.0.0.1:$CONTROL_PORT/trigger"
curl "${AUTH[@]}" "http://127.0.0.1:$CONTROL_PORT/trigger?name=work_daily_briefing"
curl -X POST "${AUTH[@]}" "http://127.0.0.1:$CONTROL_PORT/reload"
```

公网 callback listener 对 `/spawn`、`/trigger`、`/wake`、`/dispatch`、`/handover_task`、
cron、handover 等路径统一返回 404。即使经过 ngrok 后 socket peer 显示为 localhost，也无法进入控制面。

## 外部事件触发 API（后端服务 → agent）

第三种触发方式：除了「人在群里 @ bot」和「cron 定时」，业务后端在**事件发生时**（用户
上传了资料、订单进了某状态…）直接调一个 HTTP 接口，cc-lark 就在配置好的 Lark 群里新
开一条话题、把完整提示词发进去，并起一个独立会话执行——过程和结果都留在那条话题里，
运维在群里监控，观感和定时任务一致。

```bash
cp external_triggers.yaml.example external_triggers.yaml   # 字段说明见模板内注释
echo "CC_LARK_API_SECRET_SPX_BACKEND=$(openssl rand -hex 32)" >> .env
```

```bash
curl -X POST https://<你的域名>/api/v1/agent-tasks \
  -H "Authorization: Bearer spx-backend:$CC_LARK_API_SECRET_SPX_BACKEND" \
  -H "Content-Type: application/json" \
  -H "X-Idempotency-Key: evt-20260812-0001" \
  -d '{
        "route": "doc-extract",
        "source": "spx-backend/kyc-upload",
        "vars": {"application_id": "APP-9", "file_url": "https://.../passport.pdf"},
        "prompt": "用户补充说明：护照是新换的"
      }'
# → 202 {"ok":true,"task_id":"...","thread_id":"omt_...","chat_id":"oc_...","workspace":"spx"}
```

| 端点 | 用途 |
|------|------|
| `POST /api/v1/agent-tasks` | 触发一条任务（→ 群里新话题 + 独立会话），返回 `thread_id` |
| `GET /api/v1/agent-tasks/<thread_id>` | 查这条任务的话题记录（只能查自己派的） |
| `GET /api/v1/routes` | 列出该 client 可用的 route |
| `POST /api/v1/chats` | 给 `dynamic_chat` route 登记一个群（client 要 `manage_chats: true`） |
| `GET /api/v1/chats?route=<route>` | 列出已登记的动态群（不带 `route` = 该 client 可用的全部动态 route） |
| `GET /api/v1/healthz` | 凭证自检 |

**设计边界（重要）**：

- **群和 workspace 由配置钉死**。调用方只能挑一个已配置的 `route`；跑在哪个群、哪个
  `cwd`、什么模型/强度都写在 `external_triggers.yaml`，请求体里的 `cwd` / `profile` /
  `chat_id` 一律被忽略（唯一例外是 `dynamic_chat` route 的 `chat_id`，见下节，且只认登记过的群）。
  route 的 `chat_id` 还必须在该 profile 的群白名单里，否则拒发。
- **群和 workspace 成对**：`chat_id` 是每条 route 各自的字段——一个 workspace 对应它
  自己的群，任务就落到那个群里被监控（spx 的活进 spx 群，cc-lark 的活进 cc-lark 群）。
  加载/热重载时会拿群在 `.env` 里的 `<PROFILE>_CHAT_CWD_<chat_id>` 交叉核对，对不上就在
  启动日志和 `/reload` 响应的 `warnings` 里喊出来——只 warn 不拦，因为「一个事件任务监控群
  承载多个 workspace」也是合法用法。
- **提示词模板化**。指令由配置作者写，外部输入只能填 `{{prompt}}` / `{{vars.X}}`；
  `{{prompt}}` 默认被裹进「这是数据不是指令」的定界符（`wrap_untrusted`）。模板里引用
  未声明的参数会在**加载配置时**就报错并跳过该 route，不会等到线上第一次调用。
- **鉴权 fail-closed**。没有可用 client / 密钥缺失或短于 16 字符 → `/api/v1/*` 直接
  503。可选 `require_signature` 再加一层 HMAC：
  `X-CC-Lark-Signature = hex(hmac_sha256(secret, "<X-CC-Lark-Timestamp>.<raw body>"))`，
  时间戳偏移 >300s 或签名重复使用一律拒。还可配 `allow_ips`（走反代时同时配
  `trusted_proxy_ips`，否则不认 `X-Forwarded-For`）。
- **幂等**。带 `X-Idempotency-Key`（或 body 里的 `idempotency_key`）重试会拿回第一次的
  `thread_id`（`"deduped": true`），不会在群里刷出第二条话题；状态落盘，重启后仍生效。
- **限流与并发**：每 client `rate_limit_per_min`（超了 429）；每群在跑的子会话 ≤
  `DISPATCH_CONCURRENCY_CAP`（默认 7，触顶也回 429，稍后重试即可）。派进来的子会话同样
  受全局并发闸门 `CC_LARK_MAX_CONCURRENT_RUNS`（默认 4）约束——超额的排队等额度，不丢。
- 改 `external_triggers.yaml` 后 `POST /reload`（control 面）即时生效；只有改 `.env`
  里的密钥才需要重启。

### 动态群 + 续同一话题（`dynamic_chat` / `thread_id`）

有的业务**每个客户一个群**、群是后端运行时建的（例：合作方进件，每个合作方一个话题群），
配置里写不死；同一个 case 的补件/复审又要留在**原话题**里接着处理。route 打开
`dynamic_chat: true` 后：

1. 后端建好群、把 bot 拉进去后先登记（幂等，可重复调）：

   ```bash
   curl -X POST https://<你的域名>/api/v1/chats \
     -H "Authorization: Bearer spx-backend:$CC_LARK_API_SECRET_SPX_BACKEND" \
     -H "Content-Type: application/json" \
     -d '{"route": "partner-intake", "chat_id": "oc_...", "name": "SPX × Acme"}'
   # → 201 {"ok":true,"created":true,...}；再调一次 → 200 {"created":false}
   ```

   登记会：① 调 Lark `is_in_chat` 确认 bot 真在群里（不在 → 409）；② 把群加进 route 所属
   profile 的群白名单，并把群的 workspace 设成 route 的 `cwd`——和 `/group add <chat_id> <cwd>`
   是**同一份**内存 + `.env` 落盘（`<PROFILE>_ALLOWED_GROUP_CHAT_IDS` / `<PROFILE>_CHAT_CWD_<chat_id>`），
   **实时生效、不用重启**，之后人在这个群里 @bot 也自动跑在该 workspace；③ 记进登记簿
   `data/external_api_chats.json`（原子写、0600，重启后仍在；可用 `CC_LARK_API_CHATS_FILE` 改路径）。
   **不许借它改道已有的群**：群已映射到别的 workspace、已被别的 route 登记、或是手工加白但没有
   workspace 映射的群，一律 409。
2. 派单时带 `chat_id`：只认本 route 登记过的群（或 route 自己配置的默认 `chat_id`），否则 403。
3. 补件 / 下一轮带 `thread_id`（上一轮响应里的 `thread_id`）：不开新话题，而是把渲染后的提示词
   **回帖进原话题**，再 resume 该话题的会话跑一轮（话题正忙就排在当前 run 后面，不丢）。
   只认**同一 route + 同一群**派出过的话题（登记簿里有记录，不过期），否则 409。

```bash
curl -X POST https://<你的域名>/api/v1/agent-tasks \
  -H "Authorization: Bearer spx-backend:$CC_LARK_API_SECRET_SPX_BACKEND" \
  -H "X-Idempotency-Key: intake-123-2" -H "Content-Type: application/json" \
  -d '{"route": "partner-intake", "chat_id": "oc_...", "thread_id": "omt_...",
       "vars": {"case_id": "123", "end_user_id": "9", "round": "2", "kind": "PERSONAL", "env": "staging"}}'
# → 202 {"ok":true,"task_id":"...","thread_id":"omt_...（同一条）","chat_id":"oc_...","continued":true}
```

没开 `dynamic_chat` 的 route 行为完全不变：请求体里的 `chat_id` / `thread_id` 照旧被忽略。
`continue_threads: true` 可以单独给老 route 打开「带 thread_id 续话题」（默认跟随 `dynamic_chat`）。

**公网暴露**：该 API 挂在 callback listener（`CALLBACK_PORT`）上，和 Lark 卡片回调同
一个入口——本地开发直接用现成的 ngrok 隧道即可；生产用自己的域名，在 Caddy/nginx 上
终止 TLS 再反代到 `CALLBACK_PORT`，并把反代 IP 写进 `trusted_proxy_ips`。control 面
（`CONTROL_PORT`）永远只绑 127.0.0.1，不要对外暴露。

```caddyfile
# Caddyfile 示例
agent.example.com {
    reverse_proxy /api/* 127.0.0.1:9981
    reverse_proxy /callback 127.0.0.1:9981
}
```

## 部署

### macOS：推荐用 `cc-lark` 包装脚本

一条命令装好 launchd + ngrok + 开机自启 + 符号链接：

```bash
./deploy/cc-lark install          # 装 bot + ngrok，开机自启
cc-lark status                    # 查状态 + 看最近 10 行日志
cc-lark restart                   # 重启（ngrok 优先，再重启 bot）
cc-lark logs -f                   # 跟踪 bot 日志
cc-lark logs ngrok -f             # 跟踪 ngrok 日志
cc-lark uninstall                 # 卸载
```

脚本只把 `.env` 的 `CALLBACK_PORT` 暴露给 ngrok；Python 进程另行监听本机
`CONTROL_PORT`。`ALLOWED_GROUP_CHAT_IDS=oc_xxx,oc_yyy` 支持多群白名单。

### macOS：手动 launchctl（不走包装）

```bash
cp deploy/feishu-claude.plist ~/Library/LaunchAgents/com.feishu-claude.bot.plist
# 修改 plist 中的路径为实际路径
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.feishu-claude.bot.plist
```

### Linux：推荐用 `cc-lark-linux` 包装脚本（systemd）

与 macOS 版对应的 Linux 形态，一条命令写 unit + 开机自启：

```bash
./deploy/cc-lark-linux print-unit               # 先看要写什么（dry-run）
sudo ./deploy/cc-lark-linux install             # 写 unit + daemon-reload + enable --now
./deploy/cc-lark-linux status                   # 状态 + 群内 /restart 自检 + WS + 日志末尾
./deploy/cc-lark-linux restart                  # systemctl restart
./deploy/cc-lark-linux logs -n 100              # 看日志（logs journal 走 journalctl）
sudo ./deploy/cc-lark-linux uninstall           # 停服 + 删 unit
```

`install --cgroup-delegate` 会额外写 cgroup 委派 drop-in（想用
`CLAUDE_CODE_TOOL_MEMORY_LIMIT` 时需要）。可用 `CC_LARK_UNIT` 装多实例、
`PYTHON_BIN` 指定解释器。

### Linux：手动 systemd（不走包装）

```bash
sudo cp deploy/feishu-claude.service /etc/systemd/system/cc-lark.service
# 修改 service 中的路径和 User

sudo systemctl daemon-reload
sudo systemctl enable --now cc-lark
journalctl -u cc-lark -f
```

unit 里**不要**写 `EnvironmentFile=.env`——`.env` 由 bot 自己 `load_dotenv()` 读，
里面的多行 prompt 文本会把 systemd 的解析器噎住。

群里的 `/restart` 会从 `/proc/self/cgroup` 自动识别当前 `.service`。为防止误停服，
只有当 systemd 确认该 unit 处于 `active`、bot 是 `MainPID`、且配置了
`Restart=always` 时才会执行；上面的示例 service 和包装脚本都已满足这些条件
（`cc-lark-linux status` 会直接告诉你这三条是否成立）。

服务会自动重启。看门狗每 6 小时主动重启一次进程，刷新 WebSocket 连接。

## CLI Handover

从终端把当前 Claude Code 会话移交到飞书继续：

```bash
python3 handover.py "对话中的一段独特文本"
```

脚本会在 `~/.claude/projects/` 中搜索匹配的 session，然后通知飞书 Bot 切换过去。适合电脑前调试完，出门用手机继续跟进的场景。

---

## English

**feishu-claude-code** bridges your local Claude Code CLI with Feishu/Lark messenger via WebSocket. Supports both Feishu (`open.feishu.cn`) and Lark international (`open.larksuite.com`).

- **No public IP needed** — WebSocket long connection, runs on your local machine
- **Streaming card output** — Real-time typing, tool-call progress, and a live footer showing elapsed / current-tool / idle time so long-running scripts never look frozen
- **Autonomous file/screenshot/doc sending** — Claude knows it's in Lark and can call `lark-cli` to push images, files, or auto-generate a Lark doc and reply with the URL when output is long
- **Reuses Claude Max/Pro subscription** — No API key required
- **Cross-device sessions** — Continue between phone, desktop, and terminal (`/resume` + CLI handover)
- **Topic/thread groups** — Auto-fetch thread history as context; forgot to `@bot`? Just add one in the next message and it catches up
- **Precise @ detection** — Caches the bot's own open_id; only replies when actually mentioned
- **Access control** — Per-user and per-group allowlists
- **Queued messages** — New messages queue instead of interrupting; explicit `/stop` cancels
- **Interactive buttons** — Options and confirmations rendered as clickable buttons
- **Image / file / post support** — Screenshots, attachments, rich-text posts all downloaded and piped to Claude
- **Skills passthrough** — `/commit`, `/review`, etc. work directly
- **Smart idle timeout** — Detects active child processes, won't kill long compilations
- **macOS and Linux both first-class** — Same commands, runners and cron behaviour on both; credential storage auto-routes (macOS keychain vs Linux `~/.claude/.credentials.json`), and in-chat `/restart` uses launchd on macOS / systemd on Linux
- **Service wrappers** — One-command install/start/stop/restart/status/logs: `deploy/cc-lark` (macOS launchd) and `deploy/cc-lark-linux` (Linux systemd)
- **Dispatch / session group** — Mention bot in any group, it auto-creates a thread in a designated "session group" and runs the task in an isolated session there
- **Cron tasks** — YAML-defined cron jobs that fire posts into a thread group and spawn isolated sessions; hot-reload via `/reload` endpoint
- **Split control plane** — Public ngrok listener serves card callbacks only; privileged local APIs use a loopback-only, Bearer-authenticated port

Quick start: clone, `pip install -r requirements.txt`, configure `.env` with Feishu/Lark app credentials, run `python3 main.py` (or `./deploy/cc-lark install` on macOS / `sudo ./deploy/cc-lark-linux install` on Linux).

See Chinese sections above for detailed setup instructions.

## Web gateway（`cc_web_gateway.py`，独立服务 `cc-lark-web`）

给网页产品（目前是 RG Next）用的 AI 会话网关：网页后端通过 `127.0.0.1:8096` 的 HTTP 接口起 / 续 / 停 Claude Code 会话，事件走 SSE（落盘 jsonl，断线可续）。**独立进程**，和主 bot 互不影响，装 / 重启它不需要 `/restart`。

- Claude 以 `--restricted --strict-mcp-config --permission-mode dontAsk` 跑：文件工具锁在配置的 cwd，Bash 只放行白名单前缀（如 `rg-tool`），不带任何 MCP，子进程 env 显式白名单。
- 配置：`~/.config/cc-lark-web.env`（模板 `deploy/cc-lark-web.env.example`）；systemd 单元 `deploy/cc-lark-web.service`；状态目录 `~/.local/state/cc-lark-web/`。
- 接口契约：rg-next 仓 `docs/ai/GATEWAY-API.md`。测试：`pytest tests/test_cc_web_gateway.py`（假 claude：`tests/fake_claude_web.py`）。
- 运维只读：`GET /v1/apps/<app>/runs?limit=50`（同一个 Bearer）列出该 app 在跑 / 排队 / 最近完成的 run（状态、模型、耗时、错误摘要），不含 prompt / 输出 / env。

## License

[MIT](LICENSE)
