"""Serialize cc-lark's updates to Claude Code's shared user configuration."""

import fcntl
import json
import os
import tempfile
from collections.abc import Callable
from pathlib import Path


def update_config(path: str, mutate: Callable[[dict], bool]) -> bool:
    """Update an existing object. Leave missing, invalid or unchanged config untouched."""
    target = Path(path)
    # The config inode changes on replace. Both bot writers must lock a stable
    # sidecar across the entire read/modify/write, not just the final rename.
    with open(f"{target}.cc-lark.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with target.open(encoding="utf-8") as src:
            config = json.load(src)
        if not isinstance(config, dict):
            raise ValueError("expected a JSON object")
        if not mutate(config):
            return False
        # Never share a staging file. A second open writer could otherwise
        # continue writing to the published file even after os.replace().
        staging = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=target.parent, prefix=target.name + ".", delete=False
            ) as tmp:
                staging = Path(tmp.name)
                json.dump(config, tmp, indent=2, ensure_ascii=False)
            os.replace(staging, target)
        finally:
            if staging is not None:
                staging.unlink(missing_ok=True)
        return True
