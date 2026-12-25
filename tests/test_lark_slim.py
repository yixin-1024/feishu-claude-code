"""lark_oapi 只加载用得到的业务域：用到的都在、没用到的随时补得上、出问题退回整包。

裁剪要赶在第一次 import 之前，而测试进程里 SDK 早就整包加载过了，所以都在子进程里验。"""

import ast
import json
import os
import re
import subprocess
import sys
import textwrap

import pytest

import lark_slim

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _run(body: str, **env) -> dict:
    code = "import json, sys\nout = {}\n" + textwrap.dedent(body) + "\nprint(json.dumps(out))\n"
    r = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        env={**os.environ, "CC_LARK_LARK_SLIM": "1", **env},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert r.returncode == 0, r.stderr[-3000:]
    return json.loads(r.stdout.splitlines()[-1])


def test_slim_import_works_and_loads_the_rest_on_demand():
    out = _run(
        """
        import lark_slim
        out["note"] = lark_slim.install()
        out["modules"] = sum(m.startswith("lark_oapi") for m in sys.modules)
        import lark_oapi as lark
        c = lark.Client.builder().app_id("x").app_secret("y").build()
        out["hire_before"] = "lark_oapi.api.hire" in sys.modules
        # 没留下的业务域：直接用、直接 import 都行，拿到的是真的
        out["drive"] = callable(c.drive.v1.file.alist)
        from lark_oapi.api.hire.v1 import GetJobRequest
        out["hire"] = GetJobRequest.builder().job_id("j").build().uri
        import lark_oapi.api.docx.v1 as docx
        out["docx"] = hasattr(docx, "CreateDocumentRequest")
        try:
            c.drive.v9
        except AttributeError:
            out["missing"] = "AttributeError"
        """
    )
    assert out["note"].startswith("只加载")
    assert out["modules"] < 2000, "整包是一万多个"
    assert out["hire_before"] is False
    assert out["drive"] is True and "hire" in out["hire"] and out["docx"] is True
    assert out["missing"] == "AttributeError"


def test_bot_modules_import_on_top_of_it():
    """按 main.py 的顺序把整个 bot 导入一遍，SDK 仍是裁剪过的。"""
    out = _run(
        """
        import main
        out["note"] = main._LARK_SDK_NOTE
        out["modules"] = sum(m.startswith("lark_oapi") for m in sys.modules)
        """
    )
    assert out["note"].startswith("只加载")
    assert out["modules"] < 2000


@pytest.mark.parametrize(
    ("setup", "env", "note"),
    [
        ("lark_slim._check = lambda: 1 / 0", {}, "ZeroDivisionError"),
        ("lark_slim._HANDLER = 'nope'", {}, "NameError"),
        ("lark_slim.TESTED_VERSION = '9.9'", {}, "9.9"),
        ("", {"CC_LARK_LARK_SLIM": "0"}, "已关闭"),
        ("import lark_oapi", {}, "整包加载过了"),
    ],
)
def test_falls_back_to_the_full_sdk(setup, env, note):
    out = _run(
        f"""
        import lark_slim
        {setup}
        out["note"] = lark_slim.install()
        import lark_oapi as lark
        from lark_oapi.api.im.v1 import CreateMessageRequest
        c = lark.Client.builder().app_id("x").app_secret("y").build()
        out["real"] = type(c.hire).__module__
        out["event"] = callable(lark.EventDispatcherHandler.builder("", "").register_p2_drive_file_edit_v1)
        out["finders"] = [type(f).__name__ for f in sys.meta_path]
        """,
        **env,
    )
    assert note in out["note"]
    assert out["real"] == "lark_oapi.api.hire.service", "要是真的整包，不是占位"
    assert out["event"] is True and "_Finder" not in out["finders"]


def test_everything_the_repo_uses_is_kept():
    """仓库里新用到一个业务域就要加进 KEEP：事件注册不加会在连接时报错，接口调用不加会在第一次用时卡一下。"""
    used: dict[str, set[str]] = {}
    for base, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in ("tests", "data", "node_modules") and not d.startswith((".", "_"))]
        for name in files:
            if not name.endswith(".py") or name == "lark_slim.py":
                continue
            path = os.path.join(base, name)
            with open(path, encoding="utf-8") as f:
                src = f.read()
            found = set(re.findall(r"\bclient\.([a-z_]+)\.v\d+\.", src))
            found |= set(re.findall(r"\.register_p2_([a-z]+)_\w+_v\d", src))
            for node in ast.walk(ast.parse(src)):
                mods = [node.module or ""] if isinstance(node, ast.ImportFrom) else []
                mods += [a.name for a in node.names] if isinstance(node, ast.Import) else []
                found |= {m.split(".")[2] for m in mods if m.startswith("lark_oapi.api.")}
            for domain in found:
                used.setdefault(domain, set()).add(os.path.relpath(path, ROOT))
    assert {"im", "contact", "cardkit", "speech_to_text"} <= set(used), "扫描规则坏了"
    extra = {d: sorted(f) for d, f in used.items() if d not in lark_slim.KEEP}
    assert not extra, f"把这些加进 lark_slim.KEEP：{extra}"


def test_check_registers_the_same_events_as_runtime():
    def events(path):
        with open(os.path.join(ROOT, path), encoding="utf-8") as f:
            return set(re.findall(r"\.(register_p\d_\w+)\(", f.read()))

    assert events("runtime.py") == events("lark_slim.py")


def test_tested_version_matches_the_pin():
    with open(os.path.join(ROOT, "requirements.txt"), encoding="utf-8") as f:
        assert f"lark-oapi=={lark_slim.TESTED_VERSION}" in f.read()
