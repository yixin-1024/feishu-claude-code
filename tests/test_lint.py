"""lint 和格式也算测试：全量测试绿 = 代码也是干净的。没装 ruff 就跳过（pip install -e '.[dev]'）。"""

import os
import shutil
import subprocess
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUFF = shutil.which("ruff", path=os.pathsep.join([os.path.dirname(sys.executable), os.environ.get("PATH", "")]))


@pytest.mark.skipif(not RUFF, reason="没装 ruff")
@pytest.mark.parametrize("args", [["check"], ["format", "--check"]], ids=["lint", "format"])
def test_ruff(args):
    r = subprocess.run(
        [RUFF, *args, "--no-cache", "."], cwd=REPO, capture_output=True, text=True, timeout=60, check=False
    )
    assert r.returncode == 0, (
        f"跑 `ruff {' '.join(args)}` 看详情，能自动修的加 --fix\n{r.stdout[-3000:]}{r.stderr[-500:]}"
    )
