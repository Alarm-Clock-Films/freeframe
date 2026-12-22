"""Celery worker entrypoint on Vercel Queues for the sandbox watcher alone.

The watcher holds its function for minutes while transcodes run, so it gets one
of its own, as email does (worker_email.py).
"""
from .worker import app

__all__ = ["app"]
