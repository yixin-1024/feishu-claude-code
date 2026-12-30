"""给 scheduler 装上投递办法，和 main 启动时一样接到 dispatcher；个别动作可以换成假的。"""

import dispatcher
import scheduler
from relay import takeover, wakeups


def install(monkeypatch, **fakes) -> None:
    real = {
        "wake_thread_announced": wakeups.wake_thread_announced,
        "wake_thread_as_user": wakeups.wake_thread_as_user,
        "resume_run_internal": wakeups.resume_run_internal,
        "replay_pending_start": takeover.replay_pending_start,
        "notify_resume_skipped": wakeups.notify_resume_skipped,
        "close_orphaned_card": wakeups.close_orphaned_card,
        "is_duplicate_event": dispatcher._is_duplicate_event,
    }
    monkeypatch.setattr(scheduler, "_delivery", scheduler.ThreadDelivery(**{**real, **fakes}))
