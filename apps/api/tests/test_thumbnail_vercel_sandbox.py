"""Chosen thumbnails on Vercel, where the API has no FFmpeg.

With TRANSCODE_RUNNER=vercel_sandbox the thumbnail endpoints render in a Vercel
Sandbox booted from the worker image (services/thumbnail_render.py,
services/vercel_sandbox.render_thumbnail_in_sandbox), and the JPEG comes back
to the API, which stores it as before. Without it nothing changes: upstream's
FFmpeg functions run in the API process.
"""
import io
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from apps.api.config import settings
from apps.api.services import thumbnail_render, vercel_sandbox
from apps.api.tasks import sandbox_thumbnail
from apps.api.tests.test_custom_thumbnail import PNG_MAGIC, _setup, _url, storage  # noqa: F401
from packages.transcoder.thumbnail import ThumbnailError

HAVE_FFMPEG = shutil.which("ffmpeg") is not None
needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")

JPEG = b"\xff\xd8\xff\xe0from-the-sandbox"


class _FakeFs:
    def __init__(self, files=None):
        self.files = dict(files or {})
        self.dirs = []

    def mkdir(self, path, **_):
        self.dirs.append(path)

    def write_bytes(self, path, data, **_):
        self.files[path] = data

    def read_bytes(self, path, **_):
        return self.files[path]


@pytest.fixture
def on_vercel(monkeypatch):
    """The sandbox runner selected, and a fake sandbox client in place."""
    monkeypatch.delenv(vercel_sandbox.IN_SANDBOX_ENV, raising=False)
    monkeypatch.setattr(settings, "transcode_runner", "vercel_sandbox")
    monkeypatch.setattr(settings, "vercel_sandbox_image", "freeframe-worker:latest")
    monkeypatch.setattr(vercel_sandbox, "_resources", lambda: "resources")
    monkeypatch.setattr(vercel_sandbox, "_seconds_left_to_wait", lambda: 240.0)
    sandbox = MagicMock()
    sandbox.fs = _FakeFs({"/tmp/ff-thumb/thumbnail.jpg": JPEG})
    sandbox.run_command.return_value = SimpleNamespace(returncode=0, stdout="", stderr="")
    client = MagicMock()
    client.create_sandbox.return_value = sandbox
    monkeypatch.setattr(vercel_sandbox, "_client", lambda: client)
    # Off Vercel these would run; on Vercel they must not.
    local = MagicMock(side_effect=AssertionError("rendered in the API process"))
    monkeypatch.setattr("packages.transcoder.thumbnail.render_frame", local)
    monkeypatch.setattr("packages.transcoder.thumbnail.render_image", local)
    return SimpleNamespace(client=client, sandbox=sandbox)


def _request_written(sandbox) -> dict:
    return json.loads(sandbox.fs.files["/tmp/ff-thumb/request.json"])


# ── The dispatcher ───────────────────────────────────────────────────────────

def test_off_vercel_the_frame_renders_in_the_api_process(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "transcode_runner", "inline")
    seen = {}

    def local(url, t, out):
        seen.update(url=url, t=t)
        Path(out).write_bytes(b"local")

    monkeypatch.setattr("packages.transcoder.thumbnail.render_frame", local)
    monkeypatch.setattr(vercel_sandbox, "_client", MagicMock(side_effect=AssertionError("sandbox")))
    out = tmp_path / "t.jpg"

    thumbnail_render.render_frame("http://s3/raw.mov?sig", 2.5, out)

    assert seen == {"url": "http://s3/raw.mov?sig", "t": 2.5}
    assert out.read_bytes() == b"local"


def test_inside_a_sandbox_it_never_starts_another(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "transcode_runner", "vercel_sandbox")
    monkeypatch.setenv(vercel_sandbox.IN_SANDBOX_ENV, "1")
    monkeypatch.setattr("packages.transcoder.thumbnail.render_image",
                        lambda src, out: Path(out).write_bytes(b"local"))
    monkeypatch.setattr(vercel_sandbox, "_client", MagicMock(side_effect=AssertionError("sandbox")))
    src = tmp_path / "in.png"
    src.write_bytes(PNG_MAGIC)

    thumbnail_render.render_image(src, tmp_path / "t.jpg")

    assert (tmp_path / "t.jpg").read_bytes() == b"local"


