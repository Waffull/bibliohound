import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from app.jobs import worker


async def test_a_pool_that_keeps_stopping_stops_the_worker_process(monkeypatch):
    # #115: restarting in place must not loop forever; after the limit the worker exits,
    # so the container supervisor restarts the whole process.
    calls = []

    async def stops(**options):
        calls.append(options["name"])

    forced = []
    monkeypatch.setattr(worker, "POOL_RESTART_DELAY", 0, raising=False)
    monkeypatch.setattr(worker, "force_exit_after", forced.append, raising=False)
    queue = SimpleNamespace(tasks={}, run_worker_async=stops)
    with pytest.raises(ExceptionGroup) as raised:
        await worker.run_pools(queue)
    assert raised.group_contains(RuntimeError, match="Worker pool control stopped 6 times")
    assert calls.count("control") == 6
    assert forced and set(forced) == {30}


GIVE_UP_WITH_A_HUNG_POOL = """
import asyncio
from types import SimpleNamespace

from app.jobs import worker

worker.POOL_RESTART_DELAY = 0
worker.POOL_GIVE_UP_EXIT_SECONDS = 0.5


async def run_worker_async(**options):
    if options["name"] == "control":
        return
    # Like procrastinate waiting for a hung job: stopping never finishes.
    while True:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            pass


asyncio.run(worker.run_pools(SimpleNamespace(tasks={}, run_worker_async=run_worker_async)))
"""


def test_giving_up_forces_the_process_to_exit_when_a_job_hangs():
    # After the restart limit, a hung job must not keep the stalled worker process alive.
    result = subprocess.run(
        [sys.executable, "-c", GIVE_UP_WITH_A_HUNG_POOL],
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 1
    assert "forcing exit" in result.stderr
