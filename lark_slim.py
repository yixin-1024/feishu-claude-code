"""只加载 lark_oapi 里用得到的那几个接口包。

`import lark_oapi` 会把全部 60 个业务域（招聘、人事、考勤……）的一万多个模块都读进来：130MB
内存、3~4 秒，热重启停收消息的几秒基本都花在这。bot 只用 im / contact / cardkit /
speech_to_text。

做法：导入 SDK 的这一小段时间里，给用不到的业务域塞占位模块；导入完就把占位全撤掉。所以
- `from lark_oapi.api.drive.v1 import X` 以后照样能写，那时才真的去读 drive；
- `client.drive.v1...` 也能用，第一次访问时才加载；
- 只有注册用不到的业务域的事件（register_p2_drive_...）不行，会 NameError。要用就把那个域加进
  KEEP，tests/test_lark_slim.py 会扫仓库提醒。

装完立刻自检（建客户端、注册 runtime 用的那些事件、真解析一条消息）。自检不过、SDK 版本和验证
过的不一样、或 CC_LARK_LARK_SLIM=0，都退回整包导入，只是慢一点、占得多一点。
"""

from __future__ import annotations
import __future__

import importlib
import importlib.abc
import importlib.machinery
import importlib.metadata
import json
import os
import sys
import types
from typing import ClassVar

KEEP = frozenset({"im", "contact", "cardkit", "speech_to_text"})

# 验证过的 SDK 版本（requirements.txt 钉的就是它）。升级 SDK 时跑一遍 tests/test_lark_slim.py 再改这里
TESTED_VERSION = "1.7.1"

_API = "lark_oapi.api"
_HANDLER = "lark_oapi.event.dispatcher_handler"


def _domain(fullname: str) -> str:
    """lark_oapi.api.hire.v1.processor → hire；不是业务域返回空串。"""
    parts = fullname.split(".")
    return parts[2] if len(parts) > 2 and parts[:2] == ["lark_oapi", "api"] else ""


class _LazyService:
    """Client 上用不到的业务域：第一次访问才加载真的 service，之后和真的一样。"""

    _cc_module = ""

    def __init__(self, config):
        self._cc_config = config

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        cls = getattr(importlib.import_module(self._cc_module), type(self).__name__)
        self.__dict__.update(vars(cls(self._cc_config)))
        return getattr(cls, name) if name not in self.__dict__ else self.__dict__[name]


class _Placeholder(types.ModuleType):
    __path__: ClassVar[list] = []

    def __getattr__(self, name: str):
        if name.startswith("__") or not self.__name__.endswith(".service"):
            raise AttributeError(name)
        return type(name, (_LazyService,), {"_cc_module": self.__name__})


class _LazyAnnotations(importlib.machinery.SourceFileLoader):
    """dispatcher_handler 的函数注解里写了几百个事件类型，定义函数时就要求值。按延迟注解编译，
    用不到的那些类型不存在也没关系（SDK 自己从不读这些注解）。"""

    def get_code(self, fullname):
        path = self.get_filename(fullname)
        flags = __future__.annotations.compiler_flag
        return compile(self.get_data(path), path, "exec", flags=flags, dont_inherit=True)


class _Finder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def __init__(self):
        self.made: list[str] = []

    def find_spec(self, fullname, path=None, target=None):
        domain = _domain(fullname)
        if domain and domain not in KEEP:
            return importlib.machinery.ModuleSpec(fullname, self, is_package=True)
        if fullname == _HANDLER:
            real = importlib.machinery.PathFinder.find_spec(fullname, path)
            if real is not None and real.origin:
                real.loader = _LazyAnnotations(fullname, real.origin)
            return real
        return None

    def create_module(self, spec):
        self.made.append(spec.name)
        return _Placeholder(spec.name)

    def exec_module(self, module):
        module.__all__ = []


