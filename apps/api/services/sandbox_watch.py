"""Many Vercel Sandboxes at once, looked after by one watcher.

A queue worker on Vercel runs one task at a time. When a transcode's task
waited for its sandbox, uploads ran one after another, and those the busy
worker could not take were refused and came back only after their five-minute
queue lease ran out. So the task now starts its sandbox, records it here and
returns (`offload`), and one `watch_sandboxes` task, in a function of its own
(tasks/worker_sandbox.py), checks every recorded sandbox until none is left.

Redis holds three keys:

    sandboxes:running  hash: sandbox name -> what it runs (JSON)
    sandboxes:waiting  list: work held back by vercel_sandbox_max_concurrent
    sandboxes:watcher  which watcher is on duty; expires if it is killed

Whoever removes a sandbox from `running` deals with its end. HDEL says who that
was, so two watchers overlapping for a moment cannot both start a retry.
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any

from ..config import settings
from . import vercel_sandbox
from .redis_service import get_redis

log = logging.getLogger(__name__)

RUNNING_KEY = "sandboxes:running"
WAITING_KEY = "sandboxes:waiting"
WATCHER_KEY = "sandboxes:watcher"

_POLL_SECONDS = 5.0
# Longer than a sweep over many sandboxes, so a live watcher keeps its place.
_WATCHER_TTL_SECONDS = 90
# A task killed this close to the sandbox's limit ran out of time.
_LIMIT_MARGIN_SECONDS = 60


def offload(task_name: str, args: list[Any], attempt: int = 0) -> None:
    """Start `task_name` in a sandbox and return without waiting for it, or put
    it in line when `vercel_sandbox_max_concurrent` sandboxes are running.

    Raises only when nothing was started, so the caller may retry.
    """
    job = {"task": task_name, "args": list(args), "attempt": attempt}
    try:
        redis = get_redis()
        running = [json.loads(v) for v in redis.hvals(RUNNING_KEY)]
        if any(r["task"] == task_name and r["args"] == job["args"] for r in running):
            # Queues deliver at least once; two transcodes of one version would
            # write over each other.
            log.info("%s%s already runs in a sandbox", task_name, args)
            ensure_watching()
            return
        if len(running) >= settings.vercel_sandbox_max_concurrent:
            redis.rpush(WAITING_KEY, json.dumps(job))
            log.info("%s sandboxes running; %s%s waits its turn", len(running), task_name, args)
            ensure_watching()
            return
    except Exception:
        log.warning("Could not read the running sandboxes; starting one anyway", exc_info=True)

    name, process_id = vercel_sandbox.start_in_sandbox(task_name, args)
    job.update(process=process_id, started=time.time())
    try:
        get_redis().hset(RUNNING_KEY, name, json.dumps(job))
    except Exception:
        # It still does its work; only its time limit will stop it.
        log.error("Could not record sandbox %s; nothing will watch it", name, exc_info=True)
        return
    ensure_watching()


def ensure_watching() -> None:
    """Queue a watcher if there is something to watch and none is on duty."""
    from ..tasks.celery_app import send_task_safe
    from ..tasks.sandbox_tasks import watch_sandboxes

    try:
        redis = get_redis()
        if redis.exists(WATCHER_KEY) or not redis.exists(RUNNING_KEY, WAITING_KEY):
            return
    except Exception:
        log.warning("Could not check for a sandbox watcher; queueing one", exc_info=True)
    send_task_safe(watch_sandboxes)


def watch() -> None:
    """Check every running sandbox until none is left or this invocation is
    nearly over, then hand over to a new watcher if there is more to do."""
    token = uuid.uuid4().hex
    redis = get_redis()
    if not redis.set(WATCHER_KEY, token, nx=True, ex=_WATCHER_TTL_SECONDS):
        return
    until = time.monotonic() + vercel_sandbox._seconds_left_to_wait()
    client = None
    processes: dict[str, Any] = {}
    try:
        client = vercel_sandbox._client()
        while True:
            try:
                if not _sweep(redis, client, processes):
                    break
                if redis.get(WATCHER_KEY) not in (token, None):
                    break  # taken over after a stall
                redis.set(WATCHER_KEY, token, ex=_WATCHER_TTL_SECONDS)
            except Exception:
                log.warning("Sandbox check failed; trying again", exc_info=True)
            # Sleep before looking at the clock, so a watcher with no time left
            # cannot chain into the next one without a pause.
            time.sleep(_POLL_SECONDS)
            if time.monotonic() >= until:
                break
    finally:
        try:
            if redis.get(WATCHER_KEY) == token:
                redis.delete(WATCHER_KEY)
        except Exception:
            log.warning("Could not sign off as sandbox watcher; it expires", exc_info=True)
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
        # After signing off: a sandbox recorded while this watcher was still
        # on duty did not queue one of its own.
        ensure_watching()


def _sweep(redis, client, processes: dict[str, Any]) -> bool:
    """One look at everything. Returns whether anything is left to watch."""
    running = redis.hgetall(RUNNING_KEY)
    left = len(running)
    for name, raw in running.items():
        job = json.loads(raw)
        ended, code = _check(client, processes, name, job)
        if not ended:
            continue
        left -= 1
        processes.pop(name, None)
        if redis.hdel(RUNNING_KEY, name):
            _finish(client, name, job, code)

    for _ in range(max(0, settings.vercel_sandbox_max_concurrent - left)):
        raw = redis.lpop(WAITING_KEY)
        if raw is None:
            break
        job = json.loads(raw)
        try:
            _dispatch(job, job["attempt"])
        except Exception:
            redis.lpush(WAITING_KEY, raw)
            raise
    return bool(redis.exists(RUNNING_KEY, WAITING_KEY))


def _check(client, processes: dict[str, Any], name: str, job: dict) -> tuple[bool, int | None]:
    """Whether the sandbox's task has ended, and its exit code if known.

    Only a definite answer ends it. A failed or odd reply means "ask again",
    until the sandbox must have passed its time limit.
    """
    try:
        process = processes.get(name)
        if process is None:
            sandbox = client.get_sandbox(name=name)
            if sandbox.status in ("stopped", "failed", "aborted"):
                return True, None
            # Not `sandbox.session`: that starts a stopped sandbox again.
            session = sandbox.current_session
            if session is not None:
                process = processes[name] = session.get_command(job["process"])
        else:
            process.refresh()
        if process is not None and process.returncode is not None:
            return True, process.returncode
    except Exception as exc:
        # Look the sandbox up afresh next time: it may have stopped.
        processes.pop(name, None)
        if getattr(exc, "status_code", None) == 404:
            return True, None
        log.warning("Could not check sandbox %s", name, exc_info=True)
    limit = settings.vercel_sandbox_timeout_minutes * 60
    return time.time() - job["started"] > limit + _LIMIT_MARGIN_SECONDS, None


def _finish(client, name: str, job: dict, code: int | None) -> None:
    log.info("Sandbox %s ended %s%s with exit code %s", name, job["task"], job["args"], code)
    try:
        client.get_sandbox(name=name).stop()
    except Exception:
        log.info("Could not stop sandbox %s; it has ended or its limit ends it", name)
    if code == 0 or job["task"] != "process_asset":
        return
    from ..tasks.transcode_tasks import sandbox_ended_early

    limit = settings.vercel_sandbox_timeout_minutes * 60
    try:
        sandbox_ended_early(
            *job["args"], attempt=job["attempt"],
            timed_out=time.time() - job["started"] >= limit - _LIMIT_MARGIN_SECONDS,
        )
    except Exception:
        log.exception("Could not follow up on sandbox %s", name)


def _dispatch(job: dict, attempt: int) -> None:
    import importlib

    from ..tasks.sandbox_runner import RUNNABLE_TASKS

    module_name, attr = RUNNABLE_TASKS[job["task"]]
    task = getattr(importlib.import_module(module_name), attr)
    task.apply_async(args=job["args"], retries=attempt, ignore_result=True)
