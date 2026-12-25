# 架构

一个常驻进程，把聊天平台（飞书 / Lark、Telegram）上的消息交给本机的命令行 agent 跑，再把过程和结果写回卡片。
下面说的分层由 `tests/test_architecture.py` 检查，改了代码这里对不上时以测试为准。

## 分层

只许依赖本层和下层，整个仓库没有 import 环（函数里的 import 也算）。

| 层 | 管什么 | 主要模块 |
|---|---|---|
| 入口 | 进程启动、收外部请求 | `main`、`http_server`、`telegram_gateway`，以及单独运行的小程序（如 `cc_mcp_server`） |
| 分发 | 一条消息从收到到回完的全过程、卡片按钮、派活 | `dispatcher`、`relay/` |
| 命令 | `/xxx` 斜杠命令 | `commands`、`command_handlers/` |
| 会话与调度 | 会话存储、并发闸门、定时任务、长连接、后台监控、系统提示 | `session_store`、`bot_instance`、`run_control`、`scheduler`、`runtime`、`lark_prompts` |
| 平台客户端 / runner | 和聊天平台、各 agent CLI、它们的账号打交道 | `feishu_client`、`telegram_client`、`agent_runner`、`*_runner`、`*_account_switcher` |
| 配置 | profile、环境变量、各种名单 | `bot_config`、`user_acl`、`group_allowlist` |
| 基础 | 不懂业务的工具和落盘小模块 | `log_util`、`card_ui`、`model_aliases`、`runner_errors`、`run_host`、`resume_store` |

下层要用上层的东西时，不要反过来 import（藏进函数里也算），两种办法：

- **下沉**：共用的定义挪到下层。例：模型别名在 `model_aliases`，配置、runner、命令都用它。
- **注入**：下层声明需要什么，由 `main` 启动时传进来，或由上层模块来登记。例：定时唤醒到点后要把活送进话题，
  `scheduler.ThreadDelivery` 列出要哪几个动作，`main` 用 `relay` 里的函数填上；`qoder_runner` 把实时模型表登记到 `model_aliases`。

`command_handlers/` 里还有一条约定（模块之间怎么互相调用、为什么），写在包的说明里。

## 一条消息怎么走

1. **收**：Lark 走 `runtime` 起的长连接，Telegram 走 `telegram_gateway` 的长轮询，并翻成同样形状的事件。两边都交给 `dispatcher.handle_message_async`。
2. **挡**：去重 → 群白名单 → 人员名单（`user_acl`）→ 群里要 @ 到本 bot。没权限的不回话。
3. **快路径**：`/stop`、`/restart` 和只读命令不排队，当场处理。
4. **排队**：同一个会话一次只跑一个任务。前面的任务还在跑时，支持插话的后端直接把消息送进正在跑的进程，否则等会话锁。
5. **命令还是任务**：是登记过的命令就由 `commands.handle_command` 查表执行；其余当作给 agent 的话。
6. **跑**：补上话题上下文，发一张占位卡片，过全机并发闸门（`run_control.RUN_GATE`），再由 `agent_runner.run_agent` 按 runner 分给对应后端。
7. **回**：后端通过回调报正文、工具调用和用量，`relay.live_card` 边跑边刷卡片，结束后由 `relay.finishing` 写成收尾卡，并把会话 ID 和用量存进 `session_store`。

定时任务、自动唤醒、派出去的子任务也从第 6 步进来，只是消息由 `scheduler` 或 `relay` 自己构造（`relay.wakeups`、`relay.spawning`）。

## 分发层里面

`dispatcher` 只管收：去重、查权限、当场答掉不用排队的命令、决定插话还是排队，然后交给 `relay/` 里的某个模块。依赖从上往下，没有环：

