"""给 scheduler 装上投递办法，和 main 启动时一样接到 dispatcher；个别动作可以换成假的。"""

import dispatcher
import scheduler


def install(monkeypatch, **fakes) -> None:
    real = {
        "wake_thread_announced": dispatcher.wake_thread_announced,
        "wake_thread_as_user": dispatcher.wake_thread_as_user,
        "resume_run_internal": dispatcher.resume_run_internal,
        "replay_pending_start": dispatcher.replay_pending_start,
        "notify_resume_skipped": dispatcher.notify_resume_skipped,
        "is_duplicate_event": dispatcher._is_duplicate_event,
    }
    monkeypatch.setattr(scheduler, "_delivery", scheduler.ThreadDelivery(**{**real, **fakes}))