def _drop_placeholders(names: list[str]) -> None:
    """占位只在导入期间有用：撤掉以后，再 import 这些包走的就是正常路径。"""
    api, sdk = sys.modules[_API], sys.modules["lark_oapi"]
    for name in names:
        module = sys.modules.pop(name, None)
        domain = _domain(name)
        if name == f"{_API}.{domain}":
            for holder in (api, sdk):
                if holder.__dict__.get(domain) is module:
                    delattr(holder, domain)


def _check() -> None:
    """bot 用到的都在、能用。缺什么在这里抛出来。"""
    import lark_oapi as lark
    import lark_oapi.ws.client
    from lark_oapi.api.cardkit.v1 import model as cardkit
    from lark_oapi.api.contact.v3 import BatchUserRequest
    from lark_oapi.api.im.v1 import model as im
    from lark_oapi.api.speech_to_text.v1 import model as speech
    from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse

    for module, names in (
        (im, "CreateMessageRequest ReplyMessageRequest PatchMessageRequest ListMessageRequest GetMessageRequest"),
        (im, "GetMessageResourceRequest CreateImageRequest CreateFileRequest CreateMessageReactionRequest"),
        (im, "P2ImMessageReceiveV1"),
        (cardkit, "CreateCardRequest ContentCardElementRequest SettingsCardRequest CreateCardElementRequest"),
        (speech, "FileRecognizeSpeechRequest"),
    ):
        for name in names.split():
            getattr(module, name)

    client = lark.Client.builder().app_id("x").app_secret("x").build()
    for call in (
        client.im.v1.message.acreate,
        client.im.v1.message.apatch,
        client.im.v1.message_resource.aget,
        client.im.v1.chat_members.ais_in_chat,
        client.contact.v3.user.batch,
        client.cardkit.v1.card.acreate,
        client.speech_to_text.v1.speech.afile_recognize,
    ):
        assert callable(call)
    assert BatchUserRequest.builder() and P2CardActionTriggerResponse({})
    assert lark.ws.Client is lark_oapi.ws.client.Client

    seen: list = []
    handler = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(seen.append)
        .register_p2_im_message_recalled_v1(seen.append)
        .register_p2_card_action_trigger(lambda _e: None)
        .register_p2_im_message_message_read_v1(seen.append)
        .register_p2_im_message_reaction_created_v1(seen.append)
        .register_p2_im_message_reaction_deleted_v1(seen.append)
        .register_p1_customized_event("message", seen.append)
        .build()
    )
    event = {
        "schema": "2.0",
        "header": {"event_type": "im.message.receive_v1", "event_id": "e", "app_id": "x"},
        "event": {"sender": {"sender_id": {"open_id": "ou"}}, "message": {"message_id": "om_check"}},
    }
    handler._do_without_validation(json.dumps(event).encode())
    assert seen[0].event.message.message_id == "om_check"
    assert seen[0].event.sender.sender_id.open_id == "ou"


def _forget_sdk() -> None:
    for name in [m for m in sys.modules if m == "lark_oapi" or m.startswith("lark_oapi.")]:
        del sys.modules[name]


def install() -> str:
    """在第一次 import lark_oapi 之前调。返回一句说明（main 打进日志）；任何问题都退回整包导入。"""
    if "lark_oapi" in sys.modules:
        return "SDK 已经整包加载过了，不裁剪"
    if os.getenv("CC_LARK_LARK_SLIM", "1").strip().lower() in ("0", "off", "false", "no"):
        return "已关闭（CC_LARK_LARK_SLIM=0），整包加载"
    finder = _Finder()
    try:
        version = importlib.metadata.version("lark-oapi")
        if version != TESTED_VERSION:
            return f"SDK 是 {version}，裁剪只在 {TESTED_VERSION} 上验证过，整包加载"
        sys.meta_path.insert(0, finder)
        try:
            importlib.import_module("lark_oapi")
        finally:
            sys.meta_path.remove(finder)
        _drop_placeholders(finder.made)
        _check()
    except Exception as e:
        _forget_sdk()
        return f"⚠️ 裁剪没过自检，退回整包加载: {type(e).__name__}: {e}"
    return f"只加载 {len(KEEP)} 个业务域"
