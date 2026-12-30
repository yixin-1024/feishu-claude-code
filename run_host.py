"""托管壳（run host）：替 bot 托管 runner 子进程，让 bot 重启（热重启 / execve）时任务不停。

为什么要有它：runner 子进程（claude --print / codex app-server / agy / pi --mode rpc）的 stdin、stdout
原本直接插在 bot 进程身上，bot 一换代码（重启）管道就断，任务只能被杀掉再「继续」重跑。
现在中间夹一层很小的壳：

    bot ──unix socket──▶ 壳 ──pipe──▶ runner 子进程
    bot ◀──读文件────── out.jsonl ◀── 壳 ◀── runner 的 stdout

- 壳是独立进程（fork 后 setsid，父进程立刻退出，壳由 init 收尸），bot 换代码时不受影响；
  仍在 cc-lark 的 cgroup 里，所以 systemd 停服务 / 崩溃重拉时照旧一起被清掉。
- runner 的 stdout 原样追加进 out.jsonl，bot 按偏移量读；新进程接管时从头重放就能恢复状态。
- bot 往 runner 写的每一行都经 socket 交给壳转写，同时记进 in.jsonl（排障用）。
- runner 退出后壳写 exit.json（退出码）再退出；目录由 bot 收尾时删掉。

本文件分两半：
- 壳本体（`python -I run_host.py <dir>`）：只用标准库，`-I` 启动，不碰仓库里的任何模块。
- bot 侧客户端（spawn / attach / HostedProcess）：对上层模拟 asyncio.subprocess.Process
  的那几个接口（stdout.readline / readuntil、stdin.write / drain / close、stderr.read、
  wait / returncode / pid / kill / terminate / send_signal），runner 代码基本不用改。

开关：CC_LARK_RUN_HOST=claude,codex,agy,pi（逗号分隔，缺省四家都开；0/off/none 全关）。
目录：CC_LARK_RUN_HOST_DIR，缺省 <仓库>/data/run_hosts。
"""

from __future__ import annotations

import errno
import json
import os
import signal
import sys
import time

# ── 公共 ────────────────────────────────────────────────────────────────

_SPEC = "spec.json"
_HOST = "host.json"
_OUT = "out.jsonl"
_ERR = "err.log"
_IN = "in.jsonl"
_EXIT = "exit.json"
_SOCK = "sock"
_HOST_LOG = "host.log"

# 壳在多久没有任何 bot 连着之后，关掉子进程的 stdin（让它把手上这一轮做完自己退出），
# 防止热重启失败、没人接管时 claude 一直挂着等输入。0 = 不管。
_ORPHAN_SEC_DEFAULT = 1800


