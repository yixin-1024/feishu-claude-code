"""卡片按钮的通用零件。"""


def run_cmd_button(text: str, cmd: str, chat_id: str, *, group: str | None = None) -> dict:
    """点了等于替用户发一条 `cmd` 的按钮。带 group 的单独排一行，上面写这个小标题。"""
    button = {"text": text, "value": {"action": "run_cmd", "cmd": cmd, "cid": chat_id}}
    if group:
        button["group"] = group
    return button
