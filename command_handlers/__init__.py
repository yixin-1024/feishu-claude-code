"""斜杠命令的实现，按职责分模块；入口是仓库根的 commands.py。

加一条命令：在对应模块里写一个收 CommandContext 的 async 函数，用 `@command(...)` 登记
（名字、别名、免排队、管理员限制、帮助文本都写在那一处），再把它放进 help_page.LAYOUT；
新开的模块还要列进 commands.COMMAND_MODULES。漏了哪一步，tests/test_command_registry.py 会红。

模块之间一律 `from command_handlers import claude_usage` 再 `claude_usage.get_usage(...)`，
不要 `from command_handlers.claude_usage import get_usage`：前者在调用时才取函数，测试打在
定义处的补丁对所有调用方都生效；后者会留一份旧引用，补丁静默失效。
（同一个测试文件会检查这条。）
"""
