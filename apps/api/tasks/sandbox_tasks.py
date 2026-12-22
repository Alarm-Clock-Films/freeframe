"""The task that watches running Vercel Sandboxes (services/sandbox_watch.py)."""
from .celery_app import celery_app


# acks_late: if the function is killed mid-watch, the queue delivers this again.
# Watching twice is harmless.
@celery_app.task(name="watch_sandboxes", bind=True, acks_late=True, max_retries=10)
def watch_sandboxes(self):
    from ..services.sandbox_watch import watch

    try:
        watch()
    except Exception as exc:
        raise self.retry(exc=exc, countdown=30)
