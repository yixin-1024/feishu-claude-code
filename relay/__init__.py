"""分发层的各个环节，一个模块管一件事。

`dispatcher` 收到事件、判断归谁之后交给这里；谁依赖谁是单向的，没有环（tests/test_architecture.py）：

    dispatcher → card_actions / interject / takeover / followups / tasks → batches / spawning / wakeups
               → messages → session_commands / restarting → run_entry → run_core
               → finishing / retries / asking → live_card → run_state → recovery / run_view / …

模块之间一律写 `模块.名字()`，不 `from 模块 import 名字`：测试在定义处打桩，所有调用方都会用到。
下层要通知上层时由上层来登记（例：`run_entry.AFTER_RUN`）。
"""