def test_on_vercel_a_frame_renders_in_a_sandbox(on_vercel, tmp_path):
    out = tmp_path / "t.jpg"

    thumbnail_render.render_frame("https://s3/raw/a/original.mov?X-Amz-Signature=s", 12.5, out)

    assert out.read_bytes() == JPEG
    kwargs = on_vercel.client.create_sandbox.call_args.kwargs
    assert kwargs["image"] == "freeframe-worker:latest"
    assert kwargs["env"][vercel_sandbox.IN_SANDBOX_ENV] == "1"
    assert kwargs["tags"]["task"] == "thumbnail"
    cmd, args = on_vercel.sandbox.run_command.call_args.args
    assert cmd == "python"
    assert args == ["-m", "apps.api.tasks.sandbox_thumbnail",
                    "/tmp/ff-thumb/request.json", "/tmp/ff-thumb/thumbnail.jpg"]
    # The presigned URL goes in a file, never on the command line.
    assert not any("X-Amz-Signature" in a for a in args)
    assert _request_written(on_vercel.sandbox) == {
        "kind": "frame", "input_url": "https://s3/raw/a/original.mov?X-Amz-Signature=s", "time_seconds": 12.5,
    }
    # Killed before the function's own deadline, and always stopped.
    assert on_vercel.sandbox.run_command.call_args.kwargs["kill_after"].total_seconds() <= 240
    on_vercel.sandbox.stop.assert_called_once()
    on_vercel.client.close.assert_called_once()


def test_on_vercel_an_uploaded_image_is_sent_into_the_sandbox(on_vercel, tmp_path):
    src = tmp_path / "upload.png"
    src.write_bytes(PNG_MAGIC + b"pixels")

    thumbnail_render.render_image(src, tmp_path / "t.jpg")

    assert on_vercel.sandbox.fs.files["/tmp/ff-thumb/upload"] == PNG_MAGIC + b"pixels"
    assert _request_written(on_vercel.sandbox) == {"kind": "image", "in_path": "/tmp/ff-thumb/upload"}
    assert (tmp_path / "t.jpg").read_bytes() == JPEG


def test_ffmpeg_refusing_in_the_sandbox_is_a_thumbnail_error(on_vercel, tmp_path):
    on_vercel.sandbox.run_command.return_value = SimpleNamespace(
        returncode=3, stderr="",
        stdout=json.dumps({"error": "There is no frame at that time", "detail": "EOF"}) + "\n",
    )
    with pytest.raises(ThumbnailError) as caught:
        thumbnail_render.render_frame("https://s3/raw.mov", 99, tmp_path / "t.jpg")
    assert str(caught.value) == "There is no frame at that time"
    assert caught.value.detail == "EOF"
    on_vercel.sandbox.stop.assert_called_once()


@pytest.mark.parametrize("failure", ["exit", "raise"])
def test_a_sandbox_that_fails_is_a_thumbnail_error_and_is_stopped(on_vercel, tmp_path, failure):
    if failure == "exit":
        on_vercel.sandbox.run_command.return_value = SimpleNamespace(
            returncode=1, stdout="", stderr="Traceback\nModuleNotFoundError: x")
    else:
        on_vercel.sandbox.run_command.side_effect = OSError("connection reset")
    with pytest.raises(ThumbnailError) as caught:
        thumbnail_render.render_frame("https://s3/raw.mov", 1, tmp_path / "t.jpg")
    assert str(caught.value) == "The thumbnail could not be made"
    on_vercel.sandbox.stop.assert_called_once()
    on_vercel.client.close.assert_called_once()


def test_without_a_sandbox_image_it_says_so(on_vercel, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "vercel_sandbox_image", None)
    with pytest.raises(ThumbnailError) as caught:
        thumbnail_render.render_frame("https://s3/raw.mov", 1, tmp_path / "t.jpg")
    assert str(caught.value) == "Thumbnails cannot be made on this server"
    on_vercel.client.create_sandbox.assert_not_called()


