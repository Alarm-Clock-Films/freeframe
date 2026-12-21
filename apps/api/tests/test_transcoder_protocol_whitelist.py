"""The transcoder restricts what FFmpeg may open on the untrusted input.

FFmpeg selects a demuxer from the input, and HLS/DASH/concat demuxers fetch the
other URLs the file names. The input is a presigned URL to a user-uploaded
object, so every ffmpeg/ffprobe call that reads it pins upstream's input policy
(packages/transcoder/input_policy.py): a `-protocol_whitelist` that never
includes `file` (local-file disclosure), and a `-format_whitelist` without any
playlist demuxer, so a planted playlist cannot pivot the worker to
`http://169.254.169.254` or other internal hosts (SSRF).
"""
import inspect
import re

import pytest

from packages.transcoder import ffmpeg_transcoder
from packages.transcoder.input_policy import UPLOAD_DEMUXERS, upload_input_args


def _value(args, flag):
    return args[args.index(flag) + 1].split(",")


def test_remote_input_never_allows_file():
    allowed = _value(upload_input_args(), "-protocol_whitelist")
    assert "file" not in allowed          # no local-file disclosure
    assert "https" in allowed and "tls" in allowed and "tcp" in allowed


def test_local_input_allows_only_file():
    assert _value(upload_input_args(local=True), "-protocol_whitelist") == ["file"]


@pytest.mark.parametrize("name", ["hls", "applehttp", "dash", "concat", "sdp", "imf", "ffmetadata"])
def test_no_playlist_demuxer_is_allowed(name):
    assert name not in _value(upload_input_args(), "-format_whitelist")
    assert name not in UPLOAD_DEMUXERS


def test_every_transcoder_command_on_the_upload_is_guarded():
    """Each ffmpeg/ffprobe list in the transcoder that names `input_url` carries the policy."""
    source = inspect.getsource(ffmpeg_transcoder)
    commands = re.findall(r'\[\s*"(?:ffmpeg|ffprobe)".*?\]', source, flags=re.S)
    reading_upload = [c for c in commands if "input_url" in c]
    assert reading_upload, "expected ffmpeg/ffprobe commands that read the upload"
    for cmd in reading_upload:
        assert "upload_input_args()" in cmd, cmd
