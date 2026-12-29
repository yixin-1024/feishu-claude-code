"""附件目录：数据盘在就放数据盘，不在就退回系统临时目录。"""

import os
import tempfile

import attachment_store
import runtime


def test_env_override_creates_a_private_dir(tmp_path, monkeypatch):
    want = tmp_path / "a" / "b"
    monkeypatch.setenv("CC_LARK_ATTACHMENT_DIR", str(want))
    assert attachment_store.attachment_dir() == str(want)
    assert want.stat().st_mode & 0o777 == 0o700


def test_default_uses_the_data_disk_only_when_it_is_there(tmp_path, monkeypatch):
    monkeypatch.delenv("CC_LARK_ATTACHMENT_DIR")
    base = tmp_path / "cc-lark"
    monkeypatch.setattr(attachment_store, "DATA_DISK_DIR", str(base / "attachments"))
    assert attachment_store.attachment_dir() == tempfile.gettempdir()  # 没有数据盘
    assert not base.exists()  # 也没凭空建目录
    base.mkdir()
    assert attachment_store.attachment_dir() == str(base / "attachments")


def test_falls_back_when_the_dir_cannot_be_used(tmp_path, monkeypatch):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setenv("CC_LARK_ATTACHMENT_DIR", str(blocker / "sub"))  # 上级是个文件，建不了
    assert attachment_store.attachment_dir() == tempfile.gettempdir()
    monkeypatch.setenv("CC_LARK_ATTACHMENT_DIR", str(blocker))
    assert attachment_store.attachment_dir() == tempfile.gettempdir()


def test_sweep_covers_the_new_dir_and_the_old_one(tmp_path, monkeypatch):
    assert attachment_store.sweep_dirs() == [str(tmp_path / "attachments"), tempfile.gettempdir()]
    monkeypatch.setenv("CC_LARK_ATTACHMENT_DIR", tempfile.gettempdir())
    assert attachment_store.sweep_dirs() == [tempfile.gettempdir()]


def test_sweeper_thread_cleans_every_dir(tmp_path, monkeypatch):
    dirs = [tmp_path / "new", tmp_path / "old"]
    for d in dirs:
        d.mkdir()
        f = d / "feishu-image-e63f6c0c.png"
        f.write_bytes(b"x")
        os.utime(f, (1, 1))
    monkeypatch.setattr(runtime, "sweep_dirs", lambda: [str(d) for d in dirs])
    logged = []
    monkeypatch.setattr(runtime, "log", lambda *a: logged.append(a[-1]))

    class Stop(Exception):
        pass

    naps = iter([None, Stop()])

    def nap(_s):
        e = next(naps)
        if e:
            raise e

    monkeypatch.setattr(runtime.time, "sleep", nap)
    try:
        runtime._attachment_sweep_loop(7)
    except Stop:
        pass
    assert [list(d.iterdir()) for d in dirs] == [[], []]
    assert "清掉 2 个" in logged[0]
