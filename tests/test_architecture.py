"""分层和依赖方向（说明见 docs/architecture.md）。

- 每个模块属于一层，只许 import 本层和下层；
- 整个仓库没有 import 环。函数体里的 import 一样算数：把 import 藏进函数只是让环在启动时
  不报错，依赖还在。真要用上层的东西，让上层注入（见 scheduler.ThreadDelivery）；
- 现存的例外写在下面的名单里，只许减少：名单里有、代码里已经没有的，测试也会红，提醒删掉；
- 准备删的功能单独列（PENDING_REMOVAL），不占层，也不许再有新的引用。
"""

import ast
import os
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

REPO = Path(__file__).parent.parent
PACKAGES = ("command_handlers", "external_watcher")  # external_watcher 待删，见 PENDING_REMOVAL

# 从下到上。新模块要登记到其中一层
LAYERS: dict[str, set[str]] = {
    "基础": {
        *("agent_alias", "ask_user", "auto_continue", "bg_tasks", "card_reader", "card_ui", "child_env"),
        *("claude_config_file", "claude_context", "codex_cli", "cron_store", "cwd_moves", "display_pages"),
        *("feishu_post", "handover_store"),
        *("hot_restart", "isolation_guard", "lark_keepalive", "lark_md", "lark_slim", "log_util", "model_aliases"),
        *("outbox", "passthrough", "pending_start", "proc_children", "process_exit", "quota_format", "resume_store"),
        *("run_host", "runner_errors", "server_stats", "session_branch", "session_journal", "task_results"),
        *("task_routes", "tg_context", "tg_md"),
        *("workspace_isolation", "workspaces"),
    },
    "配置": {"bot_config", "compact_window", "group_allowlist", "tg_allowlist", "user_acl"},
    "平台客户端 / runner": {
        # 平台客户端
        *("card_confirm", "card_kit", "card_pusher", "card_security", "feishu_client", "run_card", "telegram_client"),
        # 各后端
        *("agent_runner", "agy_runner", "claude_pty", "claude_runner", "codex_app_server", "codex_runner"),
        *("grok_runner", "kiro_runner", "maka_runner", "mimo_runner"),
        *("opencode_runner", "pi_rpc", "pi_runner", "qoder_runner"),
        # 后端账号和额度
        *("account_switcher", "agy_account_switcher", "claude_quota", "codex_account_switcher", "codex_quota"),
    },
    "会话与调度": {
        *("all_autorefresh", "bot_instance", "codex_quota_watcher", "external_api", "inbox_watcher", "lark_prompts"),
        *("peer_transcripts", "quota_watcher", "run_control", "runtime", "scheduler", "session_store"),
        "thread_context",
    },
    "命令": {"commands", "command_handlers"},  # 包里的模块都算
    "分发": {"dispatcher"},
    "入口": {
        *("http_server", "main", "telegram_gateway"),
        # 单独运行的小程序
        *("cc_mcp_server", "cc_web_gateway", "claude_session_mirror", "handover", "lark_notif_forwarder"),
        "migrate_sessions",
    },
}

# (下层模块, 上层模块)。现在一条都没有，别往里加
ALLOWED_UPWARD: set[tuple[str, str]] = set()

# 没在用、等着删的功能：不算进任何一层，只查还有谁在引用它们。引用只许减少，
# 删掉一块就把它从这里去掉
PENDING_REMOVAL: dict[str, set[str]] = {
    "trinity": {"trinity_dispatch", "permissions", "ticket_store"},
    "dots": {"dots_runner", "dots_driver"},
    "external_watcher": {
        *("run_external_watcher", "external_watcher.config", "external_watcher.dispatcher_bridge"),
        *("external_watcher.feishu_im_pb2", "external_watcher.lark_user_api", "external_watcher.session_manager"),
        *("external_watcher.state", "external_watcher.thread_context", "external_watcher.watcher"),
    },
}
PENDING_REFERENCES = {
    ("dispatcher", "trinity_dispatch"),
    ("agent_runner", "dots_runner"),
    ("command_handlers.usage_pages", "dots_runner"),
    ("dispatcher", "dots_runner"),
    ("main", "dots_runner"),
    ("main", "external_watcher.watcher"),
}

# 后端之间不互相依赖；共用的东西放到下层模块。claude / codex / pi 各由两个文件组成，不算
RUNNER_PARTS = {("claude_runner", "claude_pty"), ("codex_runner", "codex_app_server"), ("pi_runner", "pi_rpc")}
# 历史原因：这几个后端借用 claude_runner 里的小工具（跑回调、查子进程、拼 MCP 配置）
ALLOWED_RUNNER_PEERS = {
    (runner, "claude_runner")
    for runner in ("agy_runner", "grok_runner", "kiro_runner", "maka_runner", "pi_runner", "qoder_runner")
}


# ── 依赖图 ────────────────────────────────────────────────────────────────


def _modules() -> dict[str, Path]:
    files = [*REPO.glob("*.py"), *(f for pkg in PACKAGES for f in (REPO / pkg).rglob("*.py"))]
    return {".".join(f.relative_to(REPO).with_suffix("").parts).removesuffix(".__init__"): f for f in files}


MODULES = _modules()


def _imported(node: ast.AST, importer: str) -> set[str]:
    """一条 import 语句指向的本仓库模块。`from 包 import 模块` 算到模块上。"""
    if isinstance(node, ast.Import):
        names = [alias.name for alias in node.names]
    elif isinstance(node, ast.ImportFrom):
        base = node.module or ""
        if node.level:
            package = importer.split(".") if MODULES[importer].name == "__init__.py" else importer.split(".")[:-1]
            package = package[: len(package) - node.level + 1]
            base = ".".join([*package, base]).strip(".")
        names = [f"{base}.{alias.name}" for alias in node.names]
    else:
        return set()
    out = set()
    for name in names:
        while name and name not in MODULES:
            name = name.rpartition(".")[0]
        if name and name != importer:
            out.add(name)
    return out


