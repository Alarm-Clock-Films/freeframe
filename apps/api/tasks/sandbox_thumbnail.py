"""Make a chosen thumbnail inside a Vercel Sandbox: the other half of
services/vercel_sandbox.py's `render_thumbnail_in_sandbox`.

    python -m apps.api.tasks.sandbox_thumbnail <request.json> <out.jpg>

A Vercel Function has no FFmpeg, so on Vercel the thumbnail endpoints
(routers/thumbnails.py) send the render here, to the worker image that
transcodes. The request file says what to render:

    {"kind": "frame", "input_url": "<presigned GET of the original>", "time_seconds": 12.5}
    {"kind": "image", "in_path": "<the uploaded PNG or JPEG, already written here>"}

The presigned URL travels in a file rather than on the command line, so it
never shows in a process listing or a log of the command.

Exit code 0 means `out.jpg` was written. 3 means FFmpeg could not make the
picture: stdout is one JSON line, `{"error": ..., "detail": ...}`, the
message safe to show an editor and the redacted detail for the log. Anything
else is a failure of the sandbox run itself.
"""
import json
import logging
import sys

log = logging.getLogger("apps.api.sandbox_thumbnail")

THUMBNAIL_ERROR_EXIT = 3


def run(request: dict, out_path: str) -> int:
    from packages.transcoder.thumbnail import ThumbnailError, render_frame, render_image

    kind = request.get("kind")
    try:
        if kind == "frame":
            render_frame(request["input_url"], float(request["time_seconds"]), out_path)
        elif kind == "image":
            render_image(request["in_path"], out_path)
        else:
            log.error("Unknown thumbnail kind %r", kind)
            return 2
    except ThumbnailError as e:
        print(json.dumps({"error": str(e), "detail": e.detail}))
        return THUMBNAIL_ERROR_EXIT
    return 0


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if len(argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    with open(argv[1], encoding="utf-8") as f:
        request = json.load(f)
    return run(request, argv[2])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
