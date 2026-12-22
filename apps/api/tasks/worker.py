"""Celery worker entrypoint for Vercel Queues.

pyproject.toml declares this module as a queue subscriber for every queue but
the email and sandbox ones, which worker_email.py and worker_sandbox.py serve in
functions of their own. At build
time Vercel imports it, reads the queues the Celery app declares and compiles a
queue-triggered function for those listed under `topics`. Every task module is
imported here so each task is registered before that happens; the `include=`
list on the app is only read when a classic `celery worker` boots.

Docker deployments never import this module; they run `celery -A
apps.api.tasks.celery_app worker` as before.
"""
from .celery_app import celery_app
from . import (  # noqa: F401  (imported to register the tasks)
    cleanup_tasks,
    email_tasks,
    reminder_tasks,
    sandbox_tasks,
    storage_tasks,
    transcode_tasks,
    watermark_tasks,
    webhook_tasks,
)

app = celery_app

__all__ = ["app"]