def _runtime_nodes(tree: ast.AST):
    """全部节点（含函数体里的），跳过只给类型检查看的 `if TYPE_CHECKING:`。"""
    for child in ast.iter_child_nodes(tree):
        if isinstance(child, ast.If) and "TYPE_CHECKING" in ast.unparse(child.test):
            continue
        yield child
        yield from _runtime_nodes(child)


def _graph() -> dict[str, set[str]]:
    graph = defaultdict(set)
    for name, path in MODULES.items():
        graph[name] = set()
        for node in _runtime_nodes(ast.parse(path.read_text(encoding="utf-8"))):
            graph[name] |= _imported(node, name)
    return dict(graph)


GRAPH = _graph()
PENDING = {module for members in PENDING_REMOVAL.values() for module in members}
RANK = {module: i for i, members in enumerate(LAYERS.values()) for module in members}


def _rank(module: str) -> int:
    return RANK["command_handlers"] if module.startswith("command_handlers.") else RANK[module]


def _find_cycle(graph: dict[str, set[str]]) -> list[str]:
    """随便一个环（[a, b, …, a]）；没有就是空表。"""
    done: set[str] = set()

    def visit(module: str, path: list[str]) -> list[str]:
        if module in path:
            return [*path[path.index(module) :], module]
        if module in done:
            return []
        for dep in sorted(graph[module]):
            if found := visit(dep, [*path, module]):
                return found
        done.add(module)
        return []

    for module in sorted(graph):
        if found := visit(module, []):
            return found
    return []


# ── 规则 ──────────────────────────────────────────────────────────────────


def test_every_module_belongs_to_exactly_one_layer():
    listed = [m for members in LAYERS.values() for m in members]
    assert len(listed) == len(set(listed)), "有模块登记了两层"
    assert not PENDING & set(listed), "待删的模块不该再占一层"
    actual = {m for m in MODULES if not m.startswith("command_handlers.")} - PENDING
    assert actual - set(listed) == set(), "新模块还没登记到 LAYERS"
    assert set(listed) - actual == set(), "LAYERS 里有已经不存在的模块"


def test_no_module_imports_a_higher_layer():
    layer_names = list(LAYERS)
    kept = {m: deps - PENDING for m, deps in GRAPH.items() if m not in PENDING}
    upward = {(m, dep) for m, deps in kept.items() for dep in deps if _rank(dep) > _rank(m)}
    new = [
        f"{m}（{layer_names[_rank(m)]}）→ {d}（{layer_names[_rank(d)]}）" for m, d in sorted(upward - ALLOWED_UPWARD)
    ]
    assert not new, "下层 import 了上层：把共用的定义往下挪，或者由上层注入回调\n" + "\n".join(new)
    assert not ALLOWED_UPWARD - upward, "这些例外已经不存在了，从 ALLOWED_UPWARD 里删掉"


def test_features_pending_removal_gain_no_new_users():
    assert set(MODULES) >= PENDING, "已经删掉的模块，从 PENDING_REMOVAL 里去掉"
    references = {(m, dep) for m, deps in GRAPH.items() if m not in PENDING for dep in deps & PENDING}
    assert not references - PENDING_REFERENCES, "这个功能准备删了，别再引用它"
    assert not PENDING_REFERENCES - references, "这些引用已经没了，从 PENDING_REFERENCES 里删掉"


def test_no_import_cycles():
    assert not (cycle := _find_cycle(GRAPH)), "import 成环：" + " → ".join(cycle)


def test_runners_do_not_depend_on_each_other():
    runners = {m for m in MODULES if m.endswith("_runner") and m != "agent_runner"}
    runners |= {part for _, part in RUNNER_PARTS}
    peers = {(m, d) for m in runners for d in GRAPH[m] & runners} - RUNNER_PARTS
    assert not peers - ALLOWED_RUNNER_PEERS, "后端之间新加了依赖，共用的放到下层模块"
    assert not ALLOWED_RUNNER_PEERS - peers, "这些例外已经不存在了，从 ALLOWED_RUNNER_PEERS 里删掉"


def test_the_checks_notice_hidden_imports():
    """自检：函数体里的 import、包内模块、相对 import 都要算进依赖。"""
    tree = ast.parse("def f():\n    from command_handlers import sessions\n    import bot_config as c\n")
    found = set().union(*(_imported(n, "log_util") for n in _runtime_nodes(tree)))
    assert found == {"command_handlers.sessions", "bot_config"}
    relative = ast.parse("from .registry import x").body[0]
    assert _imported(relative, "command_handlers.overview") == {"command_handlers.registry"}
    assert _find_cycle({"a": {"b"}, "b": {"c"}, "c": {"b"}}) == ["b", "c", "b"]


def test_main_hands_the_scheduler_real_dispatcher_functions():
    """注入的接线只在 main 启动时执行一次，名字写错平时测不到。main 一 import 就改 SDK 的全局，放子进程里。"""
    code = (
        "import dataclasses, inspect, main\n"
        "d = main._thread_delivery()\n"
        "fns = {f.name: getattr(d, f.name) for f in dataclasses.fields(d)}\n"
        "assert not inspect.iscoroutinefunction(fns.pop('is_duplicate_event'))\n"
        "assert all(inspect.iscoroutinefunction(fn) for fn in fns.values()), fns\n"
    )
    r = subprocess.run(
        [sys.executable, "-c", code],
        check=False,
        cwd=REPO,
        env=dict(os.environ),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r.returncode == 0, r.stderr[-2000:]