| 环节 | 模块 |
|---|---|
| 收到点击 | `card_actions` |
| 派活和唤醒 | `takeover`（重启后接着来）、`followups`（往已有话题追加）、`tasks`（派活、移交）、`batches`（一批子任务的收口）、`spawning`（开新会话）、`wakeups`（把一句话投进话题） |
| 消息变成一轮任务 | `interject`（插话、改道、撤回）、`messages`（取正文、拼上下文）、`session_commands`、`command_cards` |
| 跑一轮的入口 | `run_entry`（各道闸门）、`restarting`（`/restart`） |
| 跑一轮 | `run_core`（主线）、`retries`（失败了还能不能再来）、`finishing`（收尾卡、存会话）、`asking`（提问卡）、`live_card`（运行中的卡片）、`run_state`（这一轮的状态） |
| 零件 | `stopping`（`/stop`）、`recovery`（认错误、选号选模型、续跑提示）、`run_view`（卡片版式）、`run_text`、`tool_trace`、`run_metrics`、`resume_records`、`shared`（事件循环、bot 表、重启闸门） |

一轮任务的状态全在一个 `run_state.Run` 里，各阶段都拿着它：准备（`run_core`）→ 调 agent，后端的回调由 `live_card.LiveCard` 接住、改 `run.shown`、刷卡片 → 报错就挨个问 `retries` 里的补救办法，有一个接手就再来一次 → `finishing` 写结果或报错。热重启交接的卡片内容就是 `run.shown` 的 `snapshot()` / `restore()`。加一种补救 = 在 `retries` 写一个函数，再列进 `recover`。

卡片按钮从长连接、HTTP、Telegram 三处进来，验过签名和权限后都交给 `card_actions` 里的处理函数。切账号的按钮都走 `card_actions.press_switch_usage`，只有管理员能切。

下层要通知上层时由上层来登记：一轮跑完，`run_entry.AFTER_RUN` 里登记过的函数会被叫到（`batches` 靠它替重启前派出的子任务交差）。

## 热重启

`/restart` 换上新代码，正在跑的任务不停：

1. **托管**：claude（print 模式）、codex（app-server）、agy、pi 的进程不直接挂在 bot 下，中间隔着一层托管壳（`run_host`）：输出落文件，输入走 socket，bot 换代码时它不受影响。
2. **预检**：先在子进程里用新代码 import 一遍主要模块，起不来就不重启。
3. **打包**：每个 runner 在能交接的时刻通过 `hot_snapshot()` 给出自己的状态，连同卡片进度写成交接文件。
4. **换代码**：`execv` 原地换成新进程，PID 不变。
5. **接管**：新进程在连上聊天平台之前读交接文件，把 `adopt` 传给对应 runner，接着读输出、刷同一张卡。

接不了的（没托管的后端、还在排队的）先中断并记下来（`resume_store`），启动后由 `scheduler` 自动续跑。`/restart cold` 全部走这条路。

## 加一个 runner

以 `foo` 为例：

1. `foo_runner.py`：写 `run_foo(...)`，签名和回调照着现有后端，返回 `(正文, 会话 ID, 是否换了新会话)`。报错能不能重试用 `runner_errors` 判断。
2. `agent_runner.run_agent`：加一个分支，把 profile 的配置传过去。
3. `bot_config`：`RUNNERS`、`Profile` 的字段和读取（多 profile、单 profile 两处）、`is_model_compatible_with_runner`。
4. `session_store.set_runner`：需要的话加名字的别的写法。
5. `model_aliases`：模型别名，后端专属的用 `foo-` 前缀。
6. `command_handlers/`：`model_panel`（`/runner` 按钮、默认模型、`/model` 面板）、`effort_levels`（有推理强度的话）、`usage_pages`（`/usage` 那一页）、`session_status`（`/status`）。
7. `lark_prompts`（运行时约束那段提示）和 `agent_alias`（派活时的叫法）。
8. 要支持热重启：用 `run_host.spawn` 起进程，实现 `hot_snapshot` 和 `adopt`。
9. 测试：`tests/test_architecture.py` 里登记所在层，`tests/test_command_snapshots.py` 的 `RUNNERS` 加上它，再写后端自己的测试。

## 加一条命令

1. 在 `command_handlers/` 对应的模块里写处理函数，用 `@command(...)` 登记名字、别名、帮助文本、能不能免排队、是否只给管理员用。
2. 把它放进 `command_handlers/help_page.py` 的 `LAYOUT`。
3. 新开的模块要列进 `commands.COMMAND_MODULES`。
4. 在 `tests/test_command_snapshots.py` 加几条用例，重新生成快照，看 diff 是不是只多了这条命令。

漏了第 2、3 步 `tests/test_command_registry.py` 会红。
