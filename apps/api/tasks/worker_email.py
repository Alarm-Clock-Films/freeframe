"""Celery worker entrypoint on Vercel Queues for the email queues alone.

The same app as worker.py. It is a second module because Vercel builds one
function per subscriber entrypoint, and email must not share one with the
transcodes: see `[[tool.vercel.subscribers]]` in pyproject.toml.
"""
from .worker import app

__all__ = ["app"]
