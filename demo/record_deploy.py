#!/usr/bin/env python3
"""Record a fresh GCO deployment as an animated GIF.

Records ``python3 -m cli.main stacks deploy-all -y`` from the guarded checkout
with asciinema, then converts the cast to an animated GIF with agg.

Output files (in demo/):
  demo/deploy.cast  asciinema recording
  demo/deploy.gif   animated GIF for embedding in READMEs

Prerequisites:
  - asciinema: brew install asciinema
  - agg:       brew install agg
  - Repository Python dependencies installed
  - AWS credentials configured

Usage:
  GCO_RECORDING_LIVE=1 \\
  GCO_EXPECTED_GIT_SHA=<40-char-sha> \\
  GCO_EXPECTED_ACCOUNT_ID=<12-digit-account> \\
  python3 demo/record_deploy.py
  RENDER_EXISTING=1 python3 demo/record_deploy.py  # no AWS calls

Options (environment variables):
  GCO_RECORDING_LIVE=1     Required acknowledgement for live recording
  GCO_EXPECTED_GIT_SHA     Required full reviewed SHA for live recording
  GCO_EXPECTED_ACCOUNT_ID  Required authorized account for live recording
  GCO_DEMO_ENABLE          Run-scoped overrides, passed as one --enable value
  RENDER_EXISTING=1        Re-render the existing verified cast without AWS
  DEMO_COLS=140            Terminal width (default: 140)
  DEMO_ROWS=37             Terminal height (default: 37)
  DEMO_SPEED=15            GIF playback speed (default: 15; the deploy is long)
  DEMO_THEME=monokai       agg colour theme (default: monokai)
  DEMO_FONT_FAMILY         agg font chain (default: see lib_demo.py)
  SKIP_GIF=1               Only produce the .cast file
  SKIP_SANITIZE=1          Rejected for publishable recordings
  SKIP_EMOJI_STRIP=1       Skip the emoji substitution (debugging only)

The raw cast and GIF are written under a temporary directory beside the
finals, on the same filesystem. The tracked pair is published only after
every pass succeeds. Because POSIX cannot rename two files as one unit, the
previous pair is kept and restored on a failure or a handled HUP, INT or TERM;
SIGKILL cannot be handled, and each individual rename stays atomic.

The recorded cast goes through three passes before the GIF is rendered:
  1. sanitize_cast: account IDs and AWS access-key IDs are replaced.
  2. verify_cast_sanitized: independently rejects any residual pattern.
  3. strip_emoji_from_cast: rewrites the five codepoints agg cannot render
     with Menlo (ℹ ✅ ✨ 📦 🚀) to monochrome equivalents. See lib_demo.py
     for the mapping and the reason.

A 140x37 canvas keeps CloudFormation output readable while leaving room under
the reviewed 1360x803, 1000-frame GIF policy, and the 15x speed compresses the
long CloudFormation waits enough to keep frame-count headroom.
"""

from __future__ import annotations

import sys

import lib_demo

DEPLOY = lib_demo.StackRecording(
    verb="deploy",
    title="GCO Deploy Recorder",
    default_cols="140",
    default_rows="37",
    default_speed="15",
    duration_note="The deploy can take up to an hour. The recording captures everything.",
    embed_title="GCO Deploy",
)


def main() -> int:
    return lib_demo.record_stack(DEPLOY, __file__)


if __name__ == "__main__":
    sys.exit(main())
