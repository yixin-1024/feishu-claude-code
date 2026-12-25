"""假的 OpenAI 兼容流式服务，给「对着真 pi 跑」的契约测试用（test_pi_rpc.py）。

按最后一条 user 消息里的指令词决定回什么：
  RUN:<命令>   先回一个 bash 工具调用，工具结果回来后再回答
  SLOW:<秒>    先慢慢吐字
  ERR503       第一次回 503，之后正常
其余一律回 `ECHO[<那条消息>]`。
"""

import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _text(m):
    c = m.get("content")
    return c if isinstance(c, str) else "".join(p.get("text", "") for p in (c or []) if isinstance(p, dict))


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _event(self, obj):
        data = ("data: " + (obj if isinstance(obj, str) else json.dumps(obj)) + "\n\n").encode()
        self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
        self.wfile.flush()

    def _chunk(self, delta, finish=None):
        self._event(
            {
                "id": "x",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "m",
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }
        )

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        msgs = body.get("messages") or []
        self.server.requests.append(msgs)
        last = next((_text(m) for m in reversed(msgs) if m.get("role") == "user"), "")
        after_tool = bool(msgs) and msgs[-1].get("role") == "tool"
        if "ERR503" in last and not self.server.failed_once:
            self.server.failed_once = True
            data = b'{"error":{"message":"service overloaded"}}'
            self.send_response(503)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        run, slow = re.search(r"RUN:(.+)", last), re.search(r"SLOW:([\d.]+)", last)
        try:
            if run and not after_tool:
                self._chunk(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": f"call_{len(self.server.requests)}",
                                "type": "function",
                                "function": {
                                    "name": "bash",
                                    "arguments": json.dumps({"command": run.group(1).strip()}),
                                },
                            }
                        ]
                    }
                )
                self._chunk({}, "tool_calls")
            else:
                for i in range(int(float(slow.group(1)) * 20) if slow and not after_tool else 0):
                    self._chunk({"content": f"字{i} "})
                    time.sleep(0.05)
                self._chunk({"content": f"ECHO[{last}]"})
                self._chunk({}, "stop")
            self._event(
                {
                    "id": "x",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": "m",
                    "choices": [],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
                }
            )
            self._event("[DONE]")
            self.wfile.write(b"0\r\n\r\n")
        except (BrokenPipeError, ConnectionResetError):
            pass


def start():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    server.requests, server.failed_once = [], False
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
