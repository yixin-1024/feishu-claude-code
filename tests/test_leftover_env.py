"""已经删掉的功能，旧 .env 里残留的键必须无害：照常启动，不报错，也不影响 profile。"""

import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).parent.parent
LEFTOVERS = {
    # trinity
    "ENABLE_TRINITY": "true",
    "ALPHA_ROLE": "yushitai",
    "ALPHA_COURT_CHAT_ID": "oc_court",
    "BOSS_OPEN_ID": "ou_boss",
    "YUSHITAI_OPEN_ID": "ou_yushitai",
    # dots
    "DOTS_NAME": "x",
    "DOTS_FOLLOW": "1",
    "ALPHA_DOTS_ROOM_ID": "room",
}
SCRIPT = """
import dataclasses, json, main, bot_config
print(json.dumps([dataclasses.asdict(p) for p in bot_config.PROFILES], default=repr, sort_keys=True))
"""


def _load_profiles(home: Path, extra: dict[str, str]) -> list[dict]:
    env = {k: os.environ[k] for k in ("PATH", "LANG") if k in os.environ}
    env |= {"HOME": str(home), "PROFILES": "alpha", "ALPHA_APP_ID": "cli_alpha", "ALPHA_APP_SECRET": "secret"}
    env |= {"PYTEST_CURRENT_TEST": "leftover", "ALPHA_PLATFORM": "lark"}  # 前者让 bot_config 不用 .env 盖过这些值
    run = subprocess.run(
        [sys.executable, "-c", SCRIPT],
        cwd=REPO,
        env=env | extra,
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout.splitlines()[-1])


def test_leftover_keys_change_nothing(tmp_path):
    clean, dirty = _load_profiles(tmp_path, {}), _load_profiles(tmp_path, LEFTOVERS)
    assert clean == dirty
    assert clean[0]["name"] == "alpha"
