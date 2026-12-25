import asyncio
import gc

import bg_tasks


async def test_task_survives_gc_and_leaves_no_reference_behind():
    done = asyncio.Event()

    async def work():
        await asyncio.sleep(0.01)
        done.set()

    bg_tasks.spawn(work(), name="work")
    gc.collect()
    await asyncio.wait_for(done.wait(), 1)
    await asyncio.sleep(0)
    assert not bg_tasks._RUNNING


async def test_failure_is_logged_with_its_name(monkeypatch):
    lines = []
    monkeypatch.setattr(bg_tasks, "log", lambda *a: lines.append(a))

    async def boom():
        raise ValueError("坏了")

    with_error = bg_tasks.spawn(boom(), name="summary")
    await asyncio.wait([with_error])
    await asyncio.sleep(0)
    assert lines == [("global", "bg", "error", "后台任务 summary 出错: ValueError: 坏了")]
