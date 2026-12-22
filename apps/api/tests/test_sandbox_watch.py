"""Many Vercel Sandboxes at once, followed by one watcher (services/sandbox_watch.py)."""
import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from apps.api.config import settings
from apps.api.services import sandbox_watch as sw, vercel_sandbox


class FakeRedis:
    """The few commands sandbox_watch uses, on a dict."""

    def __init__(self):
        self.d = {}

    def exists(self, *keys):
        return sum(1 for k in keys if self.d.get(k))

    def get(self, k):
        return self.d.get(k)

    def set(self, k, v, nx=False, ex=None):
        if nx and k in self.d:
            return None
        self.d[k] = v
        return True

    def delete(self, k):
        self.d.pop(k, None)

    def hset(self, k, f, v):
        self.d.setdefault(k, {})[f] = v

    def hvals(self, k):
        return list(self.d.get(k, {}).values())

    def hgetall(self, k):
        return dict(self.d.get(k, {}))

    def hdel(self, k, f):
        return 0 if self.d.get(k, {}).pop(f, None) is None else 1

    def rpush(self, k, v):
        self.d.setdefault(k, []).append(v)

    def lpush(self, k, v):
        self.d.setdefault(k, []).insert(0, v)

    def lpop(self, k):
        return self.d[k].pop(0) if self.d.get(k) else None


@pytest.fixture
def fleet(monkeypatch):
    """Sandboxes that run until their `code` is set."""
    from apps.api.tasks import celery_app, transcode_tasks

    f = SimpleNamespace(redis=FakeRedis(), boxes={}, client=MagicMock(), queued=MagicMock(),
                        early=MagicMock(), dispatched=MagicMock(), start_error=None)

    def start(task, args):
        if f.start_error:
            raise f.start_error
        name = f"sbx_{len(f.boxes) + 1}"
        process = MagicMock(returncode=None)
        session = MagicMock()
        session.get_command.return_value = process
        f.boxes[name] = MagicMock(status="running", current_session=session, process=process)
        return name, "cmd"

    f.client.get_sandbox.side_effect = lambda name: f.boxes[name]
    monkeypatch.setattr(sw, "get_redis", lambda: f.redis)
    monkeypatch.setattr(sw, "_POLL_SECONDS", 0)
    monkeypatch.setattr(vercel_sandbox, "start_in_sandbox", start)
    monkeypatch.setattr(vercel_sandbox, "_client", lambda: f.client)
    monkeypatch.setattr(vercel_sandbox, "_seconds_left_to_wait", lambda: 0)
    monkeypatch.setattr(celery_app, "send_task_safe", f.queued)
    monkeypatch.setattr(transcode_tasks, "sandbox_ended_early", f.early)
    monkeypatch.setattr(transcode_tasks.process_asset, "apply_async", f.dispatched)
    return f


def _upload(n, attempt=0):
    sw.offload("process_asset", ["a", f"v{n}"], attempt=attempt)


def test_six_uploads_all_start_without_waiting_for_each_other(fleet):
    for n in range(6):
        _upload(n)
    assert len(fleet.boxes) == 6
    assert len(fleet.redis.hvals(sw.RUNNING_KEY)) == 6
    assert fleet.queued.called


def test_uploads_over_the_limit_wait_and_start_as_others_finish(fleet, monkeypatch):
    monkeypatch.setattr(settings, "vercel_sandbox_max_concurrent", 2)
    for n in range(4):
        _upload(n, attempt=n)
    assert len(fleet.boxes) == 2

    fleet.boxes["sbx_1"].process.returncode = 0
    sw.watch()
    fleet.boxes["sbx_1"].stop.assert_called_once()
    fleet.boxes["sbx_2"].stop.assert_not_called()
    fleet.dispatched.assert_called_once_with(args=["a", "v2"], retries=2, ignore_result=True)
    fleet.early.assert_not_called()


def test_a_waiting_upload_the_queue_refuses_keeps_its_place(fleet, monkeypatch):
    monkeypatch.setattr(settings, "vercel_sandbox_max_concurrent", 1)
    for n in range(3):
        _upload(n)
    fleet.boxes["sbx_1"].process.returncode = 0
    fleet.dispatched.side_effect = ConnectionError("queue down")
    sw.watch()
    assert [json.loads(v)["args"][1] for v in fleet.redis.d[sw.WAITING_KEY]] == ["v1", "v2"]