# ── The endpoints, on Vercel ─────────────────────────────────────────────────

def test_the_frame_endpoint_stores_what_the_sandbox_made(client, auth_headers, mock_db, storage, on_vercel):
    asset, version, mf = _setup(mock_db)

    r = client.put(_url(asset, version), headers=auth_headers, json={"time_seconds": 4})

    assert r.status_code == 200, r.text
    key, body, _ = storage.put[0]
    assert body == JPEG
    assert mf.s3_key_thumbnail_custom == key
    assert _request_written(on_vercel.sandbox)["input_url"] == f"http://internal/{mf.s3_key_raw}"


def test_the_image_endpoint_stores_what_the_sandbox_made(client, auth_headers, mock_db, storage, on_vercel):
    asset, version, mf = _setup(mock_db)

    r = client.post(
        _url(asset, version, "/image"), headers=auth_headers,
        files={"file": ("cover.png", io.BytesIO(PNG_MAGIC + b"data"), "image/png")},
    )

    assert r.status_code == 200, r.text
    assert storage.put[0][1] == JPEG
    assert on_vercel.sandbox.fs.files["/tmp/ff-thumb/upload"] == PNG_MAGIC + b"data"


def test_a_sandbox_failure_is_a_422_not_a_500(client, auth_headers, mock_db, storage, on_vercel):
    on_vercel.sandbox.run_command.side_effect = OSError("boom")
    asset, version, _ = _setup(mock_db)

    r = client.put(_url(asset, version), headers=auth_headers, json={"time_seconds": 4})

    assert r.status_code == 422
    assert r.json()["detail"] == "The thumbnail could not be made"
    assert storage.put == []


# ── The script the sandbox runs ──────────────────────────────────────────────

def _request_file(tmp_path, request) -> str:
    path = tmp_path / "request.json"
    path.write_text(json.dumps(request))
    return str(path)


def test_the_script_renders_a_frame_from_the_request(monkeypatch, tmp_path):
    seen = {}

    def render(url, t, out):
        seen.update(url=url, t=t)
        Path(out).write_bytes(b"jpg")

    monkeypatch.setattr("packages.transcoder.thumbnail.render_frame", render)
    out = tmp_path / "t.jpg"
    req = _request_file(tmp_path, {"kind": "frame", "input_url": "https://s3/x", "time_seconds": 3})

    assert sandbox_thumbnail.main(["prog", req, str(out)]) == 0
    assert seen == {"url": "https://s3/x", "t": 3.0}


def test_the_script_reports_a_refusal_as_json(monkeypatch, tmp_path, capsys):
    def render(url, t, out):
        raise ThumbnailError("The original could not be read", "403 Forbidden")

    monkeypatch.setattr("packages.transcoder.thumbnail.render_frame", render)
    req = _request_file(tmp_path, {"kind": "frame", "input_url": "https://s3/x", "time_seconds": 3})

    assert sandbox_thumbnail.main(["prog", req, str(tmp_path / "t.jpg")]) == sandbox_thumbnail.THUMBNAIL_ERROR_EXIT
    assert json.loads(capsys.readouterr().out) == {
        "error": "The original could not be read", "detail": "403 Forbidden",
    }
    assert sandbox_thumbnail.THUMBNAIL_ERROR_EXIT == vercel_sandbox._THUMBNAIL_ERROR_EXIT


def test_the_script_refuses_an_unknown_kind(tmp_path):
    req = _request_file(tmp_path, {"kind": "shell", "cmd": "id"})
    assert sandbox_thumbnail.main(["prog", req, str(tmp_path / "t.jpg")]) == 2


@needs_ffmpeg
def test_the_script_fits_a_real_png(tmp_path):
    src = tmp_path / "upload"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=1",
         "-frames:v", "1", "-f", "image2", "-c:v", "png", str(src)],
        check=True,
    )
    out = tmp_path / "t.jpg"
    req = _request_file(tmp_path, {"kind": "image", "in_path": str(src)})

    assert sandbox_thumbnail.main(["prog", req, str(out)]) == 0
    assert out.read_bytes()[:3] == b"\xff\xd8\xff"
