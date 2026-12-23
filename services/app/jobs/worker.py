import argparse
import asyncio
import logging
import os
import signal
import threading
from collections import deque

from app.config import get_settings
from app.db.session import get_engine, session_factory
from app.jobs.queue import get_queue, recovery_queue
from app.recovery import active_restore, restore_pending, runtime_lease

logger = logging.getLogger(__name__)

# Worker pools by name and the queues each one serves. "background" serves every other
# task queue except "recovery" (see run_pools). Readiness reads the same mapping.
POOLS = (
    ("control", frozenset({"system", "notifications"})),
    ("files", frozenset({"imports", "inspection"})),
    ("inventory", frozenset({"inventory"})),
    ("confirmation", frozenset({"confirmation"})),
    ("background", None),
    ("catalog-cache", frozenset({"catalog-cache"})),
)
# A pool that stops is restarted after POOL_RESTART_DELAY seconds, doubling up to
# POOL_RESTART_MAX_DELAY (reset once a pool has run for half the window). More than
# POOL_RESTART_LIMIT restarts within POOL_RESTART_WINDOW seconds stops the worker
# process instead, so the container supervisor restarts it.
POOL_RESTART_DELAY = 1
POOL_RESTART_MAX_DELAY = 60
POOL_RESTART_LIMIT = 5
POOL_RESTART_WINDOW = 600
# After giving up, a normal exit waits for running jobs, which can hang. The process is
# then forced to exit after this many seconds; jobs still marked running are retried on
# the next start, as after Docker's kill. Normal shutdown (SIGTERM) has no limit.
POOL_GIVE_UP_EXIT_SECONDS = 30


async def recover_observation_jobs(queue):
    while True:
        try:
            for task_name in (
                "recovery.scan",
                "recovery.reconcile",
                "recovery.inventory",
                "recovery.publication",
                "recovery.lists",
                "recovery.outbound",
                "recovery.commands",
            ):
                for job in await queue.job_manager.get_stalled_jobs(
                    task_name=task_name, seconds_since_heartbeat=60
                ):
                    await queue.job_manager.retry_job(job)
        except Exception as error:
            logger.error("Recovery observation queue unavailable (%s)", type(error).__name__)
        await asyncio.sleep(30)


async def recover_stalled_jobs() -> None:
    queue = get_queue()
    while True:
        # Each side-effecting workflow must supply its own reconciliation path.
        # These jobs are idempotent diagnostics or fenced, read-only inventory workflows.
        try:
            for task_name in (
                "system.probe",
                "connections.health",
                "notifications.dispatch",
                "sources.search",
                "sources.prepare",
                "catalog.series.refresh",
                "series.requests",
                "series.acquire",
                "acquisition.auto-select",
                "acquisition.quick-add",
                "acquisition.pack-dispatch",
                "lists.sync",
                "discovery.schedule",
                "releases.schedule",
                "discovery.refresh",
                "lists.writeback",
                "lists.writeback.compare",
                "lists.csv",
                "lists.requests",
                "lists.schedule",
                "lists.acquire",
                "lists.acquisition.schedule",
                "library.sync",
                "library.schedule",
                "metadata.enrich",
                "catalog.refresh",
                "library.match",
                "library.combine",
                "metadata.resolve-import",
                "acquisition.evaluate",
                "acquisition.download",
                "acquisition.recover-download",
                "acquisition.reject-download",
                "acquisition.files-gone",
                "acquisition.downloads.schedule",
                "acquisition.reconcile",
                "acquisition.fulfillment",
                "organization.inspect",
                "organization.automatic",
                "organization.reuse",
                "organization.probe",
                "organization.publish",
                "organization.confirm",
                "organization.confirm-batch",
            ):
                stalled = await queue.job_manager.get_stalled_jobs(
                    task_name=task_name,
                    seconds_since_heartbeat=60,
                )
                for job in stalled:
                    await queue.job_manager.retry_job(job)
        except Exception as error:
            # A temporary DB outage must not silently stop the recovery loop.
            logger.error("Stalled-job recovery unavailable (%s)", type(error).__name__)
        await asyncio.sleep(30)