def _atomic_write_json(path: str, data: dict) -> None:
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def _read_json(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write_all(fd: int, data, *, on_stall=None, on_resume=None, _sleep=time.sleep) -> bool:
    """把 data 整块写进 fd，一个字节都不丢。返回 True=写完；False=管道坏了之类的致命错误，调用方该收尾。

    遇到磁盘满（ENOSPC）/ 配额用尽（EDQUOT）不放弃、也不让线程崩：原地退避重试。
    关键是此时**不去读下一块**，靠管道背压让 runner 自己停一下；磁盘一腾出来就接着写，
    字节流不留空洞，bot 按偏移量读 out.jsonl 才不会错位。2026-12-30 事故就是这里一崩，
    stdout 再也不排空，整条 pi 会话即便磁盘恢复也永久卡死。
    """
    view = data if isinstance(data, memoryview) else memoryview(data)
    stalled = False
    while view:
        try:
            n = os.write(fd, view)
        except InterruptedError:
            continue
        except OSError as e:
            if e.errno in (errno.ENOSPC, errno.EDQUOT):
                if not stalled:
                    stalled = True
                    if on_stall:
                        on_stall(e.errno)
                _sleep(2.0)
                continue
            return False
        if stalled:
            stalled = False
            if on_resume:
                on_resume()
        view = view[n:]
    return True


def _pid_alive(pid: int) -> bool:
    if not pid or pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # 僵尸也算死了（壳是 init 的孩子，一般很快被收；这里防御一下）
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
            state = f.read().rsplit(")", 1)[-1].split()[0]
        return state != "Z"
    except (OSError, IndexError):
        return True


# ── 壳本体 ──────────────────────────────────────────────────────────────


def _host_main(run_dir: str) -> int:
    """launcher：fork 出壳，等壳报「已就绪」再退出（bot 只等这个 launcher）。"""
    spec = _read_json(os.path.join(run_dir, _SPEC))
    if not spec or not spec.get("cmd"):
        sys.stderr.write(f"run_host: {run_dir}/{_SPEC} 缺失或没有 cmd\n")
        return 2
    r, w = os.pipe()
    pid = os.fork()
    if pid > 0:
        os.close(w)
        chunks = []
        while True:
            b = os.read(r, 4096)
            if not b:
                break
            chunks.append(b)
        msg = b"".join(chunks).decode("utf-8", errors="replace")
        if msg.startswith("ok"):
            return 0
        sys.stderr.write(msg or "run_host: 壳没有报就绪就退出了\n")
        return 1
    # ── 壳进程 ──
    os.close(r)
    try:
        os.setsid()
        _serve(run_dir, spec, w)
    except BaseException as e:
        try:
            os.write(w, f"err {type(e).__name__}: {e}\n".encode())
        except OSError:
            pass
        os._exit(1)
    os._exit(0)


def _serve(run_dir: str, spec: dict, ready_fd: int) -> None:  # noqa: C901
    import socket
    import subprocess
    import threading

    # 壳自己的 stdio：stdin 接 /dev/null，stdout/stderr 进 host.log。必须换掉 fd 2——
    # launcher 的 stderr 是 bot 读的管道，壳拿着不放 bot 就一直等不到 EOF。
    devnull = os.open(os.devnull, os.O_RDWR)
    logfd = os.open(os.path.join(run_dir, _HOST_LOG), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.dup2(devnull, 0)
    os.dup2(logfd, 1)
    os.dup2(logfd, 2)
    os.close(devnull)
    os.close(logfd)

    def hlog(msg: str) -> None:
        try:
            sys.stderr.write(f"[{time.strftime('%Y-%m-%dT%H:%M:%S')}] {msg}\n")
            sys.stderr.flush()
        except Exception:
            pass

    want_stdin = bool(spec.get("stdin", True))
    orphan_sec = float(spec.get("orphan_sec", _ORPHAN_SEC_DEFAULT) or 0)

    sock_path = os.path.join(run_dir, _SOCK)
    try:
        os.unlink(sock_path)
    except FileNotFoundError:
        pass
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock_path)
    os.chmod(sock_path, 0o600)
    srv.listen(8)

    out_fd = os.open(os.path.join(run_dir, _OUT), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    err_fd = os.open(os.path.join(run_dir, _ERR), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    in_fd = os.open(os.path.join(run_dir, _IN), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)

    proc = subprocess.Popen(
        spec["cmd"],
        cwd=spec.get("cwd") or None,
        stdin=subprocess.PIPE if want_stdin else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,  # pid == pgid：bot 的 stop_run 照旧 killpg
        env=os.environ.copy(),
    )
    _atomic_write_json(
        os.path.join(run_dir, _HOST),
        {
            "host_pid": os.getpid(),
            "pid": proc.pid,
            "started": time.time(),
            "kind": spec.get("kind", ""),
            "stdin": want_stdin,
        },
    )
    os.write(ready_fd, b"ok\n")
    os.close(ready_fd)
    hlog(f"started pid={proc.pid} kind={spec.get('kind')} cmd0={spec['cmd'][0]}")

    stdin_lock = threading.Lock()
    state = {"stdin_closed": not want_stdin, "clients": 0, "last_client": time.time()}

    def _log_in(rec: dict) -> None:
        try:
            rec["t"] = round(time.time(), 3)
            os.write(in_fd, (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8"))
        except OSError:
            pass

    def _close_stdin(why: str) -> None:
        with stdin_lock:
            if state["stdin_closed"]:
                return
            state["stdin_closed"] = True
            try:
                proc.stdin.close()
            except Exception:
                pass
        _log_in({"op": "close", "why": why})

    def _write_stdin(data: str) -> None:
        payload = (data + "\n").encode("utf-8")
        with stdin_lock:
            if state["stdin_closed"]:
                return
            try:
                proc.stdin.write(payload)
                proc.stdin.flush()
            except (BrokenPipeError, OSError, ValueError):
                state["stdin_closed"] = True
                return
        _log_in({"op": "write", "data": data})

    def _pump(src, fd: int) -> None:
        raw = src.fileno()

        def _on_stall(err: int) -> None:
            hlog(f"写 out/err 失败（{errno.errorcode.get(err, err)}）：磁盘满？原地等磁盘腾出来再写，不丢数据")

        def _on_resume() -> None:
            hlog("磁盘恢复，继续写 out/err")

        while True:
            try:
                chunk = os.read(raw, 65536)
            except OSError:
                break
            if not chunk:
                break
            if not _write_all(fd, chunk, on_stall=_on_stall, on_resume=_on_resume):
                break

    def _client(conn) -> None:
        state["clients"] += 1
        try:
            f = conn.makefile("rb")
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    op = json.loads(line)
                except ValueError:
                    continue
                kind = op.get("op")
                if kind == "write" and isinstance(op.get("data"), str):
                    _write_stdin(op["data"])
                elif kind == "close":
                    _close_stdin(str(op.get("why") or "client"))
        except Exception as e:
            hlog(f"client error: {type(e).__name__}: {e}")
        finally:
            state["clients"] -= 1
            state["last_client"] = time.time()
            try:
                conn.close()
            except Exception:
                pass

    def _accept() -> None:
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            state["last_client"] = time.time()
            threading.Thread(target=_client, args=(conn,), daemon=True).start()

    def _orphan_watch() -> None:
        while proc.poll() is None:
            time.sleep(30)
            if orphan_sec <= 0 or state["stdin_closed"] or state["clients"] > 0:
                continue
            if time.time() - state["last_client"] >= orphan_sec:
                hlog(f"{int(orphan_sec)}s 没有 bot 连着，关掉 stdin 让任务收尾")
                _close_stdin("orphan")

    t_out = threading.Thread(target=_pump, args=(proc.stdout, out_fd), daemon=True)
    t_err = threading.Thread(target=_pump, args=(proc.stderr, err_fd), daemon=True)
    t_out.start()
    t_err.start()
    threading.Thread(target=_accept, daemon=True).start()
    threading.Thread(target=_orphan_watch, daemon=True).start()

    rc = proc.wait()
    # 先把 stdout / stderr 全部落盘，再写 exit.json：bot 看到 exit.json 时输出一定是全的
    t_out.join(timeout=30)
    t_err.join(timeout=30)
    for fd in (out_fd, err_fd, in_fd):
        try:
            os.fsync(fd)
        except OSError:
            pass
    _atomic_write_json(os.path.join(run_dir, _EXIT), {"returncode": rc, "ts": time.time()})
    hlog(f"exited rc={rc}")
    try:
        srv.close()
        os.unlink(sock_path)
    except OSError:
        pass


# ── bot 侧客户端 ────────────────────────────────────────────────────────

_KINDS = ("claude", "codex", "agy", "pi")


def enabled(kind: str) -> bool:
    """这一家 runner 要不要走托管壳（CC_LARK_RUN_HOST，缺省 _KINDS 里的都开）。"""
    if not (sys.platform.startswith("linux") or sys.platform == "darwin"):
        return False
    raw = os.getenv("CC_LARK_RUN_HOST")
    if raw is None:
        return kind in _KINDS
    raw = raw.strip().lower()
    if raw in ("", "0", "off", "false", "no", "none"):
        return False
    if raw in ("1", "on", "true", "yes", "all"):
        return kind in _KINDS
    return kind in {x.strip() for x in raw.split(",") if x.strip()}


def root_dir() -> str:
    override = (os.getenv("CC_LARK_RUN_HOST_DIR") or "").strip()
    if override:
        return override
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "run_hosts")


def _orphan_sec() -> float:
    try:
        return float((os.getenv("CC_LARK_RUN_HOST_ORPHAN_SEC") or "").strip() or _ORPHAN_SEC_DEFAULT)
    except ValueError:
        return float(_ORPHAN_SEC_DEFAULT)


class HostGoneError(RuntimeError):
    """壳不见了（目录被删 / 壳被 kill 且没留下 exit.json）。"""


class _SpoolReader:
    """按偏移量读 out.jsonl，接口对齐 asyncio.StreamReader 的 readline / readuntil。

    offset = 已经交给调用方的字节数（总在行边界上）。被 wait_for 超时取消也不丢数据：
    只有整行返回时才推进 offset，没凑够一行的字节留在 _buf 里下次接着拼。
    """

    _POLL_FAST = 0.05
    _POLL_SLOW = 0.2

    def __init__(self, hp: HostedProcess, path: str, offset: int = 0):
        self._hp = hp
        self._path = path
        self._f = None
        self._buf = b""
        self.offset = offset
        self._read_pos = offset
        self._last_data = time.monotonic()

    def _fill(self) -> bool:
        if self._f is None:
            try:
                self._f = open(self._path, "rb")  # noqa: SIM115 — 跟着读取器的寿命走，close() 里关
            except FileNotFoundError:
                return False
            self._f.seek(self._read_pos)
        chunk = self._f.read(1 << 20)
        if not chunk:
            return False
        self._buf += chunk
        self._read_pos += len(chunk)
        self._last_data = time.monotonic()
        return True

    def available(self) -> int:
        """文件里还没交出去的字节数（含 _buf）。"""
        try:
            size = os.path.getsize(self._path)
        except OSError:
            size = self._read_pos
        return size - self.offset

    async def readline(self) -> bytes:
        import asyncio

        while True:
            i = self._buf.find(b"\n")
            if i >= 0:
                line, self._buf = self._buf[: i + 1], self._buf[i + 1 :]
                self.offset += len(line)
                return line
            if self._fill():
                continue
            if self._hp._finished():
                # exit.json 写在输出全部落盘之后：再读一次就是全部了
                if self._fill():
                    continue
                line, self._buf = self._buf, b""
                self.offset += len(line)
                return line
            idle = time.monotonic() - self._last_data
            await asyncio.sleep(self._POLL_FAST if idle < 2 else self._POLL_SLOW)

    async def readuntil(self, separator: bytes = b"\n") -> bytes:
        import asyncio

        if separator != b"\n":
            raise ValueError("只支持按换行切")
        line = await self.readline()
        if not line.endswith(b"\n"):
            raise asyncio.IncompleteReadError(line, None)
        return line

    async def readexactly(self, n: int) -> bytes:  # codex 超长帧分支用；我们这里没有长度上限
        import asyncio

        out = b""
        while len(out) < n:
            line = await self.readline()
            if not line:
                raise asyncio.IncompleteReadError(out, n)
            out += line
        return out[:n]

    def close(self) -> None:
        if self._f is not None:
            try:
                self._f.close()
            except OSError:
                pass
            self._f = None


class _TailReader:
    """err.log：read(n) 跟着文件尾读（codex 的 _drain_stderr 一直读到 b""），read() 等进程退出后读全。"""

    def __init__(self, hp: HostedProcess, path: str):
        self._hp = hp
        self._path = path
        self._pos = 0

    def _chunk(self, n: int) -> bytes:
        try:
            with open(self._path, "rb") as f:
                f.seek(self._pos)
                data = f.read(n if n and n > 0 else -1)
        except FileNotFoundError:
            return b""
        self._pos += len(data)
        return data

    async def read(self, n: int = -1) -> bytes:
        import asyncio

        if n is None or n < 0:
            while not self._hp._finished():
                await asyncio.sleep(0.1)
            return self._chunk(-1)
        while True:
            data = self._chunk(n)
            if data:
                return data
            if self._hp._finished():
                return self._chunk(n)
            await asyncio.sleep(0.2)


class _HostStdin:
    """写端：每一行打包成 {"op":"write"} 发给壳；close() 发 {"op":"close"}（不是断开 socket）。"""

    def __init__(self, hp: HostedProcess):
        self._hp = hp
        self._writer = None
        self._pending = b""
        self._closing = False

    def _send(self, obj: dict) -> None:
        if self._writer is None or self._writer.is_closing():
            raise BrokenPipeError("run host 已断开")
        self._writer.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))

    def write(self, data: bytes) -> None:
        if self._closing:
            raise BrokenPipeError("stdin 已关闭")
        self._pending += bytes(data)
        while True:
            i = self._pending.find(b"\n")
            if i < 0:
                return
            line, self._pending = self._pending[:i], self._pending[i + 1 :]
            self._send({"op": "write", "data": line.decode("utf-8", errors="replace")})

    async def drain(self) -> None:
        if self._writer is not None and not self._writer.is_closing():
            await self._writer.drain()

    def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        try:
            if self._pending:
                self._send({"op": "write", "data": self._pending.decode("utf-8", errors="replace")})
                self._pending = b""
            self._send({"op": "close"})
        except Exception:
            pass

    def is_closing(self) -> bool:
        return self._closing or self._writer is None or self._writer.is_closing()

    def mark_closed(self) -> None:
        """接管时用：上一个进程已经关过 stdin，这边只记状态、不再发 close。"""
        self._closing = True


class HostedProcess:
    """托管中的 runner 子进程。对上层看起来像 asyncio.subprocess.Process。"""

    def __init__(self, run_dir: str, info: dict, kind: str, offset: int = 0):
        self.dir = run_dir
        self.kind = kind
        self.pid = int(info.get("pid") or 0)
        self.host_pid = int(info.get("host_pid") or 0)
        self.started = float(info.get("started") or time.time())
        self.has_stdin = bool(info.get("stdin", True))
        self.stdout = _SpoolReader(self, os.path.join(run_dir, _OUT), offset)
        self.stderr = _TailReader(self, os.path.join(run_dir, _ERR))
        self.stdin = _HostStdin(self)
        self._returncode: int | None = None
        self._last_host_check = 0.0
        # runner 在读流循环里挂上的「交接快照」函数；离开循环时清掉。热重启只接管挂着它的任务。
        self.hot_snapshot = None

    # -- 退出状态 --
    def _finished(self) -> bool:
        return self.returncode is not None

    @property
    def returncode(self) -> int | None:
        if self._returncode is not None:
            return self._returncode
        info = _read_json(os.path.join(self.dir, _EXIT)) if os.path.exists(os.path.join(self.dir, _EXIT)) else None
        if info is not None:
            try:
                self._returncode = int(info.get("returncode"))
            except (TypeError, ValueError):
                self._returncode = -1
            return self._returncode
        # 壳被硬杀（没机会写 exit.json）：每 2 秒确认一次壳还在不在
        now = time.monotonic()
        if now - self._last_host_check >= 2.0:
            self._last_host_check = now
            if not _pid_alive(self.host_pid) and not os.path.exists(os.path.join(self.dir, _EXIT)):
                self._returncode = -signal.SIGKILL
        return self._returncode

    async def wait(self) -> int:
        import asyncio

        while self.returncode is None:
            await asyncio.sleep(0.1)
        return self._returncode  # type: ignore[return-value]

    # -- 信号 --
    def send_signal(self, sig: int) -> None:
        if self.returncode is not None:
            return
        try:
            os.kill(self.pid, sig)
        except ProcessLookupError:
            pass

    def terminate(self) -> None:
        self.send_signal(signal.SIGTERM)

    def kill(self) -> None:
        self.send_signal(signal.SIGKILL)

    # -- 连接 --
    async def connect(self) -> bool:
        import asyncio

        if not self.has_stdin:
            return False
        try:
            _r, w = await asyncio.wait_for(asyncio.open_unix_connection(os.path.join(self.dir, _SOCK)), timeout=5)
        except (TimeoutError, OSError):
            return False
        self.stdin._writer = w
        return True

    def detach(self) -> None:
        """断开 socket（不关子进程的 stdin）。"""
        w = self.stdin._writer
        self.stdin._writer = None
        if w is not None:
            try:
                w.close()
            except Exception:
                pass
        self.stdout.close()

    def cleanup(self) -> None:
        """任务收尾：进程已退出就删掉目录；还活着（异常退出循环）就先结束它。"""
        import shutil

        self.detach()
        if self.returncode is None:
            try:
                os.killpg(self.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                pass
            return  # 壳会在子进程退出后自己退；目录留给下次启动的清扫
        shutil.rmtree(self.dir, ignore_errors=True)


def cleanup_later(hp: HostedProcess, grace: float = 30.0) -> None:
    """报错退出读流循环时：子进程多半马上会自己退（stdin 已关），等它 grace 秒再删目录，
    还不退就 SIGTERM。必须在事件循环里调用。"""
    import asyncio

    async def _reap():
        try:
            await asyncio.wait_for(hp.wait(), timeout=grace)
        except Exception:
            pass
        hp.cleanup()

    try:
        asyncio.get_running_loop().create_task(_reap())
    except RuntimeError:
        hp.cleanup()


async def spawn(cmd: list[str], *, cwd: str | None, env: dict | None, kind: str, stdin: bool = True) -> HostedProcess:
    """经托管壳起 runner 子进程。失败抛异常（调用方退回直接 spawn）。"""
    import asyncio
    import tempfile

    root = root_dir()
    os.makedirs(root, mode=0o700, exist_ok=True)
    run_dir = tempfile.mkdtemp(prefix=f"{kind}-", dir=root)
    _atomic_write_json(
        os.path.join(run_dir, _SPEC),
        {
            "cmd": list(cmd),
            "cwd": cwd or "",
            "kind": kind,
            "stdin": bool(stdin),
            "orphan_sec": _orphan_sec(),
            "created": time.time(),
        },
    )
    launcher = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        os.path.abspath(__file__),
        run_dir,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
        cwd=run_dir,
        env=env if env is not None else os.environ.copy(),
        start_new_session=True,
    )
    try:
        _out, err = await asyncio.wait_for(launcher.communicate(), timeout=20)
    except TimeoutError:
        launcher.kill()
        raise RuntimeError("run host 20 秒内没起来") from None
    info = _read_json(os.path.join(run_dir, _HOST))
    if launcher.returncode != 0 or not info:
        import shutil

        shutil.rmtree(run_dir, ignore_errors=True)
        raise RuntimeError(
            f"run host 启动失败 rc={launcher.returncode}: "
            f"{(err or b'').decode('utf-8', errors='replace').strip()[:500]}"
        )
    hp = HostedProcess(run_dir, info, kind)
    if stdin and not await hp.connect():
        hp.kill()
        raise RuntimeError("run host 起来了但连不上它的 socket")
    return hp


def inspect(run_dir: str) -> str:
    """接管前看一眼：'running' / 'exited' / 'gone'（壳和 exit.json 都没了）。"""
    info = _read_json(os.path.join(run_dir, _HOST))
    if not info:
        return "gone"
    if os.path.exists(os.path.join(run_dir, _EXIT)):
        return "exited"
    return "running" if _pid_alive(int(info.get("host_pid") or 0)) else "gone"


async def attach(run_dir: str, kind: str, offset: int = 0) -> HostedProcess:
    """新进程接管：挂回一个已经在跑（或刚跑完）的托管进程。默认从头读输出（靠重放恢复状态）；
    交接包里自带读流状态的 runner（pi）给 offset，从断点接着读。"""
    info = _read_json(os.path.join(run_dir, _HOST))
    if not info:
        raise HostGoneError(f"{run_dir} 没有 host.json")
    hp = HostedProcess(run_dir, info, kind, offset)
    if hp.returncode is None and hp.has_stdin:
        await hp.connect()
    return hp


def sweep(keep: set[str] | None = None, *, kill_running: bool = True) -> list[str]:
    """启动时清扫：没被接管的托管目录——壳还活着就结束它，然后删目录。返回处理过的目录。"""
    import shutil

    root = root_dir()
    keep = {os.path.realpath(p) for p in (keep or set())}
    done = []
    try:
        names = os.listdir(root)
    except FileNotFoundError:
        return done
    for name in names:
        d = os.path.join(root, name)
        if not os.path.isdir(d) or os.path.realpath(d) in keep:
            continue
        info = _read_json(os.path.join(d, _HOST)) or {}
        state = inspect(d)
        if state == "running":
            if not kill_running:
                continue
            for pid in (int(info.get("pid") or 0),):
                try:
                    os.killpg(pid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
        elif not info:
            # host.json 都没有：可能正在起（同一时刻别的 spawn）。只清超过 10 分钟的。
            try:
                if time.time() - os.path.getmtime(d) < 600:
                    continue
            except OSError:
                continue
        shutil.rmtree(d, ignore_errors=True)
        done.append(d)
    return done


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.stderr.write("usage: python -I run_host.py <run_dir>\n")
        sys.exit(2)
    sys.exit(_host_main(sys.argv[1]))
