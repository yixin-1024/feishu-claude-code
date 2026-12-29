"""消息附件下到哪个目录。

默认是系统临时目录。本机系统盘只有 48G，附件 7 天能攒 2G 多，所以数据盘在的时候改放数据盘
（2026-12-29）。目录名同时写在 isolation_guard.ATTACHMENT_DIRS 里（那个脚本用 `python3 -I`
单独跑，import 不到这里），独立空间靠它放行「只读本轮附件」；两边要一起改，有测试盯着。

  CC_LARK_ATTACHMENT_DIR  覆盖目录；填 /tmp 就退回老位置。填别的目录时独立空间里读不到附件。
"""

from __future__ import annotations

import os
import tempfile

DATA_DISK_DIR = "/mnt/data2/cc-lark/attachments"


def attachment_dir() -> str:
    """返回能写的附件目录；数据盘没挂上、建不了目录时退回系统临时目录。"""
    want = (os.getenv("CC_LARK_ATTACHMENT_DIR") or "").strip()
    if not want:
        # 上级目录不在 = 不是这台机器，或者数据盘没挂上：别在系统盘上凭空建一个
        if not os.path.isdir(os.path.dirname(DATA_DISK_DIR)):
            return tempfile.gettempdir()
        want = DATA_DISK_DIR
    try:
        os.makedirs(want, mode=0o700, exist_ok=True)
    except OSError:
        return tempfile.gettempdir()
    return want if os.access(want, os.W_OK | os.X_OK) else tempfile.gettempdir()


def sweep_dirs() -> list[str]:
    """清过期附件要扫的目录：现在用的 + 系统临时目录（老附件，以及退回去时下的）。"""
    return list(dict.fromkeys([attachment_dir(), tempfile.gettempdir()]))
