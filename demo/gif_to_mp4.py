#!/usr/bin/env python3
"""Convert a demo GIF to an MP4 for embedding outside GitHub.

GitHub renders the committed GIFs directly, but most other surfaces (social
networks, chat tools, blog posts, wikis) handle native video far better than
GIFs: autoplay, scrubbing, and a fraction of the bytes. This helper converts
any of the demo recordings (or any GIF) into a widely compatible H.264 MP4:

  - yuv420p pixel format (the one every player and platform accepts)
  - +faststart (moov atom up front, so streaming starts immediately)
  - even-dimension scaling (H.264 requires width/height % 2 == 0;
    agg output is often odd-height)

MP4s are deliberately NOT committed to the repository: demo/*.mp4 is
gitignored, and the tracked-media policy in
.github/scripts/validate_demo_gifs.py governs GIFs only. Generate the MP4
locally whenever you need one.

Usage:
  python3 demo/gif_to_mp4.py <input.gif> [output.mp4]

  python3 demo/gif_to_mp4.py demo/autopilot-claude-code.gif
  python3 demo/gif_to_mp4.py demo/live_demo.gif /tmp/live_demo.mp4

Options (environment variables):
  MP4_FPS=12    Output frame rate (default: 12, plenty for terminal
                recordings and keeps files small)

Prerequisites:
  - ffmpeg: brew install ffmpeg  (macOS) or  apt install ffmpeg  (Linux)

An existing output file is replaced (conversions are cheap and
deterministic; the GIF remains the source of truth). The usage text exits 2.
"""

from __future__ import annotations

import os
import shutil
import sys

import lib_demo
from lib_demo import err, out

#: trunc(n/2)*2 rounds each dimension down to even, which H.264 with yuv420p
#: requires; lanczos keeps terminal text crisp through the (at most 1px) rescale.
SCALE_FILTER = "scale=trunc(iw/2)*2:trunc(ih/2)*2:flags=lanczos"


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if not arguments or arguments[0] in ("-h", "--help"):
        out((__doc__ or "").strip())
        return 2
    source = arguments[0]
    target = (
        arguments[1]
        if len(arguments) > 1 and arguments[1]
        else source.removesuffix(".gif") + ".mp4"
    )
    fps = os.environ.get("MP4_FPS") or "12"
    if not shutil.which("ffmpeg"):
        err("error: ffmpeg is not installed.")
        err("  brew install ffmpeg   (macOS)")
        err("  apt install ffmpeg    (Linux)")
        return 1
    if not os.path.isfile(source):
        err(f"error: input GIF not found: {source}")
        return 1
    if not source.endswith(".gif"):
        err(f"error: input must be a .gif file, got: {source}")
        return 1
    if source == target:
        err(f"error: input and output are the same path: {source}")
        return 1
    if not set(fps) <= set("0123456789"):
        err(f"error: MP4_FPS must be a positive integer, got: {fps}")
        return 1
    status = lib_demo.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            source,
            "-vf",
            SCALE_FILTER,
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            "-r",
            fps,
            target,
        ]
    )
    if status != 0:
        return status
    status, size = lib_demo.human_size(target)
    if status != 0:
        return status
    out(f"✓ MP4 written: {target} ({size}, {fps} fps)")
    out("  Note: MP4s are gitignored on purpose — the committed GIF stays the source of truth.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