async def main(*, recovery_only=False) -> None:
    settings = get_settings()
    settings.encryption_key()
    if settings.recovery_mode and not recovery_only:
        raise RuntimeError("Workers are disabled in recovery mode; reconcile before resuming")
    try:
        async with runtime_lease():
            async with session_factory()() as db:
                if recovery_only:
                    if not await active_restore(db):
                        raise RuntimeError(
                            "Recovery observations require an active restore checkpoint"
                        )
                    settings.recovery_mode = True
                elif await restore_pending(db):
                    raise RuntimeError(
                        "Restored state requires reconciliation before workers can resume"
                    )
            if recovery_only:
                queue = recovery_queue()
                async with queue.open_async():
                    recovery = asyncio.create_task(recover_observation_jobs(queue))
                    try:
                        await queue.run_worker_async(queues=["recovery"], concurrency=1)
                    finally:
                        recovery.cancel()
                        await asyncio.gather(recovery, return_exceptions=True)
            else:
                await run_worker()
    finally:
        await get_engine().dispose()


async def run_worker() -> None:
    queue = get_queue()
    async with queue.open_async():
        recovery = asyncio.create_task(recover_stalled_jobs())
        loop, main_task = asyncio.get_running_loop(), asyncio.current_task()
        loop.add_signal_handler(signal.SIGTERM, main_task.cancel)
        try:
            await run_pools(queue)
        finally:
            loop.remove_signal_handler(signal.SIGTERM)
            recovery.cancel()
            await asyncio.gather(recovery, return_exceptions=True)


async def run_pools(queue):
    remaining = {task.queue for task in queue.tasks.values()} - {"recovery"}
    for _, queues in POOLS:
        remaining -= queues or set()
    # One slot per work class, plus two bounded display-refresh slots so a slow
    # provider does not hold up every visible card. Provider rate limits still
    # apply across both slots. File work remains separate from control jobs.
    async with asyncio.TaskGroup() as workers:
        for name, queues in POOLS:
            workers.create_task(
                supervised_pool(
                    queue,
                    queues=sorted(remaining if queues is None else queues),
                    concurrency=2 if name == "catalog-cache" else 1,
                    name=name,
                    install_signal_handlers=False,
                    listen_notify=name == "control",
                    fetch_job_polling_interval=1,
                    update_heartbeat_interval=10,
                    stalled_worker_timeout=60,
                )
            )


async def supervised_pool(queue, *, name, **options):
    # procrastinate stops a pool and returns normally when one of its side tasks fails
    # (heartbeat, periodic deferrer, or the control pool's LISTEN reconnect). The other
    # pools and the process keep running, so without this the pool's queues stall
    # silently (#115). Exceptions still propagate and stop the process as before.
    loop = asyncio.get_running_loop()
    restarts = deque()
    delay = POOL_RESTART_DELAY
    while True:
        started = loop.time()
        await queue.run_worker_async(name=name, **options)
        now = loop.time()
        if now - started > POOL_RESTART_WINDOW / 2:
            delay = POOL_RESTART_DELAY
        restarts.append(now)
        while restarts and now - restarts[0] > POOL_RESTART_WINDOW:
            restarts.popleft()
        if len(restarts) > POOL_RESTART_LIMIT:
            force_exit_after(POOL_GIVE_UP_EXIT_SECONDS)
            raise RuntimeError(
                f"Worker pool {name} stopped {len(restarts)} times in "
                f"{POOL_RESTART_WINDOW // 60} minutes"
            )
        logger.error(
            "Worker pool %s stopped unexpectedly; restarting in %ss (restart %s)",
            name,
            delay,
            len(restarts),
        )
        await asyncio.sleep(delay)
        delay = min(delay * 2, POOL_RESTART_MAX_DELAY)


def force_exit_after(seconds):
    # A thread, not the event loop, so the exit happens even if a job blocks the loop.
    def exit_now():
        logger.critical("Worker did not stop within %ss after giving up; forcing exit", seconds)
        for handler in logging.getLogger().handlers:
            handler.flush()
        os._exit(1)

    timer = threading.Timer(seconds, exit_now)
    timer.daemon = True
    timer.start()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--recovery", action="store_true", help="Run only restricted restore recovery tasks"
    )
    asyncio.run(main(recovery_only=parser.parse_args().recovery))
