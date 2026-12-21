"""Where a chosen thumbnail is rendered: here, or in a Vercel Sandbox.

routers/thumbnails.py renders a frame of the original, or an uploaded image,
with FFmpeg (packages/transcoder/thumbnail.py). A Vercel Function has no FFmpeg,
so with TRANSCODE_RUNNER=vercel_sandbox the same functions run in a sandbox
started from the worker image, and the JPEG comes back here. Everywhere else
they run in the API process, as upstream has them.

These keep the signatures of the functions they stand in for, so the router
only changes where it imports them from.
"""
import logging
from pathlib import Path

from packages.transcoder.thumbnail import ThumbnailError, image_format  # noqa: F401  (re-exported)

from .vercel_sandbox import (
    SandboxThumbnailError, SandboxUnavailable, render_thumbnail_in_sandbox, should_offload,
)

log = logging.getLogger(__name__)


def _in_sandbox(request: dict, out_path: str | Path, image: bytes | None = None) -> None:
    try:
        jpeg = render_thumbnail_in_sandbox(request, image)
    except SandboxThumbnailError as e:
        raise ThumbnailError(str(e), e.detail) from e
    except SandboxUnavailable as e:
        log.error("Cannot make a thumbnail: %s", e)
        raise ThumbnailError("Thumbnails cannot be made on this server", str(e)) from e
    if not jpeg:
        raise ThumbnailError("The thumbnail could not be made", "the sandbox returned no image")
    Path(out_path).write_bytes(jpeg)


def render_frame(input_url: str, time_seconds: float, out_path: str | Path) -> None:
    """packages.transcoder.thumbnail.render_frame, in a sandbox on Vercel."""
    if should_offload():
        _in_sandbox({"kind": "frame", "input_url": input_url, "time_seconds": time_seconds}, out_path)
        return
    from packages.transcoder import thumbnail
    thumbnail.render_frame(input_url, time_seconds, out_path)


def render_image(in_path: str | Path, out_path: str | Path) -> None:
    """packages.transcoder.thumbnail.render_image, in a sandbox on Vercel."""
    if should_offload():
        _in_sandbox({"kind": "image"}, out_path, image=Path(in_path).read_bytes())
        return
    from packages.transcoder import thumbnail
    thumbnail.render_image(in_path, out_path)
