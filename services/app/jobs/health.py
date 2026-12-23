from sqlalchemy import text

from app.jobs.worker import POOLS

# A pool is reported stalled when a job in its queues has been due for this long and none
# of its jobs is running on a worker with a fresh heartbeat. Long jobs keep a pool busy,
# so the second condition avoids false alarms; an idle pool has no due jobs.
STALLED_AFTER_MINUTES = 10
_HEARTBEAT_SECONDS = 60

_POOL_OF_QUEUE = ", ".join(
    f"('{queue}', '{name}')" for name, queues in POOLS if queues for queue in sorted(queues)
)
_STALLED_POOL = text(
    f"""
    WITH pools(queue_name, pool) AS (VALUES {_POOL_OF_QUEUE}),
    jobs AS (
        SELECT job.id, job.status, job.worker_id, job.scheduled_at,
               coalesce(pools.pool, 'background') AS pool
        FROM book_queue.procrastinate_jobs AS job
        LEFT JOIN pools ON pools.queue_name = job.queue_name
        WHERE job.status IN ('todo', 'doing') AND job.queue_name <> 'recovery'
    )
    SELECT waiting.pool
    FROM jobs AS waiting
    WHERE waiting.status = 'todo'
      AND coalesce(
            waiting.scheduled_at,
            (
                SELECT max(event.at)
                FROM book_queue.procrastinate_events AS event
                WHERE event.job_id = waiting.id AND event.type = 'deferred'
            )
          ) < now() - make_interval(mins => {STALLED_AFTER_MINUTES})
      AND NOT EXISTS (
            SELECT 1
            FROM jobs AS running
            JOIN book_queue.procrastinate_workers AS worker ON worker.id = running.worker_id
            WHERE running.status = 'doing'
              AND running.pool = waiting.pool
              AND worker.last_heartbeat > now() - make_interval(secs => {_HEARTBEAT_SECONDS})
          )
    LIMIT 1
    """
)


async def stalled_pool(connection) -> str | None:
    """Name a worker pool whose due jobs are not being processed, if any (#115)."""
    return await connection.scalar(_STALLED_POOL)