def test_the_same_version_is_not_transcoded_twice_at_once(fleet):
    _upload(1)
    _upload(1)
    assert len(fleet.boxes) == 1


def test_a_watcher_out_of_time_hands_over(fleet):
    """A transcode can take far longer than one function may run."""
    _upload(1)
    fleet.queued.reset_mock()
    sw.watch()
    assert fleet.redis.get(sw.WATCHER_KEY) is None
    fleet.queued.assert_called_once()
    fleet.boxes["sbx_1"].stop.assert_not_called()


def test_the_last_watcher_does_not_queue_another(fleet):
    _upload(1)
    fleet.queued.reset_mock()
    fleet.boxes["sbx_1"].process.returncode = 0
    sw.watch()
    fleet.queued.assert_not_called()
    assert not fleet.redis.exists(sw.RUNNING_KEY, sw.WATCHER_KEY)


def test_only_one_watcher_works_and_none_is_queued_beside_it(fleet):
    fleet.redis.set(sw.WATCHER_KEY, "someone")
    _upload(1)
    fleet.queued.assert_not_called()
    sw.watch()
    fleet.client.get_sandbox.assert_not_called()
    assert fleet.redis.get(sw.WATCHER_KEY) == "someone"


@pytest.mark.parametrize("status,code", [("running", 137), ("stopped", None)])
def test_a_dead_sandbox_is_followed_up(fleet, status, code):
    _upload(1, attempt=1)
    box = fleet.boxes["sbx_1"]
    box.status, box.process.returncode = status, code
    sw.watch()
    fleet.early.assert_called_once_with("a", "v1", attempt=1, timed_out=False)


def test_a_sandbox_that_used_its_whole_limit_is_reported_as_timed_out(fleet):
    _upload(1)
    job = json.loads(fleet.redis.d[sw.RUNNING_KEY]["sbx_1"])
    job["started"] = time.time() - settings.vercel_sandbox_timeout_minutes * 60
    fleet.redis.hset(sw.RUNNING_KEY, "sbx_1", json.dumps(job))
    fleet.boxes["sbx_1"].process.returncode = 137
    sw.watch()
    assert fleet.early.call_args.kwargs["timed_out"] is True


@pytest.mark.parametrize("break_it", ["error", "no session"])
def test_an_unclear_answer_does_not_end_a_running_transcode(fleet, break_it):
    """Ending it would start a second transcode beside a healthy one."""
    _upload(1)
    if break_it == "error":
        fleet.client.get_sandbox.side_effect = ConnectionError("blip")
    else:
        fleet.boxes["sbx_1"].current_session = None
    sw.watch()
    assert "sbx_1" in fleet.redis.d[sw.RUNNING_KEY]
    fleet.early.assert_not_called()


def test_a_sandbox_that_does_not_start_is_the_callers_to_retry(fleet):
    fleet.start_error = RuntimeError("429")
    with pytest.raises(RuntimeError):
        _upload(1)
    assert not fleet.redis.exists(sw.RUNNING_KEY)


def test_redis_trouble_does_not_stop_a_transcode(fleet, monkeypatch):
    monkeypatch.setattr(sw, "get_redis", MagicMock(side_effect=ConnectionError("down")))
    _upload(1)
    assert len(fleet.boxes) == 1


def test_the_vercel_worker_does_not_refuse_a_burst():
    """Read in a fresh process: the settings are applied on import."""
    import os
    import subprocess
    import sys
    code = ("from apps.api.tasks.celery_app import celery_app as a; c = a.conf;"
            "print(c.worker_prefetch_multiplier, c.broker_transport_options['push_handoff_wait_seconds'],"
            "c.task_routes['watch_sandboxes']['queue'])")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         env={**os.environ, "VERCEL": "1", "CELERY_BROKER_URL": ""})
    assert out.stdout.split() == ["0", "200", "sandboxes"], out.stderr
